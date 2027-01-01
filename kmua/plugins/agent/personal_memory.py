"""Personal agent long-term episodic & semantic memory vault (`user_memory_items`).

Complements the compact prompt-injected ``UserMemoryProfile`` core card with an
unbounded, vector-searchable personal memory store built on kmua's shared
PostgreSQL (``pgvector``) / SQLite (float16 BLOB + ``numpy``) engine and
``EbbinghausEngine`` forgetting curve:

- Typed memories: ``episode`` (dated events/experiences), ``fact`` (stable
  personal background), ``preference`` (nuanced habits/tastes), and ``project``
  (ongoing goals/work milestones).
- Strict privacy isolation: ``private`` memories (DMs) are never read or
  mutated by group-chat consolidation and never surfaced in group chats;
  ``shared`` memories are safe in both DMs and groups.
- Atomic temporal evolution via ``SUPERSEDE``: outdated facts are linked to
  their replacement via ``superseded_by`` inside one DB transaction.
"""

from __future__ import annotations

import hashlib
import math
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
from kmua.database.models import UserMemoryItem
from kmua.logger import logger

from . import provider as agent_provider
from . import trace
from .group_memory import (
    EbbinghausConfig,
    EbbinghausEngine,
    MemoryState,
    format_pg_vector,
    generate_memory_id,
    pack_sqlite_vector,
)

USER_MEMORY_ITEM_KINDS: tuple[str, ...] = ("episode", "fact", "preference", "project")
USER_MEMORY_VISIBILITIES: tuple[str, ...] = ("private", "shared")
MAX_PERSONAL_MEMORY_CONTENT_CHARS = 500

# Similarity thresholds calibrated for rescaled cosine `(cos + 1) / 2` in [0, 1]
# where orthogonal vectors score 0.50:
# - 0.65 corresponds to cos >= 0.30 (filters unrelated orthogonal items).
# - 0.72 corresponds to cos >= 0.44 (triggers consolidation only for genuinely related candidates).
_DEFAULT_MIN_SEARCH_SCORE = 0.65
_CONSOLIDATION_CANDIDATE_MIN_SIMILARITY = 0.72
_RECENT_CONSOLIDATION_WINDOW = timedelta(hours=24)
_RECENT_CONSOLIDATION_LIMIT = 5

_DEFAULT_EXTRACT_PROMPT = """你是 {bot_name} 的个人长期记忆整理器。
请从下面与对方的对话记录中，提取值得长期记住的**个人情节、背景事实、细粒度偏好或项目进展**。

输出规则：
1. 每条记忆聚焦一个独立原子主题（15~120字，不要把多个无关事实揉成一整段大杂烩），用第一人称备忘口吻省略主语或称「对方」/昵称，严禁出现「用户」「AI」「助手」「机器人」等第三方字眼。
2. 称呼与时区准确性：
   - 若对话未明确提及对方性别，统一使用「对方」或对方昵称，不要猜测或混用「他/她」；
   - 记录对方所在城市或时区时，直接记录地名或对方明确说出的时区/作息，不要自行心算或推测 UTC 偏移量。
3. 为每条记忆选择最贴切的 kind：
   - episode：具体发生过的事件、经历、踩过的坑、共同讨论过的问题或约定（尽量在内容里带上具体背景）；
   - fact：稳定的个人事实（人际关系、宠物、设备环境、常驻城市、长期习惯等）；
   - preference：具体的喜好、雷点、工具/审美/沟通偏好；
   - project：正在推进的长期项目、目标或阶段性里程碑。
4. 为每条记忆选择 visibility：
   - 如果来自私聊，或涉及个人隐私、情绪脆弱、私密关系、具体工作/账号细节，必须填 "private"；
   - 仅当内容来自群聊且明显是公开无害的兴趣、梗或公共互动时才填 "shared"。
5. 为每条记忆评估 importance (0.1~1.0)：一次性小插曲 0.4~0.5，有价值的经历/项目进展 0.6~0.75，重要承诺/核心事实/深刻瞬间 0.8~0.95。
6. 如果对话中出现了明确事件日期，填入 happened_date (YYYY-MM-DD)，否则填 null（系统会使用对话日期）。
7. 纯寒暄、机械问答、无信息量的重复套路或水聊直接返回空列表 []；最多提取 5 条，宁缺毋滥。
"""

_DEFAULT_CONSOLIDATE_PROMPT = """你是个人长期记忆合并器。
给定一批已有记忆（带短序号 idx=1..N 与日期，含相似检索结果与近期写入条目）和一批新提取的记忆，决定每条新记忆的处理动作：
- ADD：全新的记忆，与已有记忆不重复；
- UPDATE：补充或修正某条已有记忆的细节（需提供 target_idx 和合并后的完整 content）；
- SUPERSEDE：新事实明确取代了过时的旧记忆（例如换了工作/模型/方案/状态变化，需提供 target_idx，旧记忆将被归档为已替代，新记忆写入最新状态）；
- DELETE：新对话明确否定了某条错误或被要求忘掉的已有记忆（需提供 target_idx）；
- NONE：已有记忆已经完整覆盖，无需改动。

硬性要求：
- target_idx 只能填写上方列表给出的已有短序号（如 1、2），严禁捏造不存在的序号；
- 隐私不可放宽：若某条已有记忆标记为 private，UPDATE 或 SUPERSEDE 后的 visibility 必须保持为 private，绝不允许改为 shared；
- 严格去重：若某条已有记忆（尤其是近期刚写入的较综合条目）已经涵盖新条目的核心内容，优先选 NONE；若新条目表述更清晰或补充了关键新细节，请用 UPDATE / SUPERSEDE 合并替代，避免同一事件重复并存；
- 保持精炼、自然、代词与事实准确无重复。
"""


def _ensure_utc(dt: datetime | None, fallback: datetime) -> datetime:
    if dt is None:
        return fallback
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


@dataclass(slots=True)
class PersonalMemoryConfig:
    llm_spec: str
    embed_spec: str
    embed_dims: int = 1024
    ebbinghaus: EbbinghausConfig = field(default_factory=EbbinghausConfig)
    default_search_limit: int = 5
    min_search_score: float = _DEFAULT_MIN_SEARCH_SCORE

    @classmethod
    def from_app_config(cls) -> PersonalMemoryConfig | None:
        if not app_config.agent or not app_config.agent_user_long_memory:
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
            llm_spec=llm_spec,
            embed_spec=embed_spec,
            embed_dims=app_config.agent_group_memory_embed_dimensions,
            ebbinghaus=EbbinghausConfig(
                enabled=app_config.agent_group_memory_decay_enabled,
                decay_rate=app_config.agent_group_memory_decay_rate,
                decay_weight=app_config.agent_group_memory_decay_weight,
                reinforcement_factor=app_config.agent_group_memory_reinforcement_factor,
            ),
        )


@dataclass(slots=True)
class StoredUserMemoryItem:
    id: int
    user_id: int
    kind: str
    visibility: str
    content: str
    similarity: float
    state: MemoryState
    happened_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(slots=True)
class PersonalMemorySearchHit:
    id: int
    kind: str
    visibility: str
    content: str
    score: float
    similarity: float
    happened_at: datetime | None = None
    created_at: datetime | None = None

    def format_line(self) -> str:
        ts = self.happened_at or self.created_at
        date_tag = ts.strftime("%Y-%m-%d") if ts is not None else "unknown"
        return f"[#{self.id} {date_tag} {self.kind}] {self.content}"


@dataclass(slots=True)
class PersonalMemoryAddResult:
    added: int = 0
    updated: int = 0
    superseded: int = 0
    deleted: int = 0
    item_ids: list[int] = field(default_factory=list)
    usage: RunUsage | None = None


class _ExtractedPersonalItem(BaseModel):
    content: str = Field(description="精炼自然的一条个人记忆内容（15~120字）")
    kind: Literal["episode", "fact", "preference", "project"] = Field(default="episode")
    visibility: Literal["private", "shared"] = Field(default="private")
    importance: float = Field(default=0.6, ge=0.1, le=1.0)
    happened_date: str | None = Field(
        default=None, description="事件日期 YYYY-MM-DD，无法判断时填 null"
    )


class _ExtractedPersonalBatch(BaseModel):
    items: list[_ExtractedPersonalItem] = Field(default_factory=list)


class _ConsolidationOp(BaseModel):
    action: Literal["ADD", "UPDATE", "SUPERSEDE", "DELETE", "NONE"]
    content: str = Field(default="", description="最终写入或更新后的内容")
    kind: Literal["episode", "fact", "preference", "project"] = Field(default="episode")
    visibility: Literal["private", "shared"] = Field(default="private")
    importance: float = Field(default=0.6, ge=0.1, le=1.0)
    happened_date: str | None = Field(default=None)
    target_idx: int | None = Field(
        default=None,
        description="UPDATE/SUPERSEDE/DELETE 时指向已有列表中的短序号（1..N）",
    )


class _ConsolidationPlan(BaseModel):
    operations: list[_ConsolidationOp] = Field(default_factory=list)


def _content_hash(content: str) -> str:
    return hashlib.md5(content.strip().casefold().encode("utf-8")).hexdigest()


def _parse_happened_date(raw: str | None, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    cleaned = raw.strip()
    if len(cleaned) == 10:
        try:
            return datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            return fallback
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return fallback


def _is_valid_query_vector(vec: list[float]) -> bool:
    if not vec:
        return False
    norm_sq = 0.0
    for v in vec:
        if not math.isfinite(v):
            return False
        norm_sq += v * v
    return norm_sq > 0.0


class _UserMemoryItemRepository:
    """Async SQLAlchemy repository over ``user_memory_items`` (Postgres + SQLite)."""

    def __init__(self, embed_dims: int) -> None:
        self._embed_dims = embed_dims

    @staticmethod
    def _is_postgres() -> bool:
        return bool(runtime_config.db_is_postgres)

    async def _insert_in_session(
        self,
        session: Any,
        *,
        user_id: int,
        kind: str,
        visibility: str,
        content: str,
        vector: list[float],
        state: MemoryState,
        happened_at: datetime,
        source_chat_id: int | None,
        now: datetime,
    ) -> int:
        item_id = generate_memory_id()
        chash = _content_hash(content)
        if self._is_postgres():
            await session.execute(
                sa.text(
                    """
                    INSERT INTO user_memory_items (
                        id, user_id, kind, visibility, content, content_hash,
                        embedding, happened_at, source_chat_id, superseded_by,
                        memory_type, importance_score, decay_rate,
                        access_count, review_count, last_reviewed_at, next_review_at,
                        should_forget, created_at, updated_at
                    ) VALUES (
                        :id, :user_id, :kind, :visibility, :content, :content_hash,
                        CAST(:embedding AS vector), :happened_at, :source_chat_id, NULL,
                        :memory_type, :importance_score, :decay_rate,
                        :access_count, :review_count, :last_reviewed_at, :next_review_at,
                        false, :created_at, :updated_at
                    )
                    """
                ),
                {
                    "id": item_id,
                    "user_id": user_id,
                    "kind": kind,
                    "visibility": visibility,
                    "content": content,
                    "content_hash": chash,
                    "embedding": format_pg_vector(vector),
                    "happened_at": happened_at,
                    "source_chat_id": source_chat_id,
                    "memory_type": state.memory_type,
                    "importance_score": state.importance_score,
                    "decay_rate": state.decay_rate,
                    "access_count": state.access_count,
                    "review_count": state.review_count,
                    "last_reviewed_at": state.last_reviewed_at,
                    "next_review_at": state.next_review_at,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        else:
            session.add(
                UserMemoryItem(
                    id=item_id,
                    user_id=user_id,
                    kind=kind,
                    visibility=visibility,
                    content=content,
                    content_hash=chash,
                    embedding=pack_sqlite_vector(vector),
                    happened_at=happened_at,
                    source_chat_id=source_chat_id,
                    superseded_by=None,
                    memory_type=state.memory_type,
                    importance_score=state.importance_score,
                    decay_rate=state.decay_rate,
                    access_count=state.access_count,
                    review_count=state.review_count,
                    last_reviewed_at=state.last_reviewed_at,
                    next_review_at=state.next_review_at,
                    should_forget=False,
                    created_at=now,
                    updated_at=now,
                )
            )
        return item_id

    async def insert_item(
        self,
        *,
        user_id: int,
        kind: str,
        visibility: str,
        content: str,
        vector: list[float],
        state: MemoryState,
        happened_at: datetime,
        source_chat_id: int | None,
        now: datetime,
    ) -> int:
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                return await self._insert_in_session(
                    session,
                    user_id=user_id,
                    kind=kind,
                    visibility=visibility,
                    content=content,
                    vector=vector,
                    state=state,
                    happened_at=happened_at,
                    source_chat_id=source_chat_id,
                    now=now,
                )

    async def update_item(
        self,
        *,
        user_id: int,
        item_id: int,
        content: str,
        kind: str,
        visibility: str,
        vector: list[float],
        state: MemoryState,
        happened_at: datetime | None,
        now: datetime,
    ) -> bool:
        chash = _content_hash(content)
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                if self._is_postgres():
                    res = await session.execute(
                        sa.text(
                            """
                            UPDATE user_memory_items
                            SET content = :content,
                                content_hash = :content_hash,
                                kind = :kind,
                                visibility = :visibility,
                                embedding = CAST(:embedding AS vector),
                                happened_at = COALESCE(:happened_at, happened_at),
                                memory_type = :memory_type,
                                importance_score = :importance_score,
                                decay_rate = :decay_rate,
                                access_count = :access_count,
                                review_count = :review_count,
                                last_reviewed_at = :last_reviewed_at,
                                next_review_at = :next_review_at,
                                updated_at = :updated_at
                            WHERE id = :id AND user_id = :user_id
                              AND superseded_by IS NULL
                            """
                        ),
                        {
                            "id": item_id,
                            "user_id": user_id,
                            "content": content,
                            "content_hash": chash,
                            "kind": kind,
                            "visibility": visibility,
                            "embedding": format_pg_vector(vector),
                            "happened_at": happened_at,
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
                    return int(getattr(res, "rowcount", 0) or 0) > 0

                values: dict[str, Any] = {
                    "content": content,
                    "content_hash": chash,
                    "kind": kind,
                    "visibility": visibility,
                    "embedding": pack_sqlite_vector(vector),
                    "memory_type": state.memory_type,
                    "importance_score": state.importance_score,
                    "decay_rate": state.decay_rate,
                    "access_count": state.access_count,
                    "review_count": state.review_count,
                    "last_reviewed_at": state.last_reviewed_at,
                    "next_review_at": state.next_review_at,
                    "updated_at": now,
                }
                if happened_at is not None:
                    values["happened_at"] = happened_at
                res = await session.execute(
                    sa.update(UserMemoryItem)
                    .where(
                        UserMemoryItem.id == item_id,
                        UserMemoryItem.user_id == user_id,
                        UserMemoryItem.superseded_by.is_(None),
                    )
                    .values(**values)
                )
                return int(getattr(res, "rowcount", 0) or 0) > 0

    async def supersede_item_atomic(
        self,
        *,
        user_id: int,
        old_item_id: int,
        kind: str,
        visibility: str,
        content: str,
        vector: list[float],
        state: MemoryState,
        happened_at: datetime,
        source_chat_id: int | None,
        now: datetime,
    ) -> tuple[int, bool]:
        """Atomically insert the replacement item and mark ``old_item_id`` superseded."""
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                new_id = await self._insert_in_session(
                    session,
                    user_id=user_id,
                    kind=kind,
                    visibility=visibility,
                    content=content,
                    vector=vector,
                    state=state,
                    happened_at=happened_at,
                    source_chat_id=source_chat_id,
                    now=now,
                )
                res = await session.execute(
                    sa.update(UserMemoryItem)
                    .where(
                        UserMemoryItem.id == old_item_id,
                        UserMemoryItem.user_id == user_id,
                        UserMemoryItem.superseded_by.is_(None),
                    )
                    .values(superseded_by=new_id, updated_at=now)
                )
                marked = int(getattr(res, "rowcount", 0) or 0) > 0
                return new_id, marked

    async def delete_item(self, user_id: int, item_id: int) -> bool:
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                res = await session.execute(
                    sa.delete(UserMemoryItem).where(
                        UserMemoryItem.id == item_id,
                        UserMemoryItem.user_id == user_id,
                    )
                )
                return int(getattr(res, "rowcount", 0) or 0) > 0

    async def delete_matching(self, user_id: int, keyword: str) -> int:
        needle = keyword.strip().casefold()
        if not needle:
            return 0
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                rows = (
                    await session.execute(
                        sa.select(UserMemoryItem.id, UserMemoryItem.content).where(
                            UserMemoryItem.user_id == user_id,
                            UserMemoryItem.should_forget.is_(False),
                            UserMemoryItem.superseded_by.is_(None),
                        )
                    )
                ).all()
                ids = [int(r[0]) for r in rows if needle in str(r[1] or "").casefold()]
                if not ids:
                    return 0
                res = await session.execute(
                    sa.delete(UserMemoryItem).where(
                        UserMemoryItem.user_id == user_id,
                        UserMemoryItem.id.in_(ids),
                    )
                )
                return int(getattr(res, "rowcount", 0) or 0)

    async def delete_all_for_user(self, user_id: int) -> int:
        async with db_mod.AsyncSessionFactory() as session:
            async with session.begin():
                res = await session.execute(
                    sa.delete(UserMemoryItem).where(UserMemoryItem.user_id == user_id)
                )
                return int(getattr(res, "rowcount", 0) or 0)

    async def find_exact_hash_id(self, user_id: int, chash: str) -> int | None:
        async with db_mod.AsyncSessionFactory() as session:
            found = await session.scalar(
                sa.select(UserMemoryItem.id)
                .where(
                    UserMemoryItem.user_id == user_id,
                    UserMemoryItem.content_hash == chash,
                    UserMemoryItem.should_forget.is_(False),
                    UserMemoryItem.superseded_by.is_(None),
                )
                .limit(1)
            )
            return int(found) if found is not None else None

    async def list_recent(
        self,
        *,
        user_id: int,
        include_private: bool,
        since: datetime,
        limit: int = _RECENT_CONSOLIDATION_LIMIT,
    ) -> list[StoredUserMemoryItem]:
        """Return recent active items visible in this context for dedup against tool writes."""
        if limit <= 0:
            return []
        async with db_mod.AsyncSessionFactory() as session:
            stmt = (
                sa.select(
                    UserMemoryItem.id,
                    UserMemoryItem.user_id,
                    UserMemoryItem.kind,
                    UserMemoryItem.visibility,
                    UserMemoryItem.content,
                    UserMemoryItem.memory_type,
                    UserMemoryItem.importance_score,
                    UserMemoryItem.decay_rate,
                    UserMemoryItem.access_count,
                    UserMemoryItem.review_count,
                    UserMemoryItem.last_reviewed_at,
                    UserMemoryItem.next_review_at,
                    UserMemoryItem.happened_at,
                    UserMemoryItem.created_at,
                )
                .where(
                    UserMemoryItem.user_id == user_id,
                    UserMemoryItem.should_forget.is_(False),
                    UserMemoryItem.superseded_by.is_(None),
                )
                .order_by(UserMemoryItem.created_at.desc(), UserMemoryItem.id.desc())
                .limit(limit)
            )
            if not include_private:
                stmt = stmt.where(UserMemoryItem.visibility == "shared")
            rows = (await session.execute(stmt)).all()

        cutoff = _ensure_utc(since, datetime.now(UTC))
        out: list[StoredUserMemoryItem] = []
        for r in rows:
            created = _ensure_utc(r[13], cutoff)
            if created < cutoff:
                continue
            out.append(
                StoredUserMemoryItem(
                    id=int(r[0]),
                    user_id=int(r[1]),
                    kind=str(r[2] or "episode"),
                    visibility=str(r[3] or "private"),
                    content=str(r[4] or ""),
                    similarity=0.0,
                    state=MemoryState(
                        memory_type=str(r[5] or "short_term"),
                        importance_score=float(r[6] if r[6] is not None else 0.5),
                        decay_rate=float(r[7] if r[7] is not None else 10.5),
                        access_count=int(r[8] or 0),
                        review_count=int(r[9] or 0),
                        last_reviewed_at=r[10],
                        next_review_at=r[11],
                    ),
                    happened_at=r[12],
                    created_at=r[13],
                )
            )
        return out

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
                        UPDATE user_memory_items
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

    async def search(
        self,
        *,
        user_id: int,
        query_vector: list[float],
        limit: int,
        include_private: bool,
        kind: str | None = None,
    ) -> list[StoredUserMemoryItem]:
        if limit <= 0 or not _is_valid_query_vector(query_vector):
            return []
        async with db_mod.AsyncSessionFactory() as session:
            if self._is_postgres():
                clauses = [
                    "user_id = :user_id",
                    "should_forget IS FALSE",
                    "superseded_by IS NULL",
                ]
                params: dict[str, Any] = {
                    "user_id": user_id,
                    "qvec": format_pg_vector(query_vector),
                    "limit": limit,
                }
                if not include_private:
                    clauses.append("visibility = 'shared'")
                if kind:
                    clauses.append("kind = :kind")
                    params["kind"] = kind
                where_sql = " AND ".join(clauses)
                rows = (
                    await session.execute(
                        sa.text(
                            f"""
                            SELECT id, user_id, kind, visibility, content,
                                   (1.0 - (embedding <=> CAST(:qvec AS vector)) / 2.0) AS sim,
                                   memory_type, importance_score, decay_rate,
                                   access_count, review_count,
                                   last_reviewed_at, next_review_at,
                                   happened_at, created_at
                            FROM user_memory_items
                            WHERE {where_sql}
                            ORDER BY embedding <=> CAST(:qvec AS vector)
                            LIMIT :limit
                            """
                        ),
                        params,
                    )
                ).all()
                results: list[StoredUserMemoryItem] = []
                for r in rows:
                    raw_sim = float(r[5]) if r[5] is not None else 0.0
                    if not math.isfinite(raw_sim):
                        continue
                    results.append(
                        StoredUserMemoryItem(
                            id=int(r[0]),
                            user_id=int(r[1]),
                            kind=str(r[2] or "episode"),
                            visibility=str(r[3] or "private"),
                            content=str(r[4] or ""),
                            similarity=max(0.0, min(1.0, raw_sim)),
                            state=MemoryState(
                                memory_type=str(r[6] or "short_term"),
                                importance_score=float(r[7] if r[7] is not None else 0.5),
                                decay_rate=float(r[8] if r[8] is not None else 10.5),
                                access_count=int(r[9] or 0),
                                review_count=int(r[10] or 0),
                                last_reviewed_at=r[11],
                                next_review_at=r[12],
                            ),
                            happened_at=r[13],
                            created_at=r[14],
                        )
                    )
                return results

            stmt = sa.select(
                UserMemoryItem.id,
                UserMemoryItem.user_id,
                UserMemoryItem.kind,
                UserMemoryItem.visibility,
                UserMemoryItem.content,
                UserMemoryItem.embedding,
                UserMemoryItem.memory_type,
                UserMemoryItem.importance_score,
                UserMemoryItem.decay_rate,
                UserMemoryItem.access_count,
                UserMemoryItem.review_count,
                UserMemoryItem.last_reviewed_at,
                UserMemoryItem.next_review_at,
                UserMemoryItem.happened_at,
                UserMemoryItem.created_at,
            ).where(
                UserMemoryItem.user_id == user_id,
                UserMemoryItem.should_forget.is_(False),
                UserMemoryItem.superseded_by.is_(None),
            )
            if not include_private:
                stmt = stmt.where(UserMemoryItem.visibility == "shared")
            if kind:
                stmt = stmt.where(UserMemoryItem.kind == kind)
            rows = (await session.execute(stmt)).all()

        if not rows:
            return []

        q = np.asarray(query_vector, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm == 0.0:
            return []
        q_unit = q / q_norm

        parsed: list[tuple[Any, np.ndarray]] = []
        for r in rows:
            blob = r[5]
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

        out: list[StoredUserMemoryItem] = []
        for idx in order.tolist():
            r = parsed[idx][0]
            out.append(
                StoredUserMemoryItem(
                    id=int(r[0]),
                    user_id=int(r[1]),
                    kind=str(r[2] or "episode"),
                    visibility=str(r[3] or "private"),
                    content=str(r[4] or ""),
                    similarity=float(scores[idx]),
                    state=MemoryState(
                        memory_type=str(r[6] or "short_term"),
                        importance_score=float(r[7] if r[7] is not None else 0.5),
                        decay_rate=float(r[8] if r[8] is not None else 10.5),
                        access_count=int(r[9] or 0),
                        review_count=int(r[10] or 0),
                        last_reviewed_at=r[11],
                        next_review_at=r[12],
                    ),
                    happened_at=r[13],
                    created_at=r[14],
                )
            )
        return out


class PersonalMemoryService:
    """Async personal long-term episodic/semantic memory service."""

    def __init__(self, cfg: PersonalMemoryConfig) -> None:
        self.cfg = cfg
        self.ebbinghaus = EbbinghausEngine(cfg.ebbinghaus)
        self._repo = _UserMemoryItemRepository(cfg.embed_dims)
        self._embedder: Embedder | None = None
        self._extract_agent: Agent[None, _ExtractedPersonalBatch] | None = None
        self._consolidate_agent: Agent[None, _ConsolidationPlan] | None = None
        self._ready = False

    def _ensure_clients(self) -> None:
        if self._embedder is None:
            embed_model = agent_provider.make_embed_model(self.cfg.embed_spec)
            embed_settings = (
                EmbeddingSettings(dimensions=self.cfg.embed_dims)
                if getattr(embed_model, "system", None) != "ollama"
                and self.cfg.embed_dims > 0
                else None
            )
            self._embedder = Embedder(embed_model, settings=embed_settings)
        if self._extract_agent is None:
            llm = agent_provider.make_chat_model(self.cfg.llm_spec)
            self._extract_agent = Agent(
                llm,
                output_type=_ExtractedPersonalBatch,
                instructions=_DEFAULT_EXTRACT_PROMPT.format(
                    bot_name=app_config.nickname
                ),
                retries=2,
                capabilities=[trace.AgentTraceCapability()],
            )
        if self._consolidate_agent is None:
            llm = agent_provider.make_chat_model(self.cfg.llm_spec)
            self._consolidate_agent = Agent(
                llm,
                output_type=_ConsolidationPlan,
                instructions=_DEFAULT_CONSOLIDATE_PROMPT,
                retries=2,
                capabilities=[trace.AgentTraceCapability()],
            )

    async def initialize(self) -> bool:
        """Verify table readiness and prepare clients."""
        try:
            async with db_mod.AsyncSessionFactory() as session:
                await session.execute(sa.select(UserMemoryItem.id).limit(1))
            self._ensure_clients()
            self._ready = True
            return True
        except Exception as e:
            self._ready = False
            logger.warning(
                f"personal_memory initialization skipped: {e.__class__.__name__}: {e}"
            )
            return False

    @property
    def is_ready(self) -> bool:
        return self._ready

    async def _embed_texts(
        self, texts: list[str], *, is_query: bool = False
    ) -> tuple[list[list[float]], RunUsage | None]:
        if not texts:
            return [], None
        self._ensure_clients()
        assert self._embedder is not None
        if is_query:
            res = await self._embedder.embed_query(texts[0])
            if not res.embeddings:
                return [], None
            usage = RunUsage(
                requests=1,
                input_tokens=int(getattr(res.usage, "input_tokens", 0) or 0),
            )
            return [list(res.embeddings[0])], usage
        res = await self._embedder.embed_documents(texts)
        usage = RunUsage(
            requests=1,
            input_tokens=int(getattr(res.usage, "input_tokens", 0) or 0),
        )
        return [list(vec) for vec in res.embeddings], usage

    async def add_direct(
        self,
        *,
        user_id: int,
        content: str,
        kind: str = "fact",
        visibility: str = "private",
        importance: float = 0.75,
        happened_at: datetime | None = None,
        source_chat_id: int | None = None,
    ) -> int:
        """Insert a single user memory item directly without running LLM extraction."""
        text = content.strip()
        if not text:
            raise ValueError("Memory content must not be empty.")
        if len(text) > MAX_PERSONAL_MEMORY_CONTENT_CHARS:
            raise ValueError(
                f"Memory content is too long (max {MAX_PERSONAL_MEMORY_CONTENT_CHARS} characters)."
            )
        if kind not in USER_MEMORY_ITEM_KINDS:
            raise ValueError(
                f"Invalid memory kind {kind!r}; expected one of {USER_MEMORY_ITEM_KINDS}"
            )
        vis = visibility if visibility in USER_MEMORY_VISIBILITIES else "private"
        now = datetime.now(UTC)
        event_ts = _ensure_utc(happened_at, now)

        from .user_memory import _get_user_memory_lock

        vectors, _ = await self._embed_texts([text], is_query=False)
        if not vectors:
            raise RuntimeError("Embedding provider returned empty embeddings.")

        lock = await _get_user_memory_lock(user_id)
        async with lock:
            existing_id = await self._repo.find_exact_hash_id(
                user_id, _content_hash(text)
            )
            if existing_id is not None:
                return existing_id
            st = self.ebbinghaus.initial_state(importance, now=now)
            item_id = await self._repo.insert_item(
                user_id=user_id,
                kind=kind,
                visibility=vis,
                content=text,
                vector=vectors[0],
                state=st,
                happened_at=event_ts,
                source_chat_id=source_chat_id,
                now=now,
            )
            return item_id

    async def extract_and_store(
        self,
        *,
        user_id: int,
        dialogue_text: str,
        is_group_chat: bool,
        source_chat_id: int | None = None,
        now: datetime | None = None,
    ) -> PersonalMemoryAddResult:
        """Extract episodic/factual items from a dialogue batch and consolidate into vault."""
        trimmed = dialogue_text.strip()
        if not trimmed:
            return PersonalMemoryAddResult()

        from .user_memory import _get_user_memory_lock, get_user_clear_epoch

        start_epoch = get_user_clear_epoch(user_id)
        self._ensure_clients()
        assert self._extract_agent is not None
        assert self._consolidate_agent is not None

        current_time = _ensure_utc(now, datetime.now(UTC))
        total_usage = RunUsage()
        context_prefix = (
            f"当前日期(UTC): {current_time:%Y-%m-%d}\n"
            f"来源场景: {'群聊' if is_group_chat else '私聊'}\n\n"
            f"{trimmed}"
        )

        async with trace.trace_scope(
            "memory",
            chat_id=source_chat_id,
            user_id=user_id,
            model_role="small",
        ) as trace_session:
            extract_res = await self._extract_agent.run(user_prompt=context_prefix)
            total_usage.incr(extract_res.usage)

            extracted: list[_ExtractedPersonalItem] = []
            seen_hashes: set[str] = set()
            for item in extract_res.output.items[:5]:
                text = item.content.strip()[:MAX_PERSONAL_MEMORY_CONTENT_CHARS]
                if not text or len(text) < 4:
                    continue
                chash = _content_hash(text)
                if chash in seen_hashes:
                    continue
                seen_hashes.add(chash)
                # Strict privacy default: DM-derived items are always private.
                vis: Literal["private", "shared"] = (
                    "private" if not is_group_chat else item.visibility
                )
                extracted.append(
                    item.model_copy(update={"content": text, "visibility": vis})
                )

            if not extracted:
                trace.mark_trace(
                    trace_session,
                    usage=total_usage,
                    output="personal_memory: 0 extracted",
                )
                return PersonalMemoryAddResult(usage=total_usage)

            vectors, emb_usage = await self._embed_texts(
                [it.content for it in extracted], is_query=False
            )
            if emb_usage is not None:
                total_usage.incr(emb_usage)
            if len(vectors) != len(extracted):
                trace.mark_trace(
                    trace_session,
                    usage=total_usage,
                    output="personal_memory: embedding count mismatch",
                )
                return PersonalMemoryAddResult(usage=total_usage)

            # Privacy boundary: group-chat consolidation MUST NEVER read,
            # update, supersede, or delete DM-private memories.
            include_private_for_search = not is_group_chat
            existing_map: dict[int, StoredUserMemoryItem] = {}
            for vec in vectors:
                matches = await self._repo.search(
                    user_id=user_id,
                    query_vector=vec,
                    limit=5,
                    include_private=include_private_for_search,
                )
                for m in matches:
                    if m.similarity >= _CONSOLIDATION_CANDIDATE_MIN_SIMILARITY:
                        existing_map[m.id] = m

            # Also include recently written items (e.g. via agent io.write during
            # the same conversation) so differently-sized summaries still dedup.
            recent_items = await self._repo.list_recent(
                user_id=user_id,
                include_private=include_private_for_search,
                since=current_time - _RECENT_CONSOLIDATION_WINDOW,
                limit=_RECENT_CONSOLIDATION_LIMIT,
            )
            for recent in recent_items:
                existing_map.setdefault(recent.id, recent)

            result = PersonalMemoryAddResult(usage=total_usage)

            if not existing_map:
                # Fast path: no similar existing items -> insert under per-user lock.
                lock = await _get_user_memory_lock(user_id)
                async with lock:
                    if get_user_clear_epoch(user_id) != start_epoch:
                        trace.mark_trace(
                            trace_session,
                            usage=total_usage,
                            output="personal_memory: aborted (user cleared memory)",
                        )
                        return result
                    for it, vec in zip(extracted, vectors, strict=True):
                        if (
                            await self._repo.find_exact_hash_id(
                                user_id, _content_hash(it.content)
                            )
                            is not None
                        ):
                            continue
                        st = self.ebbinghaus.initial_state(
                            it.importance, now=current_time
                        )
                        item_id = await self._repo.insert_item(
                            user_id=user_id,
                            kind=it.kind,
                            visibility=it.visibility,
                            content=it.content,
                            vector=vec,
                            state=st,
                            happened_at=_parse_happened_date(
                                it.happened_date, current_time
                            ),
                            source_chat_id=source_chat_id,
                            now=current_time,
                        )
                        result.added += 1
                        result.item_ids.append(item_id)
                trace.mark_trace(
                    trace_session,
                    usage=total_usage,
                    output=f"personal_memory: +{result.added} (fast path)",
                )
                return result

            # Present compact 1-based indices to the consolidation LLM so large
            # 64-bit Snowflake IDs (> 2^53) are never corrupted by the model.
            idx_to_item: dict[int, StoredUserMemoryItem] = {
                idx: item
                for idx, item in enumerate(existing_map.values(), start=1)
            }
            existing_lines = [
                f"- idx={idx} [{(m.happened_at or m.created_at or current_time):%Y-%m-%d}] "
                f"[{m.kind}/{m.visibility}] {m.content}"
                for idx, m in idx_to_item.items()
            ]
            new_lines = [
                f"- [{it.kind}/{it.visibility}, imp={it.importance:.2f}, "
                f"date={it.happened_date or current_time.strftime('%Y-%m-%d')}] {it.content}"
                for it in extracted
            ]
            consolidate_prompt = (
                "已有相似记忆:\n"
                + "\n".join(existing_lines)
                + "\n\n新提取的候选记忆:\n"
                + "\n".join(new_lines)
            )
            plan_res = await self._consolidate_agent.run(
                user_prompt=consolidate_prompt
            )
            total_usage.incr(plan_res.usage)

            ops = plan_res.output.operations
            texts_to_embed: list[str] = []
            op_embed_idx: dict[int, int] = {}
            for pos, op in enumerate(ops):
                cleaned_text = op.content.strip()[:MAX_PERSONAL_MEMORY_CONTENT_CHARS]
                if op.action in ("ADD", "UPDATE", "SUPERSEDE") and cleaned_text:
                    op_embed_idx[pos] = len(texts_to_embed)
                    texts_to_embed.append(cleaned_text)

            op_vectors: list[list[float]] = []
            if texts_to_embed:
                op_vectors, op_emb_usage = await self._embed_texts(
                    texts_to_embed, is_query=False
                )
                if op_emb_usage is not None:
                    total_usage.incr(op_emb_usage)

            lock = await _get_user_memory_lock(user_id)
            async with lock:
                if get_user_clear_epoch(user_id) != start_epoch:
                    trace.mark_trace(
                        trace_session,
                        usage=total_usage,
                        output="personal_memory: aborted (user cleared memory)",
                    )
                    return result

                for pos, op in enumerate(ops):
                    action = op.action
                    if action == "NONE":
                        continue
                    target = (
                        idx_to_item.get(op.target_idx)
                        if op.target_idx is not None
                        else None
                    )
                    if action == "DELETE":
                        if target is not None and op.target_idx is not None:
                            if await self._repo.delete_item(user_id, target.id):
                                result.deleted += 1
                                idx_to_item.pop(op.target_idx, None)
                        continue

                    text = op.content.strip()[:MAX_PERSONAL_MEMORY_CONTENT_CHARS]
                    if not text or pos not in op_embed_idx:
                        continue
                    embed_pos = op_embed_idx[pos]
                    if embed_pos >= len(op_vectors):
                        continue
                    vec = op_vectors[embed_pos]

                    # Enforce visibility monotonicity: never widen private -> shared.
                    vis: Literal["private", "shared"] = (
                        "private" if not is_group_chat else op.visibility
                    )
                    if target is not None and target.visibility == "private":
                        vis = "private"

                    if action == "ADD":
                        if (
                            await self._repo.find_exact_hash_id(
                                user_id, _content_hash(text)
                            )
                            is not None
                        ):
                            continue
                        st = self.ebbinghaus.initial_state(
                            op.importance, now=current_time
                        )
                        item_id = await self._repo.insert_item(
                            user_id=user_id,
                            kind=op.kind,
                            visibility=vis,
                            content=text,
                            vector=vec,
                            state=st,
                            happened_at=_parse_happened_date(
                                op.happened_date, current_time
                            ),
                            source_chat_id=source_chat_id,
                            now=current_time,
                        )
                        result.added += 1
                        result.item_ids.append(item_id)
                    elif action == "UPDATE":
                        if target is None:
                            continue
                        reinforced = self.ebbinghaus.reinforce(
                            target.state, now=current_time
                        )
                        merged_imp = max(
                            target.state.importance_score, float(op.importance)
                        )
                        new_tier = self.ebbinghaus.classify(merged_imp)
                        tier_rank = {"working": 0, "short_term": 1, "long_term": 2}
                        if tier_rank.get(new_tier, 1) > tier_rank.get(
                            reinforced.memory_type, 1
                        ):
                            reinforced.memory_type = new_tier
                            reinforced.decay_rate = max(
                                reinforced.decay_rate,
                                self.ebbinghaus.base_strength(new_tier),
                            )
                        reinforced.importance_score = merged_imp
                        happened_dt = (
                            _parse_happened_date(op.happened_date, current_time)
                            if op.happened_date
                            else None
                        )
                        ok = await self._repo.update_item(
                            user_id=user_id,
                            item_id=target.id,
                            content=text,
                            kind=op.kind,
                            visibility=vis,
                            vector=vec,
                            state=reinforced,
                            happened_at=happened_dt,
                            now=current_time,
                        )
                        if ok:
                            result.updated += 1
                            result.item_ids.append(target.id)
                    elif action == "SUPERSEDE":
                        if (
                            await self._repo.find_exact_hash_id(
                                user_id, _content_hash(text)
                            )
                            is not None
                        ):
                            continue
                        st = self.ebbinghaus.initial_state(
                            op.importance, now=current_time
                        )
                        happened_dt = _parse_happened_date(
                            op.happened_date, current_time
                        )
                        if target is not None and op.target_idx is not None:
                            new_id, marked = await self._repo.supersede_item_atomic(
                                user_id=user_id,
                                old_item_id=target.id,
                                kind=op.kind,
                                visibility=vis,
                                content=text,
                                vector=vec,
                                state=st,
                                happened_at=happened_dt,
                                source_chat_id=source_chat_id,
                                now=current_time,
                            )
                            idx_to_item.pop(op.target_idx, None)
                            if marked:
                                result.superseded += 1
                            else:
                                result.added += 1
                            result.item_ids.append(new_id)
                        else:
                            new_id = await self._repo.insert_item(
                                user_id=user_id,
                                kind=op.kind,
                                visibility=vis,
                                content=text,
                                vector=vec,
                                state=st,
                                happened_at=happened_dt,
                                source_chat_id=source_chat_id,
                                now=current_time,
                            )
                            result.added += 1
                            result.item_ids.append(new_id)

            trace.mark_trace(
                trace_session,
                usage=total_usage,
                output=(
                    f"personal_memory: +{result.added} ~{result.updated} "
                    f"^{result.superseded} -{result.deleted}"
                ),
            )
            return result

    async def search(
        self,
        *,
        user_id: int,
        query: str,
        is_group_chat: bool,
        limit: int | None = None,
        kind: str | None = None,
        min_score: float | None = None,
    ) -> list[PersonalMemorySearchHit]:
        """Semantic search with privacy isolation and Ebbinghaus retention reranking."""
        clean_query = query.strip()
        if not clean_query:
            return []
        effective_limit = limit or self.cfg.default_search_limit
        threshold = self.cfg.min_search_score if min_score is None else min_score

        vectors, _ = await self._embed_texts([clean_query], is_query=True)
        if not vectors:
            return []
        candidates = await self._repo.search(
            user_id=user_id,
            query_vector=vectors[0],
            limit=max(effective_limit * 3, 15),
            include_private=not is_group_chat,
            kind=kind,
        )
        if not candidates:
            return []

        now = datetime.now(UTC)
        scored: list[tuple[float, StoredUserMemoryItem]] = []
        for item in candidates:
            combined = self.ebbinghaus.blend_score(
                item.similarity, item.state, item.created_at, now=now
            )
            if combined >= threshold:
                scored.append((combined, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:effective_limit]
        if not top:
            return []

        if self.ebbinghaus.cfg.enabled:
            updates: list[tuple[int, MemoryState, datetime]] = [
                (item.id, self.ebbinghaus.reinforce(item.state, now=now), now)
                for _, item in top
            ]
            common.spawn(
                self._safe_reinforce(updates),
                name=f"personal-memory-reinforce-{user_id}",
            )

        return [
            PersonalMemorySearchHit(
                id=item.id,
                kind=item.kind,
                visibility=item.visibility,
                content=item.content,
                score=score,
                similarity=item.similarity,
                happened_at=item.happened_at,
                created_at=item.created_at,
            )
            for score, item in top
        ]

    async def _safe_reinforce(
        self, updates: list[tuple[int, MemoryState, datetime]]
    ) -> None:
        try:
            await self._repo.reinforce_batch(updates)
        except Exception as e:
            logger.debug(
                f"personal_memory: background reinforcement skipped: "
                f"{e.__class__.__name__}: {e}"
            )

    async def delete_item(self, user_id: int, item_id: int) -> bool:
        return await self._repo.delete_item(user_id, item_id)

    async def delete_matching(self, user_id: int, keyword: str) -> int:
        return await self._repo.delete_matching(user_id, keyword)

    async def clear_user(self, user_id: int) -> int:
        return await self._repo.delete_all_for_user(user_id)


async def delete_all_user_memory_items(user_id: int) -> int:
    """Delete all long-term vault rows for ``user_id`` when vault is available."""
    if not app_config.agent_user_long_memory:
        return 0
    repo = _UserMemoryItemRepository(app_config.agent_group_memory_embed_dimensions)
    return await repo.delete_all_for_user(user_id)


__all__ = [
    "MAX_PERSONAL_MEMORY_CONTENT_CHARS",
    "USER_MEMORY_ITEM_KINDS",
    "USER_MEMORY_VISIBILITIES",
    "PersonalMemoryAddResult",
    "PersonalMemoryConfig",
    "PersonalMemorySearchHit",
    "PersonalMemoryService",
    "StoredUserMemoryItem",
    "delete_all_user_memory_items",
]
