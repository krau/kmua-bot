"""Native async group long-term memory stored in kmua's main database.

Uses the ``group_memories`` table via kmua's shared SQLAlchemy async engine
(zero extra database or connection pool):
- PostgreSQL: native ``pgvector`` ``vector(D)`` column + ``HNSW`` cosine index
  + partial index on ``(chat_id) WHERE should_forget IS FALSE``.
- SQLite: compact ``float16`` BLOB + exact ``numpy`` cosine similarity.
- Ebbinghaus forgetting curve (``R = exp(-t / (24 * S))``), importance tiers
  (``working`` / ``short_term`` / ``long_term``), automatic recall promotion,
  and batched background reinforcement with zero write latency on ``search``.
- Fact extraction and ``ADD``/``UPDATE``/``DELETE`` consolidation built on
  ``pydantic-ai`` with direct ``RunUsage`` accounting and ``AgentTraceCapability``.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import numpy as np
import sqlalchemy as sa
from pydantic import BaseModel, Field
from pydantic_ai import Agent, Embedder
from pydantic_ai.embeddings import EmbeddingSettings
from pydantic_ai.usage import RunUsage

from kmua import common
from kmua.config import app_config, runtime_config
from kmua.database import db as db_mod
from kmua.database.models import GroupMemory
from kmua.logger import logger

from . import provider as agent_provider
from . import trace

_SNOWFLAKE_EPOCH_MS = 1704067200000  # 2024-01-01T00:00:00Z
_last_snowflake_ms = 0
_last_snowflake_seq = 0


def generate_memory_id() -> int:
    """Generate a monotonic 64-bit positive integer ID (snowflake-compatible)."""
    global _last_snowflake_ms, _last_snowflake_seq
    now_ms = int(time.time() * 1000)
    if now_ms == _last_snowflake_ms:
        _last_snowflake_seq = (_last_snowflake_seq + 1) & 0x3FF
        if _last_snowflake_seq == 0:
            now_ms += 1
    else:
        _last_snowflake_seq = 0
    _last_snowflake_ms = now_ms
    rand_bits = secrets.randbits(12)
    return ((now_ms - _SNOWFLAKE_EPOCH_MS) << 22) | (rand_bits << 10) | _last_snowflake_seq


def format_pg_vector(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"


def pack_sqlite_vector(vec: list[float]) -> bytes:
    return np.asarray(vec, dtype=np.float16).tobytes()


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Ebbinghaus forgetting curve & lifecycle engine
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class EbbinghausConfig:
    enabled: bool = True
    decay_rate: float = 1.5
    reinforcement_factor: float = 0.3
    decay_weight: float = 0.25
    working_multiplier: float = 1.0
    short_term_multiplier: float = 7.0
    long_term_multiplier: float = 60.0
    short_term_threshold: float = 0.6
    long_term_threshold: float = 0.8
    promote_to_short_accesses: int = 3
    promote_to_long_accesses: int = 8
    review_intervals_hours: tuple[float, ...] = (1.0, 6.0, 24.0, 72.0, 168.0)


@dataclass(slots=True)
class MemoryState:
    memory_type: str = "short_term"
    importance_score: float = 0.5
    decay_rate: float = 10.5
    access_count: int = 0
    review_count: int = 0
    last_reviewed_at: datetime | None = None
    next_review_at: datetime | None = None


class EbbinghausEngine:
    """Pure-Python Ebbinghaus retention, reranking, reinforcement, and promotion."""

    def __init__(self, cfg: EbbinghausConfig | None = None) -> None:
        self.cfg = cfg or EbbinghausConfig()

    def classify(self, importance: float) -> str:
        if importance >= self.cfg.long_term_threshold:
            return "long_term"
        if importance >= self.cfg.short_term_threshold:
            return "short_term"
        return "working"

    def base_strength(self, memory_type: str) -> float:
        mult = {
            "working": self.cfg.working_multiplier,
            "short_term": self.cfg.short_term_multiplier,
            "long_term": self.cfg.long_term_multiplier,
        }.get(memory_type, self.cfg.short_term_multiplier)
        return max(0.1, self.cfg.decay_rate * mult)

    def initial_state(
        self, importance: float = 0.5, now: datetime | None = None
    ) -> MemoryState:
        now = now or datetime.now(UTC)
        imp = round(max(0.0, min(1.0, float(importance))), 3)
        mtype = self.classify(imp)
        strength = self.base_strength(mtype)
        first_review = now + timedelta(hours=self.cfg.review_intervals_hours[0])
        return MemoryState(
            memory_type=mtype,
            importance_score=imp,
            decay_rate=strength,
            access_count=0,
            review_count=0,
            last_reviewed_at=now,
            next_review_at=first_review,
        )

    def retention(
        self,
        state: MemoryState,
        created_at: Any,
        now: datetime | None = None,
    ) -> float:
        if not self.cfg.enabled:
            return 1.0
        now = now or datetime.now(UTC)
        base_s = state.decay_rate or self.base_strength(state.memory_type)
        eff_strength = max(
            0.1, base_s * (1.0 + self.cfg.reinforcement_factor * state.review_count)
        )
        anchor = _parse_dt(state.last_reviewed_at or created_at)
        hours = max(0.0, (now - anchor).total_seconds() / 3600.0)
        return max(0.0, min(1.0, math.exp(-hours / (24.0 * eff_strength))))

    def blend_score(
        self,
        similarity: float,
        state: MemoryState,
        created_at: Any,
        now: datetime | None = None,
    ) -> float:
        if not self.cfg.enabled:
            return similarity
        ret = self.retention(state, created_at, now=now)
        w = max(0.0, min(1.0, self.cfg.decay_weight))
        return similarity * ((1.0 - w) + w * ret)

    def reinforce(
        self,
        state: MemoryState,
        now: datetime | None = None,
    ) -> MemoryState:
        """Advance access/review counters and promote tier on recall."""
        now = now or datetime.now(UTC)
        access_count = state.access_count + 1
        review_count = state.review_count
        last_reviewed = state.last_reviewed_at
        next_review = state.next_review_at

        if next_review is None or now >= _parse_dt(next_review):
            review_count += 1
            intervals = self.cfg.review_intervals_hours
            idx = min(review_count, len(intervals) - 1)
            last_reviewed = now
            next_review = now + timedelta(hours=intervals[idx])

        mtype = state.memory_type or "short_term"
        if mtype == "working" and access_count >= self.cfg.promote_to_short_accesses:
            mtype = "short_term"
        elif mtype == "short_term" and access_count >= self.cfg.promote_to_long_accesses:
            mtype = "long_term"

        return MemoryState(
            memory_type=mtype,
            importance_score=round(state.importance_score, 3),
            decay_rate=self.base_strength(mtype),
            access_count=access_count,
            review_count=review_count,
            last_reviewed_at=last_reviewed,
            next_review_at=next_review,
        )


# ---------------------------------------------------------------------------
# Configuration (unified in settings.toml)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GroupMemoryConfig:
    llm_model_spec: str
    embed_model_spec: str
    embed_dims: int = 1024
    custom_fact_extraction_prompt: str | None = None
    ebbinghaus: EbbinghausConfig = field(default_factory=EbbinghausConfig)

    @classmethod
    def from_app_config(cls) -> "GroupMemoryConfig | None":
        if not app_config.agent or not app_config.agent_group_memory:
            return None
        embed_spec = (
            app_config.agent_group_memory_embed_model
            or app_config.agent_sticker_embed_model
        )
        llm_spec = (
            app_config.agent_group_memory_model
            or app_config.agent_model_small
            or app_config.agent_model
        )
        if not embed_spec or not llm_spec:
            return None
        return cls(
            llm_model_spec=llm_spec,
            embed_model_spec=embed_spec,
            embed_dims=app_config.agent_group_memory_embed_dimensions,
            custom_fact_extraction_prompt=app_config.agent_group_memory_custom_fact_extraction_prompt,
            ebbinghaus=EbbinghausConfig(
                enabled=app_config.agent_group_memory_decay_enabled,
                decay_rate=app_config.agent_group_memory_decay_rate,
                decay_weight=app_config.agent_group_memory_decay_weight,
                reinforcement_factor=app_config.agent_group_memory_reinforcement_factor,
            ),
        )


# ---------------------------------------------------------------------------
# Unified SQLAlchemy storage (PostgreSQL pgvector + SQLite numpy)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class StoredMemory:
    id: int
    chat_id: int
    content: str
    similarity: float
    state: MemoryState
    created_at: Any


class _MainDbMemoryStore:
    """Stores group memories in kmua's main ``group_memories`` table."""

    def _is_postgres(self) -> bool:
        return runtime_config.db_is_postgres

    async def insert_many(
        self,
        rows: list[tuple[int, int, str, list[float], MemoryState, datetime]],
    ) -> None:
        if not rows:
            return
        is_pg = self._is_postgres()
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                if is_pg:
                    sql = sa.text(
                        """
                        INSERT INTO group_memories (
                            id, chat_id, content, content_hash, embedding,
                            memory_type, importance_score, decay_rate,
                            access_count, review_count, last_reviewed_at,
                            next_review_at, should_forget, created_at, updated_at
                        ) VALUES (
                            :id, :chat_id, :content, :content_hash, CAST(:embedding AS vector),
                            :memory_type, :importance_score, :decay_rate,
                            :access_count, :review_count, :last_reviewed_at,
                            :next_review_at, false, :created_at, :updated_at
                        )
                        ON CONFLICT (id) DO NOTHING
                        """
                    )
                    params = [
                        {
                            "id": mid,
                            "chat_id": chat_id,
                            "content": content,
                            "content_hash": hashlib.md5(content.encode("utf-8")).hexdigest(),
                            "embedding": format_pg_vector(vec),
                            "memory_type": st.memory_type,
                            "importance_score": st.importance_score,
                            "decay_rate": st.decay_rate,
                            "access_count": st.access_count,
                            "review_count": st.review_count,
                            "last_reviewed_at": st.last_reviewed_at,
                            "next_review_at": st.next_review_at,
                            "created_at": now,
                            "updated_at": now,
                        }
                        for mid, chat_id, content, vec, st, now in rows
                    ]
                    await session.execute(sql, params)
                else:
                    session.add_all(
                        [
                            GroupMemory(
                                id=mid,
                                chat_id=chat_id,
                                content=content,
                                content_hash=hashlib.md5(content.encode("utf-8")).hexdigest(),
                                embedding=pack_sqlite_vector(vec),
                                memory_type=st.memory_type,
                                importance_score=st.importance_score,
                                decay_rate=st.decay_rate,
                                access_count=st.access_count,
                                review_count=st.review_count,
                                last_reviewed_at=st.last_reviewed_at,
                                next_review_at=st.next_review_at,
                                should_forget=False,
                                created_at=now,
                                updated_at=now,
                            )
                            for mid, chat_id, content, vec, st, now in rows
                        ]
                    )

    async def update_one(
        self,
        memory_id: int,
        content: str,
        vector: list[float] | None,
        state: MemoryState,
        now: datetime,
    ) -> None:
        content_hash = hashlib.md5(content.encode("utf-8")).hexdigest()
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                if self._is_postgres():
                    if vector is not None:
                        await session.execute(
                            sa.text(
                                """
                                UPDATE group_memories
                                SET content = :content,
                                    content_hash = :content_hash,
                                    embedding = CAST(:embedding AS vector),
                                    memory_type = :memory_type,
                                    importance_score = :importance_score,
                                    decay_rate = :decay_rate,
                                    access_count = :access_count,
                                    review_count = :review_count,
                                    last_reviewed_at = :last_reviewed_at,
                                    next_review_at = :next_review_at,
                                    should_forget = false,
                                    updated_at = :updated_at
                                WHERE id = :id
                                """
                            ),
                            {
                                "id": memory_id,
                                "content": content,
                                "content_hash": content_hash,
                                "embedding": format_pg_vector(vector),
                                "memory_type": state.memory_type,
                                "importance_score": state.importance_score,
                                "decay_rate": state.decay_rate,
                                "access_count": state.access_count,
                                "review_count": state.review_count,
                                "last_reviewed_at": state.last_reviewed_at,
                                "next_review_at": state.next_review_at,
                                "updated_at": now,
                            },
                        )
                    else:
                        await session.execute(
                            sa.update(GroupMemory)
                            .where(GroupMemory.id == memory_id)
                            .values(
                                content=content,
                                content_hash=content_hash,
                                memory_type=state.memory_type,
                                importance_score=state.importance_score,
                                decay_rate=state.decay_rate,
                                access_count=state.access_count,
                                review_count=state.review_count,
                                last_reviewed_at=state.last_reviewed_at,
                                next_review_at=state.next_review_at,
                                should_forget=False,
                                updated_at=now,
                            )
                        )
                else:
                    values: dict[str, Any] = {
                        "content": content,
                        "content_hash": content_hash,
                        "memory_type": state.memory_type,
                        "importance_score": state.importance_score,
                        "decay_rate": state.decay_rate,
                        "access_count": state.access_count,
                        "review_count": state.review_count,
                        "last_reviewed_at": state.last_reviewed_at,
                        "next_review_at": state.next_review_at,
                        "should_forget": False,
                        "updated_at": now,
                    }
                    if vector is not None:
                        values["embedding"] = pack_sqlite_vector(vector)
                    await session.execute(
                        sa.update(GroupMemory)
                        .where(GroupMemory.id == memory_id)
                        .values(**values)
                    )

    async def reinforce_batch(
        self, updates: list[tuple[int, MemoryState, datetime]]
    ) -> None:
        if not updates:
            return
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                params = [
                    {
                        "id": mid,
                        "memory_type": st.memory_type,
                        "decay_rate": st.decay_rate,
                        "access_count": st.access_count,
                        "review_count": st.review_count,
                        "last_reviewed_at": st.last_reviewed_at,
                        "next_review_at": st.next_review_at,
                        "updated_at": now,
                    }
                    for mid, st, now in updates
                ]
                await session.execute(
                    sa.text(
                        """
                        UPDATE group_memories
                        SET memory_type = :memory_type,
                            decay_rate = :decay_rate,
                            access_count = :access_count,
                            review_count = :review_count,
                            last_reviewed_at = :last_reviewed_at,
                            next_review_at = :next_review_at,
                            updated_at = :updated_at
                        WHERE id = :id
                        """
                    ),
                    params,
                )

    async def delete_many(self, memory_ids: list[int]) -> None:
        if not memory_ids:
            return
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                await session.execute(
                    sa.delete(GroupMemory).where(GroupMemory.id.in_(memory_ids))
                )

    async def search(
        self, chat_id: int, query_vector: list[float], limit: int
    ) -> list[StoredMemory]:
        if limit <= 0:
            return []
        async with db_mod.AsyncSessionFactory() as session:
            if self._is_postgres():
                rows = (
                    await session.execute(
                        sa.text(
                            """
                            SELECT id, chat_id, content,
                                   (1.0 - (embedding <=> CAST(:qvec AS vector)) / 2.0) AS sim,
                                   memory_type, importance_score, decay_rate,
                                   access_count, review_count,
                                   last_reviewed_at, next_review_at, created_at
                            FROM group_memories
                            WHERE chat_id = :chat_id AND should_forget IS FALSE
                            ORDER BY embedding <=> CAST(:qvec AS vector)
                            LIMIT :limit
                            """
                        ),
                        {
                            "chat_id": chat_id,
                            "qvec": format_pg_vector(query_vector),
                            "limit": limit,
                        },
                    )
                ).all()
                return [
                    StoredMemory(
                        id=int(r[0]),
                        chat_id=int(r[1]),
                        content=str(r[2] or ""),
                        similarity=max(0.0, min(1.0, float(r[3] or 0.0))),
                        state=MemoryState(
                            memory_type=str(r[4] or "short_term"),
                            importance_score=float(r[5] if r[5] is not None else 0.5),
                            decay_rate=float(r[6] if r[6] is not None else 10.5),
                            access_count=int(r[7] or 0),
                            review_count=int(r[8] or 0),
                            last_reviewed_at=r[9],
                            next_review_at=r[10],
                        ),
                        created_at=r[11],
                    )
                    for r in rows
                ]

            # SQLite / non-pgvector fallback: numpy exact cosine over chat's active rows.
            rows = (
                await session.execute(
                    sa.select(
                        GroupMemory.id,
                        GroupMemory.chat_id,
                        GroupMemory.content,
                        GroupMemory.embedding,
                        GroupMemory.memory_type,
                        GroupMemory.importance_score,
                        GroupMemory.decay_rate,
                        GroupMemory.access_count,
                        GroupMemory.review_count,
                        GroupMemory.last_reviewed_at,
                        GroupMemory.next_review_at,
                        GroupMemory.created_at,
                    ).where(
                        GroupMemory.chat_id == chat_id,
                        GroupMemory.should_forget.is_(False),
                    )
                )
            ).all()

        if not rows:
            return []

        q = np.asarray(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0.0:
            return []
        q_unit = q / q_norm

        parsed: list[tuple[Any, np.ndarray]] = []
        for r in rows:
            blob = r[3]
            if not isinstance(blob, (bytes, bytearray)) or not blob:
                continue
            vec = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
            if vec.shape[0] != q_unit.shape[0]:
                continue
            parsed.append((r, vec))
        if not parsed:
            return []

        mat = np.vstack([p[1] for p in parsed])
        norms = np.linalg.norm(mat, axis=1)
        norms = np.where(norms == 0.0, 1.0, norms)
        scores = np.clip(((mat @ q_unit) / norms + 1.0) * 0.5, 0.0, 1.0)

        n = len(parsed)
        top_k = min(limit, n)
        if top_k < n:
            part = np.argpartition(-scores, top_k - 1)[:top_k]
            order = part[np.argsort(-scores[part])]
        else:
            order = np.argsort(-scores)

        out: list[StoredMemory] = []
        for idx in order.tolist():
            r = parsed[idx][0]
            out.append(
                StoredMemory(
                    id=int(r[0]),
                    chat_id=int(r[1]),
                    content=str(r[2] or ""),
                    similarity=float(scores[idx]),
                    state=MemoryState(
                        memory_type=str(r[4] or "short_term"),
                        importance_score=float(r[5] if r[5] is not None else 0.5),
                        decay_rate=float(r[6] if r[6] is not None else 10.5),
                        access_count=int(r[7] or 0),
                        review_count=int(r[8] or 0),
                        last_reviewed_at=r[9],
                        next_review_at=r[10],
                    ),
                    created_at=r[11],
                )
            )
        return out


# ---------------------------------------------------------------------------
# Structured LLM schemas for fact extraction & consolidation
# ---------------------------------------------------------------------------


class _ExtractedFact(BaseModel):
    text: str = Field(description="A concise, self-contained factual statement.")
    importance: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Importance score 0.0-1.0 (0.8+ enduring traits/relationships, 0.5-0.7 events/preferences, <0.5 transient).",
    )


class _FactExtractionOutput(BaseModel):
    facts: list[_ExtractedFact | str] = Field(default_factory=list)


class _ConsolidationAction(BaseModel):
    event: Literal["ADD", "UPDATE", "DELETE", "NONE"]
    text: str = ""
    id: str | None = Field(
        default=None,
        description="Numeric index ID from the existing memories list (required for UPDATE/DELETE).",
    )
    importance: float = Field(default=0.5, ge=0.0, le=1.0)


class _ConsolidationOutput(BaseModel):
    actions: list[_ConsolidationAction] = Field(default_factory=list)


_DEFAULT_FACT_EXTRACTION_PROMPT = (
    "You are an information extraction expert for group chat memories.\n"
    "Extract concise, self-contained facts, preferences, plans, notable events, "
    "and member relationships worth remembering long-term.\n"
    "Ignore greetings, filler, emojis, and trivial chit-chat.\n"
    "Use the same language as the conversation and assign each fact an "
    "importance score in [0.0, 1.0]."
)

_CONSOLIDATION_PROMPT = (
    "You are a memory manager maintaining a group's long-term knowledge base.\n"
    "Compare newly extracted facts against existing related memories and emit "
    "minimal actions:\n"
    "- ADD: genuinely new fact not already covered.\n"
    "- UPDATE: refines, corrects, or enriches an existing memory (provide its `id`).\n"
    "- DELETE: existing memory is directly contradicted or obsolete (provide its `id`).\n"
    "- NONE: already faithfully recorded; no change needed.\n"
    "Keep each memory concise, factual, and in the same language as the input."
)


# ---------------------------------------------------------------------------
# Public GroupMemoryService
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GroupMemoryAddResult:
    results: list[dict[str, Any]]
    usage: RunUsage | None = None


@dataclass(slots=True)
class GroupMemorySearchResult:
    results: list[dict[str, Any]]
    usage: RunUsage | None = None


class GroupMemoryService:
    """Native async group memory service backed by kmua's main DB."""

    def __init__(
        self,
        config: GroupMemoryConfig,
        *,
        store: _MainDbMemoryStore | None = None,
        embedder: Embedder | None = None,
        extractor_agent: Agent[None, _FactExtractionOutput] | None = None,
        consolidator_agent: Agent[None, _ConsolidationOutput] | None = None,
    ) -> None:
        self.config = config
        self.ebbinghaus = EbbinghausEngine(config.ebbinghaus)
        self._store = store or _MainDbMemoryStore()
        self._embedder = embedder
        self._extractor = extractor_agent
        self._consolidator = consolidator_agent
        self._initialized = False

    def _build_models(self) -> None:
        if self._embedder is None:
            embed_model = agent_provider.make_embed_model(self.config.embed_model_spec)
            embed_settings: EmbeddingSettings | None = None
            if embed_model.system != "ollama" and self.config.embed_dims > 0:
                embed_settings = EmbeddingSettings(dimensions=self.config.embed_dims)
            self._embedder = Embedder(embed_model, settings=embed_settings)

        if self._extractor is None or self._consolidator is None:
            chat_model = agent_provider.make_chat_model(self.config.llm_model_spec)
            if self._extractor is None:
                self._extractor = Agent(
                    model=chat_model,
                    output_type=_FactExtractionOutput,
                    system_prompt=(
                        self.config.custom_fact_extraction_prompt
                        or _DEFAULT_FACT_EXTRACTION_PROMPT
                    ),
                    capabilities=[trace.AgentTraceCapability()],
                    retries=2,
                )
            if self._consolidator is None:
                self._consolidator = Agent(
                    model=chat_model,
                    output_type=_ConsolidationOutput,
                    system_prompt=_CONSOLIDATION_PROMPT,
                    capabilities=[trace.AgentTraceCapability()],
                    retries=2,
                )

    async def initialize(self) -> None:
        if self._initialized:
            return
        self._build_models()
        self._initialized = True

    async def _embed_texts(
        self, texts: list[str]
    ) -> tuple[list[list[float]], RunUsage | None]:
        assert self._embedder is not None
        if not texts:
            return [], None
        result = await self._embedder.embed_documents(texts)
        usage: RunUsage | None = None
        emb_usage = getattr(result, "usage", None)
        if emb_usage is not None:
            usage = RunUsage()
            usage.incr(emb_usage)
        return [list(v) for v in result.embeddings], usage

    async def _embed_query(self, query: str) -> tuple[list[float], RunUsage | None]:
        assert self._embedder is not None
        result = await self._embedder.embed_query(query)
        usage: RunUsage | None = None
        emb_usage = getattr(result, "usage", None)
        if emb_usage is not None:
            usage = RunUsage()
            usage.incr(emb_usage)
        return list(result.embeddings[0]), usage

    async def search(
        self,
        query: str,
        *,
        chat_id: int,
        limit: int = 10,
        threshold: float | None = None,
    ) -> GroupMemorySearchResult:
        """Semantic search with Ebbinghaus retention reranking & async reinforcement."""
        if not query.strip() or limit <= 0:
            return GroupMemorySearchResult(results=[], usage=None)

        q_vec, emb_usage = await self._embed_query(query)
        overfetch = min(max(limit * 3, 20), 60)
        candidates = await self._store.search(chat_id, q_vec, overfetch)
        if not candidates:
            return GroupMemorySearchResult(results=[], usage=emb_usage)

        now = datetime.now(UTC)
        scored: list[tuple[float, StoredMemory]] = []
        for item in candidates:
            if not item.content:
                continue
            blended = self.ebbinghaus.blend_score(
                item.similarity, item.state, item.created_at, now=now
            )
            if threshold is not None and blended < threshold:
                continue
            scored.append((blended, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:limit]

        if self.ebbinghaus.cfg.enabled and top:
            updates = [
                (item.id, self.ebbinghaus.reinforce(item.state, now=now), now)
                for _, item in top
            ]
            common.spawn(
                self._persist_reinforcements(updates),
                name=f"group-memory-reinforce-{chat_id}",
            )

        return GroupMemorySearchResult(
            results=[
                {
                    "id": item.id,
                    "memory": item.content,
                    "score": score,
                    "memory_type": item.state.memory_type,
                    "importance_score": item.state.importance_score,
                    "created_at": item.created_at,
                }
                for score, item in top
            ],
            usage=emb_usage,
        )

    async def _persist_reinforcements(
        self, updates: list[tuple[int, MemoryState, datetime]]
    ) -> None:
        try:
            await self._store.reinforce_batch(updates)
        except Exception as e:
            logger.debug(
                f"group_memory: background reinforcement failed: {e.__class__.__name__}: {e}"
            )

    async def add(
        self,
        content: str,
        *,
        chat_id: int,
        infer: bool = True,
        prompt: str | None = None,
    ) -> GroupMemoryAddResult:
        """Extract facts (when ``infer=True``), consolidate with existing memories, and persist."""
        text = content.strip()
        if not text:
            return GroupMemoryAddResult(results=[], usage=None)

        now = datetime.now(UTC)
        total_usage = RunUsage()

        if not infer:
            vecs, emb_usage = await self._embed_texts([text])
            vec = vecs[0]
            mid = generate_memory_id()
            st = self.ebbinghaus.initial_state(0.6, now=now)
            await self._store.insert_many([(mid, chat_id, text, vec, st, now)])
            return GroupMemoryAddResult(
                results=[{"id": mid, "memory": text, "event": "ADD"}],
                usage=emb_usage,
            )

        assert self._extractor is not None and self._consolidator is not None

        # Step 1: Extract structured facts + importance in a single LLM call.
        extract_input = f"{prompt}\n\n{text}" if prompt else text
        extract_res = await self._extractor.run(extract_input)
        if extract_res.usage is not None:
            total_usage.incr(extract_res.usage)

        facts: list[tuple[str, float]] = []
        for raw_fact in extract_res.output.facts:
            if isinstance(raw_fact, str):
                cleaned = raw_fact.strip()
                if cleaned:
                    facts.append((cleaned, 0.5))
            else:
                cleaned = raw_fact.text.strip()
                if cleaned:
                    facts.append((cleaned, float(raw_fact.importance)))

        if not facts:
            return GroupMemoryAddResult(
                results=[],
                usage=total_usage if total_usage.requests > 0 else None,
            )

        # Step 2: Batch-embed extracted facts and search existing related memories.
        fact_texts = [f[0] for f in facts]
        fact_vectors, emb_usage_1 = await self._embed_texts(fact_texts)
        if emb_usage_1 is not None:
            total_usage.incr(emb_usage_1)

        existing_by_id: dict[int, StoredMemory] = {}
        search_results = await asyncio.gather(
            *(self._store.search(chat_id, vec, 5) for vec in fact_vectors)
        )
        for hits in search_results:
            for item in hits:
                if item.content:
                    existing_by_id[item.id] = item

        # Fast path: no related existing memories -> insert directly (saves 1 LLM call).
        if not existing_by_id:
            to_insert = []
            out_results = []
            for (ftext, imp), vec in zip(facts, fact_vectors):
                mid = generate_memory_id()
                st = self.ebbinghaus.initial_state(imp, now=now)
                to_insert.append((mid, chat_id, ftext, vec, st, now))
                out_results.append({"id": mid, "memory": ftext, "event": "ADD"})
            await self._store.insert_many(to_insert)
            return GroupMemoryAddResult(
                results=out_results,
                usage=total_usage if total_usage.requests > 0 else None,
            )

        # Step 3: Consolidate against existing related memories.
        idx_to_mem: dict[str, StoredMemory] = {}
        existing_lines: list[str] = []
        for idx, item in enumerate(existing_by_id.values()):
            idx_key = str(idx)
            idx_to_mem[idx_key] = item
            existing_lines.append(f"[{idx_key}] {item.content}")

        fact_lines = [f"- {ftext} (importance={imp:.2f})" for ftext, imp in facts]
        consolidation_prompt = (
            "Existing memories:\n"
            + "\n".join(existing_lines)
            + "\n\nNewly extracted facts:\n"
            + "\n".join(fact_lines)
        )
        cons_res = await self._consolidator.run(consolidation_prompt)
        if cons_res.usage is not None:
            total_usage.incr(cons_res.usage)

        vec_by_text = dict(zip(fact_texts, fact_vectors))
        need_embed: list[str] = []
        for act in cons_res.output.actions:
            act_text = act.text.strip()
            if act.event in ("ADD", "UPDATE") and act_text and act_text not in vec_by_text:
                need_embed.append(act_text)
        if need_embed:
            new_vecs, emb_usage_2 = await self._embed_texts(need_embed)
            if emb_usage_2 is not None:
                total_usage.incr(emb_usage_2)
            for t, v in zip(need_embed, new_vecs):
                vec_by_text[t] = v

        to_insert = []
        to_delete: list[int] = []
        out_results = []

        for act in cons_res.output.actions:
            act_text = act.text.strip()
            if act.event == "ADD" and act_text:
                vec = vec_by_text.get(act_text)
                if vec is None:
                    continue
                mid = generate_memory_id()
                st = self.ebbinghaus.initial_state(act.importance, now=now)
                to_insert.append((mid, chat_id, act_text, vec, st, now))
                out_results.append({"id": mid, "memory": act_text, "event": "ADD"})
            elif act.event == "UPDATE" and act_text and act.id in idx_to_mem:
                target = idx_to_mem[act.id]
                vec = vec_by_text.get(act_text)
                st = self.ebbinghaus.reinforce(target.state, now=now)
                st.importance_score = round(
                    max(st.importance_score, float(act.importance)), 3
                )
                await self._store.update_one(target.id, act_text, vec, st, now)
                out_results.append(
                    {"id": target.id, "memory": act_text, "event": "UPDATE"}
                )
            elif act.event == "DELETE" and act.id in idx_to_mem:
                target = idx_to_mem[act.id]
                to_delete.append(target.id)
                out_results.append(
                    {"id": target.id, "memory": target.content, "event": "DELETE"}
                )

        if to_insert:
            await self._store.insert_many(to_insert)
        if to_delete:
            await self._store.delete_many(to_delete)

        return GroupMemoryAddResult(
            results=out_results,
            usage=total_usage if total_usage.requests > 0 else None,
        )


__all__ = [
    "EbbinghausConfig",
    "EbbinghausEngine",
    "GroupMemoryAddResult",
    "GroupMemoryConfig",
    "GroupMemorySearchResult",
    "GroupMemoryService",
    "MemoryState",
    "format_pg_vector",
    "generate_memory_id",
    "pack_sqlite_vector",
]
