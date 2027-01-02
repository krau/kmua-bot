"""Agent run traces: what each run sent, what it got back, and how it went.

One `agent_runs` row per run plus one `agent_run_events` row per step. Both are
append-only and written once, when the run ends: a run that never finished leaves
no row, so a trace can never describe a half-executed turn.

Runs carry the conversation instance they belong to in `session_id` - the id
`kmua.plugins.agent.state` hands out per (chat, user) thread. Nested runs inherit
their parent's, and the bot's own work (RSS, sticker descriptions) has none.

The enumerated string values live here as module constants because the write side
(`kmua.plugins.agent.trace`) and the read side (`kmua.webapp.routers.agent_runs`)
both validate against them; the tables themselves carry no enum constraint, like
every other string column in this schema.

`model_request` payloads are an increment over the previous request of the same
conversation: the messages past their longest common prefix, and the instructions
only when those changed. `messages_total` and `messages_prefix_len` say where the
increment starts, so reading a whole request means replaying the conversation in
order; the panel shows the increment itself.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession

from . import pagination
from .db import with_session, with_tx
from .models import AgentRun, AgentRunEvent

RUN_KINDS: tuple[str, ...] = (
    "chat",
    "ask",
    "followup",
    "followup_relevance",
    "proactive",
    "companion_dm",
    "scheduled_task",
    "channel_comment",
    "rss_digest",
    "rss_broadcast",
    "sticker_description",
    "memory",
    "transcription",
    "compaction",
    "vote",
    "decision_gate",
)

CONVERSATION_RUN_KINDS: tuple[str, ...] = ("chat", "ask", "followup")

RUN_STATUSES: tuple[str, ...] = ("ok", "error", "timeout", "cancelled", "rejected")

REJECT_REASONS: tuple[str, ...] = ("quota", "whitelist")

EVENT_KINDS: tuple[str, ...] = (
    "model_request",
    "model_response",
    "tool_call",
    "tool_result",
    "steering",
    "error",
)

# A payload replaced by one of these markers is gone, so a request whose data was
# dropped this way cannot be replayed. The reasons are the two caps in
# `kmua.plugins.agent.trace`.
PAYLOAD_CAP_REASONS: frozenset[str] = frozenset(
    {"event_payload_cap", "run_payload_cap"}
)


@dataclass(slots=True)
class AgentRunEventDraft:
    """One event, ready to insert. `seq` is 1-based and assigned by the caller."""

    seq: int
    kind: str
    status: str = "ok"
    name: str | None = None
    duration_ms: int | None = None
    payload: dict[str, Any] | None = None
    payload_chars: int | None = None
    truncated: bool = False


@dataclass(slots=True)
class AgentRunDraft:
    """One run, ready to insert.

    `events` holds this run's own steps and `children` the runs nested inside it;
    `event_count` is not carried here because it is exactly `len(events)` and two
    sources for one number is one too many.
    """

    kind: str
    status: str
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    events: tuple[AgentRunEventDraft, ...] = ()
    children: tuple[AgentRunDraft, ...] = ()
    events_dropped: int = 0
    reject_reason: str | None = None
    session_id: str | None = None
    chat_id: int | None = None
    user_id: int | None = None
    message_id: int | None = None
    parent_run_id: int | None = None
    model_name: str | None = None
    model_role: str | None = None
    streaming: bool = False
    requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_kind: str | None = None
    output_text: str | None = None
    output_chars: int | None = None
    error_class: str | None = None
    error_message: str | None = None


def _run_values(draft: AgentRunDraft, parent_run_id: int | None) -> dict[str, Any]:
    return {
        "kind": draft.kind,
        "status": draft.status,
        "reject_reason": draft.reject_reason,
        "session_id": draft.session_id,
        "chat_id": draft.chat_id,
        "user_id": draft.user_id,
        "message_id": draft.message_id,
        "parent_run_id": parent_run_id,
        "model_name": draft.model_name,
        "model_role": draft.model_role,
        "streaming": draft.streaming,
        "started_at": draft.started_at,
        "finished_at": draft.finished_at,
        "duration_ms": draft.duration_ms,
        "requests": draft.requests,
        "tool_calls": draft.tool_calls,
        "input_tokens": draft.input_tokens,
        "output_tokens": draft.output_tokens,
        "cache_read_tokens": draft.cache_read_tokens,
        "cache_write_tokens": draft.cache_write_tokens,
        "output_kind": draft.output_kind,
        "output_text": draft.output_text,
        "output_chars": draft.output_chars,
        "error_class": draft.error_class,
        "error_message": draft.error_message,
        "event_count": len(draft.events),
        "events_dropped": draft.events_dropped,
    }


async def _insert_run(
    session: AsyncSession, draft: AgentRunDraft, parent_run_id: int | None
) -> int:
    """Insert one run and its subtree, parents before children.

    The parent's id only exists after the flush, which is why children are walked
    after it rather than built alongside it.
    """
    run = AgentRun(**_run_values(draft, parent_run_id))
    session.add(run)
    await session.flush()

    if draft.events:
        session.add_all(
            [
                AgentRunEvent(
                    run_id=run.id,
                    seq=event.seq,
                    kind=event.kind,
                    name=event.name,
                    status=event.status,
                    duration_ms=event.duration_ms,
                    payload=event.payload,
                    payload_chars=event.payload_chars,
                    truncated=event.truncated,
                )
                for event in draft.events
            ]
        )

    for child in draft.children:
        await _insert_run(session, child, run.id)

    return run.id


@with_tx
async def record_trace(
    drafts: Sequence[AgentRunDraft], session: AsyncSession | None = None
) -> None:
    """Write runs and their events in one transaction, parents first."""
    assert session is not None
    for draft in drafts:
        await _insert_run(session, draft, draft.parent_run_id)


@with_tx
async def record_rejection(
    draft: AgentRunDraft, session: AsyncSession | None = None
) -> None:
    """Write a single refusal row; refused runs have no events by construction."""
    assert session is not None
    await _insert_run(session, draft, draft.parent_run_id)


@with_session
async def get_runs_page(
    page: int = 1,
    size: int = pagination.DEFAULT_PAGE_SIZE,
    *,
    session_id: str | None = None,
    chat_id: int | None = None,
    user_id: int | None = None,
    kind: str | None = None,
    status: str | None = None,
    query: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
    session: AsyncSession | None = None,
) -> pagination.Page[AgentRun]:
    """List runs, newest first, with the panel's filters applied."""
    assert session is not None

    page, size = pagination.normalize_page(page, size)
    conditions = []
    if session_id:
        # Substring, like the text search: an operator reads the first characters of
        # an id off the list and pastes those back.
        conditions.append(pagination.text_match(AgentRun.session_id, session_id))
    if chat_id is not None:
        conditions.append(AgentRun.chat_id == chat_id)
    if user_id is not None:
        conditions.append(AgentRun.user_id == user_id)
    if kind:
        conditions.append(AgentRun.kind == kind)
    if status:
        conditions.append(AgentRun.status == status)
    if since is not None:
        conditions.append(AgentRun.started_at >= since)
    if until is not None:
        conditions.append(AgentRun.started_at <= until)
    query = query.strip()
    if query:
        conditions.append(
            sqlalchemy.or_(
                pagination.text_match(AgentRun.output_text, query),
                pagination.text_match(AgentRun.error_message, query),
            )
        )

    total_stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(AgentRun)
    if conditions:
        total_stmt = total_stmt.where(*conditions)
    total = (await session.execute(total_stmt)).scalar() or 0

    stmt = sqlalchemy.select(AgentRun)
    if conditions:
        stmt = stmt.where(*conditions)
    stmt = (
        stmt.order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
        .offset(pagination.offset_for(page, size))
        .limit(size)
    )
    items = (await session.execute(stmt)).scalars().all()
    return pagination.Page(items=items, total=total, page=page, size=size)


@with_session
async def get_run(run_id: int, session: AsyncSession | None = None) -> AgentRun | None:
    """One run, or None when the id is unknown."""
    assert session is not None
    return (
        await session.execute(sqlalchemy.select(AgentRun).where(AgentRun.id == run_id))
    ).scalar_one_or_none()


@with_session
async def list_run_events(
    run_id: int, session: AsyncSession | None = None
) -> list[AgentRunEvent]:
    """Every event of one run, in the order the run produced them."""
    assert session is not None
    stmt = (
        sqlalchemy.select(AgentRunEvent)
        .where(AgentRunEvent.run_id == run_id)
        .order_by(AgentRunEvent.seq)
    )
    return list((await session.execute(stmt)).scalars().all())


@with_session
async def get_run_event(
    run_id: int, seq: int, session: AsyncSession | None = None
) -> AgentRunEvent | None:
    """One event by position, or None when the run has no such step."""
    assert session is not None
    stmt = sqlalchemy.select(AgentRunEvent).where(
        AgentRunEvent.run_id == run_id, AgentRunEvent.seq == seq
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def _payload_of(event: AgentRunEvent) -> dict[str, Any] | None:
    payload = event.payload
    return payload if isinstance(payload, dict) else None


@with_tx
async def delete_runs_before(
    cutoff: datetime, session: AsyncSession | None = None
) -> int:
    """Delete runs started before `cutoff` and their events; returns the run count.

    A run that belongs to a conversation is only deleted once the whole conversation
    is older than the cutoff: its records are increments of one another, so the newer
    ones are unreadable without the older ones and there is nothing to rebuild them
    from. A run with no conversation is on its own and goes by age.

    Both deletes happen here rather than through `ON DELETE CASCADE`: SQLite in
    this project never enables `PRAGMA foreign_keys`, and the tables declare no
    foreign keys anyway.
    """
    assert session is not None
    idle_sessions = (
        sqlalchemy.select(AgentRun.session_id)
        .where(AgentRun.session_id.is_not(None))
        .group_by(AgentRun.session_id)
        .having(sqlalchemy.func.max(AgentRun.started_at) < cutoff)
    )
    # One statement picks the runs to drop, then both tables are emptied by id: the
    # selection cannot shift between the two deletes, and the caller's count is what
    # the selection found rather than what each delete happened to touch.
    expired = list(
        (
            await session.execute(
                sqlalchemy.select(AgentRun.id).where(
                    sqlalchemy.or_(
                        sqlalchemy.and_(
                            AgentRun.session_id.is_(None), AgentRun.started_at < cutoff
                        ),
                        AgentRun.session_id.in_(idle_sessions),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    if not expired:
        return 0
    await session.execute(
        sqlalchemy.delete(AgentRunEvent).where(AgentRunEvent.run_id.in_(expired))
    )
    await session.execute(sqlalchemy.delete(AgentRun).where(AgentRun.id.in_(expired)))
    return len(expired)


@with_session
async def session_has_stored_requests(
    session_id: str, session: AsyncSession | None = None
) -> bool:
    """Whether one conversation already has a request on record.

    The capture side asks before it decides what to store: a conversation whose
    records were cleaned up has nothing left to increment, so its next request has
    to be written whole.
    """
    assert session is not None
    stmt = (
        sqlalchemy.select(AgentRunEvent.id)
        .join(AgentRun, AgentRun.id == AgentRunEvent.run_id)
        .where(
            AgentRun.session_id == session_id,
            AgentRunEvent.kind == "model_request",
        )
        .limit(1)
    )
    return (await session.execute(stmt)).first() is not None


@dataclass(slots=True)
class UserSessionSummary:
    """Summary of one past conversation session owned by a single user."""

    session_id: str
    chat_id: int | None
    first_started_at: datetime
    last_started_at: datetime
    turn_count: int
    first_run_id: int
    last_run_id: int


async def _fetch_events_for_runs(
    session: AsyncSession,
    run_ids: Sequence[int],
    *,
    kinds: Sequence[str] = ("model_request", "model_response"),
) -> dict[int, list[AgentRunEvent]]:
    if not run_ids:
        return {}
    stmt = (
        sqlalchemy.select(AgentRunEvent)
        .where(
            AgentRunEvent.run_id.in_(list(run_ids)),
            AgentRunEvent.kind.in_(list(kinds)),
        )
        .order_by(AgentRunEvent.run_id.asc(), AgentRunEvent.seq.asc())
    )
    grouped: dict[int, list[AgentRunEvent]] = {rid: [] for rid in run_ids}
    for ev in (await session.execute(stmt)).scalars().all():
        grouped.setdefault(ev.run_id, []).append(ev)
    return grouped


@with_session
async def list_user_sessions(
    user_id: int,
    *,
    limit: int = 20,
    offset: int = 0,
    session: AsyncSession | None = None,
) -> tuple[list[UserSessionSummary], dict[int, AgentRun], dict[int, list[AgentRunEvent]]]:
    """List conversation sessions belonging strictly to `user_id` across all chats.

    Returns `(summaries, first_runs_by_id, first_run_events_by_id)` so callers can
    render previews without N+1 queries.
    """
    assert session is not None
    limit = max(1, min(50, int(limit)))
    offset = max(0, int(offset))

    stmt = (
        sqlalchemy.select(
            AgentRun.session_id,
            sqlalchemy.func.max(AgentRun.chat_id).label("chat_id"),
            sqlalchemy.func.min(AgentRun.started_at).label("first_started_at"),
            sqlalchemy.func.max(AgentRun.started_at).label("last_started_at"),
            sqlalchemy.func.count(AgentRun.id).label("turn_count"),
            sqlalchemy.func.min(AgentRun.id).label("first_run_id"),
            sqlalchemy.func.max(AgentRun.id).label("last_run_id"),
        )
        .where(
            AgentRun.user_id == user_id,
            AgentRun.parent_run_id.is_(None),
            AgentRun.session_id.is_not(None),
            AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
            AgentRun.status != "rejected",
        )
        .group_by(AgentRun.session_id)
        .order_by(
            sqlalchemy.func.max(AgentRun.started_at).desc(),
            sqlalchemy.func.max(AgentRun.id).desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    rows = list((await session.execute(stmt)).all())
    summaries = [
        UserSessionSummary(
            session_id=str(row.session_id),
            chat_id=int(row.chat_id) if row.chat_id is not None else None,
            first_started_at=row.first_started_at,
            last_started_at=row.last_started_at,
            turn_count=int(row.turn_count or 0),
            first_run_id=int(row.first_run_id),
            last_run_id=int(row.last_run_id),
        )
        for row in rows
    ]
    if not summaries:
        return [], {}, {}

    first_ids = [s.first_run_id for s in summaries]
    first_runs = {
        run.id: run
        for run in (
            await session.execute(
                sqlalchemy.select(AgentRun).where(AgentRun.id.in_(first_ids))
            )
        )
        .scalars()
        .all()
    }
    first_events = await _fetch_events_for_runs(
        session, first_ids, kinds=("model_request",)
    )
    return summaries, first_runs, first_events


@with_session
async def get_latest_user_session_id(
    user_id: int,
    *,
    exclude_session_id: str | None = None,
    session: AsyncSession | None = None,
) -> str | None:
    """Return the most recent conversation `session_id` owned by `user_id`."""
    assert session is not None
    conds = [
        AgentRun.user_id == user_id,
        AgentRun.parent_run_id.is_(None),
        AgentRun.session_id.is_not(None),
        AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
        AgentRun.status != "rejected",
    ]
    if exclude_session_id:
        conds.append(AgentRun.session_id != exclude_session_id)
    stmt = (
        sqlalchemy.select(AgentRun.session_id)
        .where(*conds)
        .order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
        .limit(1)
    )
    val = (await session.execute(stmt)).scalar_one_or_none()
    return str(val) if val else None


@with_session
async def list_user_session_runs_with_events(
    user_id: int,
    session_id: str,
    session: AsyncSession | None = None,
) -> list[tuple[AgentRun, list[AgentRunEvent]]]:
    """Load all conversation turns and model events for `(user_id, session_id)`."""
    assert session is not None
    stmt = (
        sqlalchemy.select(AgentRun)
        .where(
            AgentRun.user_id == user_id,
            AgentRun.session_id == session_id,
            AgentRun.parent_run_id.is_(None),
            AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
            AgentRun.status != "rejected",
        )
        .order_by(AgentRun.started_at.asc(), AgentRun.id.asc())
    )
    runs = list((await session.execute(stmt)).scalars().all())
    if not runs:
        return []
    events_by_run = await _fetch_events_for_runs(session, [r.id for r in runs])
    return [(r, events_by_run.get(r.id, [])) for r in runs]


@with_session
async def get_user_run_with_events(
    user_id: int,
    run_id: int,
    session: AsyncSession | None = None,
) -> tuple[AgentRun, list[AgentRunEvent]] | None:
    """Load one conversation turn owned by `user_id`, or None if missing/unowned."""
    assert session is not None
    stmt = sqlalchemy.select(AgentRun).where(
        AgentRun.id == run_id,
        AgentRun.user_id == user_id,
        AgentRun.parent_run_id.is_(None),
        AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
        AgentRun.status != "rejected",
    )
    run = (await session.execute(stmt)).scalar_one_or_none()
    if run is None:
        return None
    events_by_run = await _fetch_events_for_runs(session, [run.id])
    return run, events_by_run.get(run.id, [])


@with_session
async def list_recent_user_conversation_runs_with_events(
    user_id: int,
    *,
    limit: int = 300,
    session: AsyncSession | None = None,
) -> list[tuple[AgentRun, list[AgentRunEvent]]]:
    """Load recent conversation turns owned by `user_id` across all chats (newest first)."""
    assert session is not None
    limit = max(1, min(500, int(limit)))
    stmt = (
        sqlalchemy.select(AgentRun)
        .where(
            AgentRun.user_id == user_id,
            AgentRun.parent_run_id.is_(None),
            AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
            AgentRun.status != "rejected",
        )
        .order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
        .limit(limit)
    )
    runs = list((await session.execute(stmt)).scalars().all())
    if not runs:
        return []
    events_by_run = await _fetch_events_for_runs(session, [r.id for r in runs])
    return [(r, events_by_run.get(r.id, [])) for r in runs]


_USER_PROFILE_TAG_RE = re.compile(
    r"<(?:user_profile|gift_context|system_reminder)>.*?</(?:user_profile|gift_context|system_reminder)>\s*",
    re.DOTALL,
)

# Both current portrait labels and legacy 10-field ChatMemoryy labels
# (stored in historical `agent_run_events` before the memory v2 refactor).
_CONTEXT_AND_MEMORY_PREFIXES = (
    "用户信息:",
    "关于用户的画像与记忆:",
    "关于用户的记忆:",
    "最近礼物与效果:",
    "附加提示:",
    # Current portrait labels
    "身份称呼:",
    "性格与风格:",
    "兴趣习惯:",
    "交互规则与偏好:",
    "近期动态:",
    "待跟进事项:",
    "与你的关系:",
    "与kmua的关系:",
    "重要备忘:",
    # Legacy 10-field ChatMemoryy labels (must be stripped from historical runs)
    "性格:",
    "对你的态度:",
    "兴趣爱好:",
    "正在做的事情:",
    "工作/职业:",
    "愿望/目标:",
    "担忧/烦恼:",
    "技能/专长:",
    "与你的经历:",
    "其他补充信息:",
)


def _flatten_prompt_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("kind")
                media_type = item.get("media_type")
                if kind == "binary" or media_type:
                    parts.append(f"[{media_type or '媒体'}]")
                elif isinstance(item.get("url"), str):
                    parts.append(f"[链接: {item['url']}]")
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict) and isinstance(content.get("content"), str):
        return content["content"]
    return ""


def strip_prompt_context_tags(text: str) -> str:
    """Remove injected `<user_profile>`, `<gift_context>`, and `<system_reminder>` blocks."""
    return _USER_PROFILE_TAG_RE.sub("", text)


def _clean_group_prompt(raw: str) -> str:
    """Extract only the current user's message from a formatted group prompt."""
    raw = strip_prompt_context_tags(raw)
    marker = "## 当前消息"
    idx = raw.find(marker)
    if idx == -1:
        return raw.strip()
    section = raw[idx + len(marker) :].strip()
    kept: list[str] = []
    in_reply = False
    in_legacy_memory = False
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if in_legacy_memory:
            if stripped.endswith(")"):
                in_legacy_memory = False
            continue
        if stripped.startswith("关于用户的记忆: ("):
            if not stripped.endswith(")"):
                in_legacy_memory = True
            continue
        if stripped.startswith(
            (
                "当前用户:",
                "消息 ID:",
                "消息媒体编号:",
                "reply_chain_depth=",
                *_CONTEXT_AND_MEMORY_PREFIXES,
            )
        ):
            in_reply = False
            continue
        if stripped == "当前用户所回复的消息:":
            in_reply = True
            kept.append("回复消息:")
            continue
        if in_reply and line.startswith("    "):
            if stripped.startswith(("发送者:", "消息内容:", "消息媒体:")):
                kept.append(f"  {stripped}")
            continue
        in_reply = False
        if stripped.startswith("消息内容:"):
            val = stripped.removeprefix("消息内容:").strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1]
            kept.append(val)
        elif stripped.startswith(("消息媒体:", "消息文件名:", "文件内容:")):
            kept.append(stripped)
    return "\n".join(kept).strip()


def _clean_dm_prompt(raw: str) -> str:
    """Strip injected ContextInfo headers and legacy/new memory blocks from DM prompts."""
    cleaned = strip_prompt_context_tags(raw)
    lines = cleaned.splitlines()
    out: list[str] = []
    in_legacy_memory = False
    for line in lines:
        stripped = line.strip()
        if in_legacy_memory:
            if stripped.endswith(")") and not stripped.startswith("["):
                in_legacy_memory = False
                continue
            if stripped.startswith(_CONTEXT_AND_MEMORY_PREFIXES):
                if stripped.endswith(")"):
                    in_legacy_memory = False
                continue
            # Defensive exit if closing paren was truncated before the actual message.
            in_legacy_memory = False

        if stripped.startswith("[当前消息|"):
            continue
        if stripped.startswith("关于用户的记忆: ("):
            if not stripped.endswith(")"):
                in_legacy_memory = True
            continue
        if stripped.startswith(_CONTEXT_AND_MEMORY_PREFIXES):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _clean_user_prompt(raw: str, *, is_group: bool) -> str:
    text = raw.strip()
    if not text:
        return ""
    if "## 当前消息" in text:
        return _clean_group_prompt(text)
    if (
        "[当前消息|" in text
        or "<user_profile>" in text
        or "<gift_context>" in text
        or "<system_reminder>" in text
        or any(
            line.strip().startswith(_CONTEXT_AND_MEMORY_PREFIXES)
            for line in text.splitlines()[:4]
        )
    ):
        return _clean_dm_prompt(text)
    if is_group:
        return _clean_group_prompt(text)
    return text


def extract_user_text_from_events(
    chat_id: int | None, events: Sequence[AgentRunEvent]
) -> str:
    """Extract the user's message text from the run's first `model_request` event."""
    is_group = chat_id is not None and chat_id < 0
    for ev in events:
        if ev.kind != "model_request" or not isinstance(ev.payload, dict):
            continue
        messages = ev.payload.get("messages")
        if not isinstance(messages, list):
            continue
        # The last user-prompt part in the first model_request belongs to this turn.
        user_prompts: list[str] = []
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("kind") != "request":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, dict) and part.get("part_kind") == "user-prompt":
                    flat = _flatten_prompt_content(part.get("content"))
                    if flat.strip():
                        user_prompts.append(flat)
        if user_prompts:
            return _clean_user_prompt(user_prompts[-1], is_group=is_group)
    return ""


__all__ = [
    "CONVERSATION_RUN_KINDS",
    "EVENT_KINDS",
    "PAYLOAD_CAP_REASONS",
    "REJECT_REASONS",
    "RUN_KINDS",
    "RUN_STATUSES",
    "AgentRunDraft",
    "AgentRunEventDraft",
    "UserSessionSummary",
    "delete_runs_before",
    "extract_user_text_from_events",
    "get_latest_user_session_id",
    "get_run",
    "get_run_event",
    "get_runs_page",
    "get_user_run_with_events",
    "list_recent_user_conversation_runs_with_events",
    "list_run_events",
    "list_user_session_runs_with_events",
    "list_user_sessions",
    "record_rejection",
    "record_trace",
    "session_has_stored_requests",
    "strip_prompt_context_tags",
]
