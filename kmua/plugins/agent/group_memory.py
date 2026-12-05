"""Native async group long-term memory with Ebbinghaus decay & reinforcement.

Replaces the external ``powermem`` dependency while remaining 100% compatible
with existing production PostgreSQL ``public.kmua`` tables (``id BIGINT``,
``vector vector(D)``, ``payload JSONB``, ``created_at TIMESTAMP``) as well as
existing ``powermem.json`` deployment configs.

Key properties:
- Pure async PostgreSQL (``asyncpg`` + ``pgvector``) and SQLite (``aiosqlite``
  + ``numpy``) backends; zero synchronous connection pools.
- Automatic non-blocking index creation on PostgreSQL (``((payload->>'user_id'))``
  B-tree + ``HNSW``/``DiskANN``) using literal JSON key filters so generic plans
  always use the B-tree index.
- Ebbinghaus forgetting curve (``R = exp(-t / (24 * S))``), importance tiers
  (``working`` / ``short_term`` / ``long_term``), automatic promotion, and
  batched background access reinforcement (zero write latency on ``search``).
- LLM fact extraction and ``ADD``/``UPDATE``/``DELETE`` consolidation built on
  ``pydantic-ai`` with direct ``RunUsage`` accounting and pooled HTTP clients.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiosqlite
import numpy as np
import orjson
from pydantic import BaseModel, Field
from pydantic_ai import Agent, Embedder
from pydantic_ai.embeddings import EmbeddingModel, EmbeddingSettings
from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage

from kmua import common
from kmua.common.http import get_agent_direct_http_client, get_agent_http_client
from kmua.config import app_config
from kmua.logger import logger

from . import provider as agent_provider
from . import trace

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SNOWFLAKE_EPOCH_MS = 1704067200000  # 2024-01-01T00:00:00Z
_last_snowflake_ms = 0
_last_snowflake_seq = 0


def _generate_id() -> int:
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


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"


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
    forget_retention_threshold: float = 0.05
    review_intervals_hours: tuple[float, ...] = (1.0, 6.0, 24.0, 72.0, 168.0)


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

    def build_initial_metadata(
        self, importance: float = 0.5, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or datetime.now(UTC)
        imp = max(0.0, min(1.0, float(importance)))
        memory_type = self.classify(imp)
        strength = self.base_strength(memory_type)
        first_review = now + timedelta(hours=self.cfg.review_intervals_hours[0])
        return {
            "importance_score": round(imp, 3),
            "memory_type": memory_type,
            "access_count": 0,
            "intelligence": {
                "importance_score": round(imp, 3),
                "memory_type": memory_type,
                "decay_rate": strength,
                "review_count": 0,
                "last_reviewed": now.isoformat(),
                "next_review": first_review.isoformat(),
            },
        }

    def retention(
        self,
        metadata: dict[str, Any] | None,
        created_at: Any,
        now: datetime | None = None,
    ) -> float:
        if not self.cfg.enabled:
            return 1.0
        now = now or datetime.now(UTC)
        meta = metadata or {}
        intel = meta.get("intelligence") or {}
        memory_type = str(
            meta.get("memory_type") or intel.get("memory_type") or "short_term"
        )
        base_s = float(intel.get("decay_rate") or self.base_strength(memory_type))
        review_count = int(intel.get("review_count") or 0)
        eff_strength = max(
            0.1, base_s * (1.0 + self.cfg.reinforcement_factor * review_count)
        )
        anchor = _parse_dt(intel.get("last_reviewed") or created_at)
        hours = max(0.0, (now - anchor).total_seconds() / 3600.0)
        return max(0.0, min(1.0, math.exp(-hours / (24.0 * eff_strength))))

    def blend_score(
        self,
        similarity: float,
        metadata: dict[str, Any] | None,
        created_at: Any,
        now: datetime | None = None,
    ) -> float:
        if not self.cfg.enabled:
            return similarity
        ret = self.retention(metadata, created_at, now=now)
        w = max(0.0, min(1.0, self.cfg.decay_weight))
        return similarity * ((1.0 - w) + w * ret)

    def reinforce_metadata(
        self,
        metadata: dict[str, Any] | None,
        created_at: Any,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute updated metadata after a memory is retrieved in search."""
        now = now or datetime.now(UTC)
        meta = dict(metadata or {})
        intel = dict(meta.get("intelligence") or {})

        memory_type = str(
            meta.get("memory_type") or intel.get("memory_type") or "short_term"
        )
        importance = float(
            meta.get("importance_score")
            if meta.get("importance_score") is not None
            else intel.get("importance_score", 0.5)
        )
        access_count = int(meta.get("access_count") or 0) + 1
        review_count = int(intel.get("review_count") or 0)

        # Advance review count if past next_review (or legacy row with no schedule).
        next_review_raw = intel.get("next_review")
        if next_review_raw is None or now >= _parse_dt(next_review_raw):
            review_count += 1
            intervals = self.cfg.review_intervals_hours
            idx = min(review_count, len(intervals) - 1)
            next_review = now + timedelta(hours=intervals[idx])
            intel["last_reviewed"] = now.isoformat()
            intel["next_review"] = next_review.isoformat()
            intel["review_count"] = review_count

        # Promote memory tier on repeated recall.
        if (
            memory_type == "working"
            and access_count >= self.cfg.promote_to_short_accesses
        ):
            memory_type = "short_term"
        elif (
            memory_type == "short_term"
            and access_count >= self.cfg.promote_to_long_accesses
        ):
            memory_type = "long_term"

        intel["memory_type"] = memory_type
        intel["importance_score"] = round(importance, 3)
        intel["decay_rate"] = self.base_strength(memory_type)

        meta["memory_type"] = memory_type
        meta["importance_score"] = round(importance, 3)
        meta["access_count"] = access_count
        meta["should_forget"] = False
        meta["intelligence"] = intel
        return meta


# ---------------------------------------------------------------------------
# Configuration parsing (supports native settings + legacy powermem.json)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GroupMemoryConfig:
    backend: Literal["pgvector", "sqlite"] = "sqlite"
    # PostgreSQL settings
    pg_dsn: str | None = None
    pg_collection: str = "kmua"
    pg_use_hnsw: bool = True
    pg_use_diskann: bool = False
    pg_min_pool: int = 1
    pg_max_pool: int = 10
    # SQLite settings
    sqlite_path: str = "./data/group_memory.db"
    # Model / embedder settings (None => use kmua's configured agent providers)
    llm_model_spec: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model_name: str | None = None
    embed_model_spec: str | None = None
    embed_provider_type: str = "openai"  # "openai" | "ollama"
    embed_base_url: str | None = None
    embed_api_key: str | None = None
    embed_model_name: str | None = None
    embed_dims: int = 1024
    custom_fact_extraction_prompt: str | None = None
    ebbinghaus: EbbinghausConfig = field(default_factory=EbbinghausConfig)

    @classmethod
    def from_legacy_powermem_dict(cls, raw: dict[str, Any]) -> "GroupMemoryConfig":
        """Parse an existing ``powermem.json`` dict without breaking deployments."""
        vs = raw.get("vector_store") or raw.get("database") or {}
        vs_provider = str(vs.get("provider", "sqlite")).lower()
        vs_cfg = vs.get("config") or {}

        embed = raw.get("embedder") or raw.get("embedding") or {}
        embed_provider = str(embed.get("provider", "openai")).lower()
        embed_cfg = embed.get("config") or {}

        llm = raw.get("llm") or {}
        llm_cfg = llm.get("config") or {}

        intel = raw.get("intelligent_memory") or raw.get("intelligence") or {}
        eb_raw = intel.get("ebbinghaus") or intel
        eb_cfg = EbbinghausConfig(
            enabled=bool(intel.get("enabled", True)),
            decay_rate=float(eb_raw.get("decay_rate", 1.5)),
            reinforcement_factor=float(eb_raw.get("reinforcement_factor", 0.3)),
            decay_weight=float(eb_raw.get("decay_weight", 0.25)),
        )

        dims = int(
            embed_cfg.get("embedding_dims")
            or vs_cfg.get("embedding_model_dims")
            or app_config.agent_group_memory_embed_dimensions
            or 1024
        )

        pg_dsn: str | None = None
        backend: Literal["pgvector", "sqlite"] = "sqlite"
        pg_collection = "kmua"
        sqlite_path = "./data/group_memory.db"

        if vs_provider in ("pgvector", "postgres", "postgresql"):
            backend = "pgvector"
            pg_collection = str(vs_cfg.get("collection_name") or "kmua")
            if vs_cfg.get("connection_string"):
                pg_dsn = str(vs_cfg["connection_string"])
            else:
                user = vs_cfg.get("user") or os.getenv("POSTGRES_USER", "postgres")
                password = vs_cfg.get("password") or os.getenv("POSTGRES_PASSWORD", "")
                host = vs_cfg.get("host") or os.getenv("POSTGRES_HOST", "127.0.0.1")
                port = vs_cfg.get("port") or os.getenv("POSTGRES_PORT", 5432)
                dbname = vs_cfg.get("dbname") or os.getenv("POSTGRES_DATABASE", "postgres")
                pg_dsn = f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
                sslmode = vs_cfg.get("sslmode")
                if sslmode and "sslmode=" not in pg_dsn:
                    sep = "&" if "?" in pg_dsn else "?"
                    pg_dsn = f"{pg_dsn}{sep}sslmode={sslmode}"
        else:
            sqlite_path = str(vs_cfg.get("database_path") or "./data/group_memory.db")

        return cls(
            backend=backend,
            pg_dsn=pg_dsn,
            pg_collection=pg_collection,
            pg_use_hnsw=bool(vs_cfg.get("hnsw", True)),
            pg_use_diskann=bool(vs_cfg.get("diskann", False)),
            pg_min_pool=int(vs_cfg.get("minconn", 1) or 1),
            pg_max_pool=max(5, int(vs_cfg.get("maxconn", 10) or 10)),
            sqlite_path=sqlite_path,
            llm_base_url=(
                llm_cfg.get("openai_base_url")
                or llm_cfg.get("base_url")
                or llm_cfg.get("ollama_base_url")
            ),
            llm_api_key=llm_cfg.get("api_key"),
            llm_model_name=llm_cfg.get("model"),
            embed_provider_type="ollama" if embed_provider == "ollama" else "openai",
            embed_base_url=(
                embed_cfg.get("openai_base_url")
                or embed_cfg.get("base_url")
                or embed_cfg.get("ollama_base_url")
            ),
            embed_api_key=embed_cfg.get("api_key"),
            embed_model_name=embed_cfg.get("model"),
            embed_dims=dims,
            custom_fact_extraction_prompt=raw.get("custom_fact_extraction_prompt")
            or app_config.agent_group_memory_custom_fact_extraction_prompt
            or app_config.agent_powermem_custom_fact_extraction_prompt,
            ebbinghaus=eb_cfg,
        )

    @classmethod
    def from_app_config(cls) -> "GroupMemoryConfig | None":
        if app_config.agent_powermem_config is not None:
            return cls.from_legacy_powermem_dict(app_config.agent_powermem_config)
        db_url = app_config.agent_group_memory_db_url
        if not db_url:
            return None
        backend: Literal["pgvector", "sqlite"] = (
            "pgvector"
            if db_url.startswith(("postgresql://", "postgres://", "postgresql+"))
            else "sqlite"
        )
        pg_dsn = None
        sqlite_path = "./data/group_memory.db"
        if backend == "pgvector":
            # Strip SQLAlchemy dialect prefix (e.g. postgresql+asyncpg:// -> postgresql://)
            pg_dsn = re.sub(r"^postgresql\+[a-z0-9_]+://", "postgresql://", db_url)
        else:
            sqlite_path = re.sub(r"^sqlite(\+[a-z0-9_]+)?:///", "", db_url)
        return cls(
            backend=backend,
            pg_dsn=pg_dsn,
            pg_collection=app_config.agent_group_memory_collection,
            sqlite_path=sqlite_path,
            llm_model_spec=(
                app_config.agent_group_memory_model
                or app_config.agent_model_small
                or app_config.agent_model
            ),
            embed_model_spec=(
                app_config.agent_group_memory_embed_model
                or app_config.agent_sticker_embed_model
            ),
            embed_dims=app_config.agent_group_memory_embed_dimensions,
            custom_fact_extraction_prompt=(
                app_config.agent_group_memory_custom_fact_extraction_prompt
                or app_config.agent_powermem_custom_fact_extraction_prompt
            ),
            ebbinghaus=EbbinghausConfig(
                enabled=app_config.agent_group_memory_decay_enabled,
                decay_rate=app_config.agent_group_memory_decay_rate,
            ),
        )


# ---------------------------------------------------------------------------
# Storage backends (PostgreSQL asyncpg+pgvector & SQLite aiosqlite+numpy)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class StoredMemory:
    id: int
    memory: str
    score: float
    metadata: dict[str, Any]
    created_at: Any
    updated_at: Any = None
    payload: dict[str, Any] = field(default_factory=dict)


class _VectorBackend:
    async def initialize(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def insert_many(
        self, rows: list[tuple[int, list[float], dict[str, Any]]]
    ) -> None:
        raise NotImplementedError

    async def update_one(
        self,
        memory_id: int,
        vector: list[float] | None,
        payload: dict[str, Any],
    ) -> None:
        raise NotImplementedError

    async def update_payloads_batch(
        self, updates: list[tuple[int, dict[str, Any]]]
    ) -> None:
        raise NotImplementedError

    async def delete_many(self, memory_ids: list[int]) -> None:
        raise NotImplementedError

    async def search(
        self, user_id: str, query_vector: list[float], limit: int
    ) -> list[StoredMemory]:
        raise NotImplementedError


class _PgVectorBackend(_VectorBackend):
    """Pure-async PostgreSQL + pgvector backend compatible with ``public.kmua``."""

    def __init__(self, cfg: GroupMemoryConfig) -> None:
        if not _SAFE_IDENT_RE.match(cfg.pg_collection):
            raise ValueError(f"Invalid collection name: {cfg.pg_collection!r}")
        if not cfg.pg_dsn:
            raise ValueError("PostgreSQL DSN is required for pgvector backend")
        self._cfg = cfg
        self._table = cfg.pg_collection
        self._pool: Any = None

    async def initialize(self) -> None:
        import asyncpg

        async def _init_conn(conn: Any) -> None:
            await conn.set_type_codec(
                "jsonb",
                encoder=lambda v: orjson.dumps(v).decode("utf-8"),
                decoder=orjson.loads,
                schema="pg_catalog",
            )

        self._pool = await asyncpg.create_pool(
            dsn=self._cfg.pg_dsn,
            min_size=self._cfg.pg_min_pool,
            max_size=self._cfg.pg_max_pool,
            init=_init_conn,
        )
        async with self._pool.acquire() as conn:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    id BIGINT PRIMARY KEY,
                    vector vector({self._cfg.embed_dims}),
                    payload JSONB,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await self._ensure_indexes(conn)

    async def _ensure_indexes(self, conn: Any) -> None:
        col = self._table
        user_idx = f"ix_{col}_payload_user_id"
        hnsw_idx = f"ix_{col}_vector_hnsw"
        diskann_idx = f"ix_{col}_vector_diskann"
        existing = {
            r["indexname"]
            for r in await conn.fetch(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = $1",
                col,
            )
        }
        if user_idx not in existing:
            logger.info(
                f"group_memory: creating B-tree index {user_idx} on {col}((payload->>'user_id'))"
            )
            await conn.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {user_idx} "
                f"ON {col} ((payload->>'user_id'))"
            )

        has_vec_idx = any(
            "hnsw" in name or "ivfflat" in name or "diskann" in name
            for name in existing
        )
        if not has_vec_idx:
            use_diskann = False
            if self._cfg.pg_use_diskann and self._cfg.embed_dims < 2000:
                ext = await conn.fetchval(
                    "SELECT 1 FROM pg_extension WHERE extname = 'vectorscale'"
                )
                use_diskann = bool(ext)
            if use_diskann:
                logger.info(f"group_memory: creating DiskANN index {diskann_idx} on {col}")
                await conn.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {diskann_idx} "
                    f"ON {col} USING diskann (vector)"
                )
            elif self._cfg.pg_use_hnsw:
                logger.info(
                    f"group_memory: creating HNSW index {hnsw_idx} on {col}(vector vector_cosine_ops)"
                )
                await conn.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {hnsw_idx} "
                    f"ON {col} USING hnsw (vector vector_cosine_ops)"
                )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def insert_many(
        self, rows: list[tuple[int, list[float], dict[str, Any]]]
    ) -> None:
        if not rows or self._pool is None:
            return
        records = [(mid, _vector_literal(vec), payload) for mid, vec, payload in rows]
        async with self._pool.acquire() as conn:
            await conn.executemany(
                f"INSERT INTO {self._table} (id, vector, payload) VALUES ($1, $2::vector, $3::jsonb)",
                records,
            )

    async def update_one(
        self,
        memory_id: int,
        vector: list[float] | None,
        payload: dict[str, Any],
    ) -> None:
        if self._pool is None:
            return
        async with self._pool.acquire() as conn:
            if vector is not None:
                await conn.execute(
                    f"UPDATE {self._table} SET vector = $1::vector, payload = $2::jsonb WHERE id = $3",
                    _vector_literal(vector),
                    payload,
                    memory_id,
                )
            else:
                await conn.execute(
                    f"UPDATE {self._table} SET payload = $1::jsonb WHERE id = $2",
                    payload,
                    memory_id,
                )

    async def update_payloads_batch(
        self, updates: list[tuple[int, dict[str, Any]]]
    ) -> None:
        if not updates or self._pool is None:
            return
        ids = [mid for mid, _ in updates]
        payloads = [payload for _, payload in updates]
        async with self._pool.acquire() as conn:
            await conn.execute(
                f"""
                UPDATE {self._table} AS t
                SET payload = u.payload
                FROM unnest($1::bigint[], $2::jsonb[]) AS u(id, payload)
                WHERE t.id = u.id
                """,
                ids,
                payloads,
            )

    async def delete_many(self, memory_ids: list[int]) -> None:
        if not memory_ids or self._pool is None:
            return
        async with self._pool.acquire() as conn:
            await conn.execute(
                f"DELETE FROM {self._table} WHERE id = ANY($1::bigint[])",
                memory_ids,
            )

    async def search(
        self, user_id: str, query_vector: list[float], limit: int
    ) -> list[StoredMemory]:
        if self._pool is None or limit <= 0:
            return []
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT id, vector <=> $1::vector AS distance, payload, created_at
                FROM {self._table}
                WHERE payload->>'user_id' = $2
                ORDER BY distance
                LIMIT $3
                """,
                _vector_literal(query_vector),
                user_id,
                limit,
            )
        results: list[StoredMemory] = []
        for r in rows:
            payload = r["payload"] if isinstance(r["payload"], dict) else {}
            dist = float(r["distance"]) if r["distance"] is not None else 2.0
            sim = max(0.0, min(1.0, 1.0 - dist / 2.0))
            results.append(
                StoredMemory(
                    id=int(r["id"]),
                    memory=str(payload.get("data") or ""),
                    score=sim,
                    metadata=dict(payload.get("metadata") or {}),
                    created_at=payload.get("created_at") or r["created_at"],
                    updated_at=payload.get("updated_at"),
                    payload=payload,
                )
            )
        return results


class _SqliteVectorBackend(_VectorBackend):
    """Lightweight async SQLite + numpy backend for local/dev/test deployments."""

    def __init__(self, cfg: GroupMemoryConfig) -> None:
        self._path = Path(cfg.sqlite_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY,
                user_id TEXT NOT NULL,
                embedding BLOB NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_memories_user_id ON memories(user_id);
            """
        )
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def insert_many(
        self, rows: list[tuple[int, list[float], dict[str, Any]]]
    ) -> None:
        if not rows or self._conn is None:
            return
        now_iso = datetime.now(UTC).isoformat()
        records = [
            (
                mid,
                str(payload.get("user_id") or ""),
                np.asarray(vec, dtype=np.float16).tobytes(),
                orjson.dumps(payload).decode("utf-8"),
                str(payload.get("created_at") or now_iso),
            )
            for mid, vec, payload in rows
        ]
        async with self._lock:
            await self._conn.executemany(
                "INSERT OR REPLACE INTO memories (id, user_id, embedding, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                records,
            )
            await self._conn.commit()

    async def update_one(
        self,
        memory_id: int,
        vector: list[float] | None,
        payload: dict[str, Any],
    ) -> None:
        if self._conn is None:
            return
        payload_txt = orjson.dumps(payload).decode("utf-8")
        async with self._lock:
            if vector is not None:
                blob = np.asarray(vector, dtype=np.float16).tobytes()
                await self._conn.execute(
                    "UPDATE memories SET embedding = ?, payload = ? WHERE id = ?",
                    (blob, payload_txt, memory_id),
                )
            else:
                await self._conn.execute(
                    "UPDATE memories SET payload = ? WHERE id = ?",
                    (payload_txt, memory_id),
                )
            await self._conn.commit()

    async def update_payloads_batch(
        self, updates: list[tuple[int, dict[str, Any]]]
    ) -> None:
        if not updates or self._conn is None:
            return
        records = [
            (orjson.dumps(payload).decode("utf-8"), mid) for mid, payload in updates
        ]
        async with self._lock:
            await self._conn.executemany(
                "UPDATE memories SET payload = ? WHERE id = ?", records
            )
            await self._conn.commit()

    async def delete_many(self, memory_ids: list[int]) -> None:
        if not memory_ids or self._conn is None:
            return
        placeholders = ",".join("?" * len(memory_ids))
        async with self._lock:
            await self._conn.execute(
                f"DELETE FROM memories WHERE id IN ({placeholders})", memory_ids
            )
            await self._conn.commit()

    async def search(
        self, user_id: str, query_vector: list[float], limit: int
    ) -> list[StoredMemory]:
        if self._conn is None or limit <= 0:
            return []
        rows = await self._conn.execute_fetchall(
            "SELECT id, embedding, payload, created_at FROM memories WHERE user_id = ?",
            (user_id,),
        )
        if not rows:
            return []
        q = np.asarray(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0.0:
            return []
        q_unit = q / q_norm

        parsed: list[tuple[int, np.ndarray, dict[str, Any], Any]] = []
        for mid, blob, payload_txt, created_at in rows:
            if not blob:
                continue
            vec = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
            if vec.shape[0] != q_unit.shape[0]:
                continue
            payload = orjson.loads(payload_txt) if payload_txt else {}
            parsed.append((int(mid), vec, payload, created_at))
        if not parsed:
            return []

        mat = np.vstack([p[1] for p in parsed])
        norms = np.linalg.norm(mat, axis=1)
        norms = np.where(norms == 0.0, 1.0, norms)
        # Cosine similarity mapped to [0, 1] matching pgvector (1 - cosine_distance / 2).
        cos_sim = (mat @ q_unit) / norms
        scores = np.clip((cos_sim + 1.0) * 0.5, 0.0, 1.0)

        n = len(parsed)
        top_k = min(limit, n)
        if top_k < n:
            part = np.argpartition(-scores, top_k - 1)[:top_k]
            order = part[np.argsort(-scores[part])]
        else:
            order = np.argsort(-scores)

        out: list[StoredMemory] = []
        for idx in order.tolist():
            mid, _, payload, created_at = parsed[idx]
            out.append(
                StoredMemory(
                    id=mid,
                    memory=str(payload.get("data") or ""),
                    score=float(scores[idx]),
                    metadata=dict(payload.get("metadata") or {}),
                    created_at=payload.get("created_at") or created_at,
                    updated_at=payload.get("updated_at"),
                    payload=payload,
                )
            )
        return out


# ---------------------------------------------------------------------------
# Structured LLM schemas for fact extraction & memory consolidation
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
# Main GroupMemoryService
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GroupMemoryAddResult:
    results: list[dict[str, Any]]
    usage: RunUsage | None = None


class GroupMemoryService:
    """Native async group memory service replacing ``powermem.AsyncMemory``."""

    def __init__(
        self,
        config: GroupMemoryConfig,
        *,
        backend: _VectorBackend | None = None,
        embedder: Embedder | None = None,
        extractor_agent: Agent[None, _FactExtractionOutput] | None = None,
        consolidator_agent: Agent[None, _ConsolidationOutput] | None = None,
    ) -> None:
        self.config = config
        self.ebbinghaus = EbbinghausEngine(config.ebbinghaus)
        self._backend: _VectorBackend = backend or (
            _PgVectorBackend(config)
            if config.backend == "pgvector"
            else _SqliteVectorBackend(config)
        )
        self._embedder = embedder
        self._extractor = extractor_agent
        self._consolidator = consolidator_agent
        self._initialized = False

    def _build_models(self) -> None:
        if self._embedder is None:
            embed_model = self._make_embed_model()
            embed_settings: EmbeddingSettings | None = None
            if embed_model.system != "ollama" and self.config.embed_dims > 0:
                embed_settings = EmbeddingSettings(dimensions=self.config.embed_dims)
            self._embedder = Embedder(embed_model, settings=embed_settings)

        if self._extractor is None or self._consolidator is None:
            chat_model = self._make_chat_model()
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

    def _make_chat_model(self) -> Any:
        if self.config.llm_model_spec:
            return agent_provider.make_chat_model(self.config.llm_model_spec)
        if not self.config.llm_model_name:
            fallback_spec = app_config.agent_model_small or app_config.agent_model
            if fallback_spec:
                return agent_provider.make_chat_model(fallback_spec)
            raise ValueError("Group memory LLM model is not configured")
        http_client = get_agent_http_client(None) or get_agent_direct_http_client()
        openai_provider = OpenAIProvider(
            base_url=self.config.llm_base_url,
            api_key=self.config.llm_api_key or "unused",
            http_client=http_client,
        )
        return OpenAIChatModel(
            model_name=self.config.llm_model_name, provider=openai_provider
        )

    def _make_embed_model(self) -> EmbeddingModel:
        if self.config.embed_model_spec:
            return agent_provider.make_embed_model(self.config.embed_model_spec)
        if not self.config.embed_model_name:
            if app_config.agent_sticker_embed_model:
                return agent_provider.make_embed_model(
                    app_config.agent_sticker_embed_model
                )
            raise ValueError("Group memory embedding model is not configured")
        http_client = get_agent_http_client(None) or get_agent_direct_http_client()
        if self.config.embed_provider_type == "ollama":
            return agent_provider.OllamaEmbeddingModel(
                self.config.embed_model_name,
                base_url=self.config.embed_base_url or "http://127.0.0.1:11434",
                api_key=self.config.embed_api_key,
                http_client=http_client,
            )
        openai_provider = OpenAIProvider(
            base_url=self.config.embed_base_url,
            api_key=self.config.embed_api_key or "unused",
            http_client=http_client,
        )
        return OpenAIEmbeddingModel(
            model_name=self.config.embed_model_name, provider=openai_provider
        )

    async def initialize(self) -> None:
        if self._initialized:
            return
        self._build_models()
        await self._backend.initialize()
        self._initialized = True

    async def close(self) -> None:
        await self._backend.close()
        self._initialized = False

    async def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        assert self._embedder is not None
        if not texts:
            return []
        result = await self._embedder.embed_documents(texts)
        return [list(v) for v in result.embeddings]

    async def _embed_query(self, query: str) -> list[float]:
        assert self._embedder is not None
        result = await self._embedder.embed_query(query)
        return list(result.embeddings[0])

    async def search(
        self,
        query: str,
        *,
        user_id: str,
        limit: int = 10,
        threshold: float | None = None,
    ) -> dict[str, Any]:
        """Semantic search with Ebbinghaus retention reranking & async reinforcement."""
        if not query.strip() or limit <= 0:
            return {"results": []}

        q_vec = await self._embed_query(query)
        overfetch = min(max(limit * 3, 20), 60)
        candidates = await self._backend.search(user_id, q_vec, overfetch)
        if not candidates:
            return {"results": []}

        now = datetime.now(UTC)
        scored: list[tuple[float, StoredMemory]] = []
        for item in candidates:
            if not item.memory:
                continue
            if item.metadata.get("should_forget"):
                continue
            blended = self.ebbinghaus.blend_score(
                item.score, item.metadata, item.created_at, now=now
            )
            if threshold is not None and blended < threshold:
                continue
            scored.append((blended, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:limit]

        # Batch-reinforce retrieved memories off the critical path (0ms search overhead).
        if self.ebbinghaus.cfg.enabled and top:
            updates: list[tuple[int, dict[str, Any]]] = []
            for _, item in top:
                new_meta = self.ebbinghaus.reinforce_metadata(
                    item.metadata, item.created_at, now=now
                )
                new_payload = dict(item.payload)
                new_payload.pop("embedding", None)
                new_payload["metadata"] = new_meta
                new_payload["updated_at"] = now.isoformat()
                updates.append((item.id, new_payload))
            common.spawn(
                self._persist_reinforcements(updates),
                name=f"group-memory-reinforce-{user_id}",
            )

        return {
            "results": [
                {
                    "id": item.id,
                    "memory": item.memory,
                    "score": score,
                    "metadata": item.metadata,
                    "created_at": item.created_at,
                }
                for score, item in top
            ]
        }

    async def _persist_reinforcements(
        self, updates: list[tuple[int, dict[str, Any]]]
    ) -> None:
        try:
            await self._backend.update_payloads_batch(updates)
        except Exception as e:
            logger.debug(
                f"group_memory: background reinforcement failed: {e.__class__.__name__}: {e}"
            )

    def _build_payload(
        self,
        *,
        user_id: str,
        text: str,
        metadata: dict[str, Any],
        created_at: str | None = None,
        now_iso: str,
    ) -> dict[str, Any]:
        return {
            "data": text,
            "hash": hashlib.md5(text.encode("utf-8")).hexdigest(),
            "user_id": user_id,
            "agent_id": None,
            "run_id": None,
            "actor_id": None,
            "category": "",
            "metadata": metadata,
            "created_at": created_at or now_iso,
            "updated_at": now_iso,
            "fulltext_content": text,
        }

    async def add(
        self,
        content: str,
        *,
        user_id: str,
        infer: bool = True,
        prompt: str | None = None,
    ) -> GroupMemoryAddResult:
        """Extract facts (when ``infer=True``), consolidate with existing memories, and persist."""
        text = content.strip()
        if not text:
            return GroupMemoryAddResult(results=[], usage=None)

        now = datetime.now(UTC)
        now_iso = now.isoformat()
        total_usage = RunUsage()

        if not infer:
            vec = (await self._embed_texts([text]))[0]
            mid = _generate_id()
            meta = self.ebbinghaus.build_initial_metadata(0.6, now=now)
            payload = self._build_payload(
                user_id=user_id, text=text, metadata=meta, now_iso=now_iso
            )
            await self._backend.insert_many([(mid, vec, payload)])
            return GroupMemoryAddResult(
                results=[{"id": mid, "memory": text, "event": "ADD"}],
                usage=None,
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

        # Step 2: Embed all extracted facts in one batch and search related existing memories.
        fact_texts = [f[0] for f in facts]
        fact_vectors = await self._embed_texts(fact_texts)

        existing_by_id: dict[int, StoredMemory] = {}
        search_results = await asyncio.gather(
            *(self._backend.search(user_id, vec, 5) for vec in fact_vectors)
        )
        for hits in search_results:
            for item in hits:
                if item.memory and not item.metadata.get("should_forget"):
                    existing_by_id[item.id] = item

        # Fast path: no existing related memories -> insert all directly (saves 1 LLM call!).
        if not existing_by_id:
            to_insert: list[tuple[int, list[float], dict[str, Any]]] = []
            out_results: list[dict[str, Any]] = []
            for (ftext, imp), vec in zip(facts, fact_vectors):
                mid = _generate_id()
                meta = self.ebbinghaus.build_initial_metadata(imp, now=now)
                payload = self._build_payload(
                    user_id=user_id, text=ftext, metadata=meta, now_iso=now_iso
                )
                to_insert.append((mid, vec, payload))
                out_results.append({"id": mid, "memory": ftext, "event": "ADD"})
            await self._backend.insert_many(to_insert)
            return GroupMemoryAddResult(
                results=out_results,
                usage=total_usage if total_usage.requests > 0 else None,
            )

        # Step 3: Consolidate facts against related memories using small local index IDs.
        idx_to_mem: dict[str, StoredMemory] = {}
        existing_lines: list[str] = []
        for idx, item in enumerate(existing_by_id.values()):
            idx_key = str(idx)
            idx_to_mem[idx_key] = item
            existing_lines.append(f"[{idx_key}] {item.memory}")

        fact_lines = [
            f"- {ftext} (importance={imp:.2f})" for ftext, imp in facts
        ]
        consolidation_prompt = (
            "Existing memories:\n"
            + "\n".join(existing_lines)
            + "\n\nNewly extracted facts:\n"
            + "\n".join(fact_lines)
        )
        cons_res = await self._consolidator.run(consolidation_prompt)
        if cons_res.usage is not None:
            total_usage.incr(cons_res.usage)

        # Re-use already computed vectors when text matches an extracted fact;
        # embed any newly rewritten UPDATE/ADD texts in one single batch.
        vec_by_text = dict(zip(fact_texts, fact_vectors))
        need_embed: list[str] = []
        for act in cons_res.output.actions:
            act_text = act.text.strip()
            if act.event in ("ADD", "UPDATE") and act_text and act_text not in vec_by_text:
                need_embed.append(act_text)
        if need_embed:
            new_vecs = await self._embed_texts(need_embed)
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
                mid = _generate_id()
                meta = self.ebbinghaus.build_initial_metadata(act.importance, now=now)
                payload = self._build_payload(
                    user_id=user_id, text=act_text, metadata=meta, now_iso=now_iso
                )
                to_insert.append((mid, vec, payload))
                out_results.append({"id": mid, "memory": act_text, "event": "ADD"})
            elif act.event == "UPDATE" and act_text and act.id in idx_to_mem:
                target = idx_to_mem[act.id]
                vec = vec_by_text.get(act_text)
                meta = self.ebbinghaus.reinforce_metadata(
                    target.metadata, target.created_at, now=now
                )
                meta["importance_score"] = round(
                    max(float(meta.get("importance_score", 0.5)), float(act.importance)),
                    3,
                )
                payload = self._build_payload(
                    user_id=user_id,
                    text=act_text,
                    metadata=meta,
                    created_at=str(target.created_at or now_iso),
                    now_iso=now_iso,
                )
                await self._backend.update_one(target.id, vec, payload)
                out_results.append(
                    {"id": target.id, "memory": act_text, "event": "UPDATE"}
                )
            elif act.event == "DELETE" and act.id in idx_to_mem:
                target = idx_to_mem[act.id]
                to_delete.append(target.id)
                out_results.append(
                    {"id": target.id, "memory": target.memory, "event": "DELETE"}
                )

        if to_insert:
            await self._backend.insert_many(to_insert)
        if to_delete:
            await self._backend.delete_many(to_delete)

        return GroupMemoryAddResult(
            results=out_results,
            usage=total_usage if total_usage.requests > 0 else None,
        )


__all__ = [
    "EbbinghausConfig",
    "EbbinghausEngine",
    "GroupMemoryAddResult",
    "GroupMemoryConfig",
    "GroupMemoryService",
]
