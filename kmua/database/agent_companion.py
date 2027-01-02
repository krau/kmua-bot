"""Database operations for personal companion proactive DM state and telemetry."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from .agent_trace import (
    CONVERSATION_RUN_KINDS,
    _fetch_events_for_runs,
    extract_user_text_from_events,
)
from .db import with_session, with_tx
from .models import AgentCompanionState, AgentRun, UserConfig, UserData

_UNSET: Any = object()
_MAX_RECENT_HOOKS = 5
_REPLY_ATTRIBUTION_WINDOW = timedelta(hours=24)
_DORMANT_IGNORED_THRESHOLD = 3


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(slots=True)
class CompanionStateSnapshot:
    """Detached, immutable-friendly snapshot of a user's companion state."""

    user_id: int
    enabled: bool = True
    group_observe_enabled: bool = True
    muted_until: datetime | None = None
    max_per_day: int | None = None
    min_interval_hours: float | None = None
    style_note: str | None = None
    consecutive_ignored: int = 0
    dormant: bool = False
    unreachable: bool = False
    daily_bucket: str | None = None
    daily_count: int = 0
    last_sent_at: datetime | None = None
    last_sent_track: str | None = None
    last_sent_hook: str | None = None
    pending_reply_since: datetime | None = None
    recent_hooks: list[dict[str, Any]] = field(default_factory=list)
    total_sent: int = 0
    total_replied: int = 0
    exists_in_db: bool = False

    @classmethod
    def from_row(cls, row: AgentCompanionState) -> CompanionStateSnapshot:
        raw_hooks = row.recent_hooks if isinstance(row.recent_hooks, list) else []
        hooks = [dict(h) for h in raw_hooks if isinstance(h, dict)]
        return cls(
            user_id=int(row.user_id),
            enabled=bool(row.enabled),
            group_observe_enabled=bool(row.group_observe_enabled),
            muted_until=_ensure_utc(row.muted_until),
            max_per_day=int(row.max_per_day) if row.max_per_day is not None else None,
            min_interval_hours=(
                float(row.min_interval_hours)
                if row.min_interval_hours is not None
                else None
            ),
            style_note=row.style_note,
            consecutive_ignored=int(row.consecutive_ignored or 0),
            dormant=bool(row.dormant),
            unreachable=bool(row.unreachable),
            daily_bucket=row.daily_bucket,
            daily_count=int(row.daily_count or 0),
            last_sent_at=_ensure_utc(row.last_sent_at),
            last_sent_track=row.last_sent_track,
            last_sent_hook=row.last_sent_hook,
            pending_reply_since=_ensure_utc(row.pending_reply_since),
            recent_hooks=hooks,
            total_sent=int(row.total_sent or 0),
            total_replied=int(row.total_replied or 0),
            exists_in_db=True,
        )

    @property
    def effective_ignored(self) -> int:
        """Unreplied count including an in-flight unanswered companion DM."""
        return self.consecutive_ignored + (
            1 if self.pending_reply_since is not None else 0
        )


@dataclass(slots=True)
class CompanionCandidate:
    """One user who passes eligibility criteria for proactive companion DMs."""

    user_id: int
    full_name: str
    username: str | None
    affection: int
    lang: str
    recent_turns: int
    is_whitelisted: bool
    state: CompanionStateSnapshot


@dataclass(slots=True)
class RecentDialogueSnippet:
    chat_id: int | None
    is_private: bool
    started_at: datetime
    output_text: str
    user_text: str = ""


@dataclass(slots=True)
class CompanionActivitySnapshot:
    """Recent interaction cadence and hourly activity profile for one user."""

    active_hour_counts: dict[int, int] = field(default_factory=dict)
    total_recent_runs: int = 0
    last_private_chat_at: datetime | None = None
    last_any_chat_at: datetime | None = None
    recent_snippets: list[RecentDialogueSnippet] = field(default_factory=list)


@with_session
async def get_companion_state(
    user_id: int,
    *,
    session: AsyncSession | None = None,
) -> CompanionStateSnapshot:
    """Return the user's companion state (or an unsaved default snapshot)."""
    assert session is not None
    row = await session.get(AgentCompanionState, user_id)
    if row is None:
        return CompanionStateSnapshot(user_id=user_id, exists_in_db=False)
    return CompanionStateSnapshot.from_row(row)


async def _get_or_create_row(
    session: AsyncSession, user_id: int
) -> AgentCompanionState | None:
    row = await session.get(AgentCompanionState, user_id)
    if row is not None:
        return row
    user = await session.get(UserData, user_id)
    if user is None:
        return None
    row = AgentCompanionState(user_id=user_id, recent_hooks=[])
    session.add(row)
    await session.flush()
    return row


@with_tx
async def update_companion_preferences(
    user_id: int,
    *,
    enabled: Any = _UNSET,
    group_observe_enabled: Any = _UNSET,
    muted_until: Any = _UNSET,
    max_per_day: Any = _UNSET,
    min_interval_hours: Any = _UNSET,
    style_note: Any = _UNSET,
    reset_backoff: bool = False,
    session: AsyncSession | None = None,
) -> CompanionStateSnapshot | None:
    """Create or update user/agent-controlled companion preferences."""
    assert session is not None
    row = await _get_or_create_row(session, user_id)
    if row is None:
        return None

    if enabled is not _UNSET:
        row.enabled = bool(enabled)
        if row.enabled:
            row.dormant = False
            row.unreachable = False
    if group_observe_enabled is not _UNSET:
        row.group_observe_enabled = bool(group_observe_enabled)
    if muted_until is not _UNSET:
        row.muted_until = _ensure_utc(muted_until)
    if max_per_day is not _UNSET:
        row.max_per_day = int(max_per_day) if max_per_day is not None else None
    if min_interval_hours is not _UNSET:
        row.min_interval_hours = (
            float(min_interval_hours) if min_interval_hours is not None else None
        )
    if style_note is not _UNSET:
        if style_note is None:
            row.style_note = None
        else:
            cleaned = str(style_note).strip()
            row.style_note = cleaned[:500] if cleaned else None
    if reset_backoff:
        row.consecutive_ignored = 0
        row.dormant = False
        row.pending_reply_since = None

    await session.flush()
    return CompanionStateSnapshot.from_row(row)


@with_tx
async def record_companion_sent(
    user_id: int,
    *,
    track: str,
    hook_summary: str,
    day_bucket: str,
    sent_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> CompanionStateSnapshot | None:
    """Record a delivered companion DM and settle any prior unanswered DM."""
    assert session is not None
    row = await _get_or_create_row(session, user_id)
    if row is None:
        return None

    now = _ensure_utc(sent_at) or datetime.now(UTC)
    if row.pending_reply_since is not None:
        row.consecutive_ignored = int(row.consecutive_ignored or 0) + 1
    row.pending_reply_since = now
    row.dormant = False
    row.unreachable = False

    if row.daily_bucket == day_bucket:
        row.daily_count = int(row.daily_count or 0) + 1
    else:
        row.daily_bucket = day_bucket
        row.daily_count = 1

    trimmed_hook = hook_summary.strip()[:300]
    row.last_sent_at = now
    row.last_sent_track = track[:24]
    row.last_sent_hook = trimmed_hook or None
    row.total_sent = int(row.total_sent or 0) + 1

    existing_hooks = list(row.recent_hooks) if isinstance(row.recent_hooks, list) else []
    if trimmed_hook:
        existing_hooks.append(
            {
                "at": now.isoformat(),
                "track": track[:24],
                "summary": trimmed_hook,
            }
        )
        row.recent_hooks = existing_hooks[-_MAX_RECENT_HOOKS:]
        flag_modified(row, "recent_hooks")

    await session.flush()
    return CompanionStateSnapshot.from_row(row)


@with_tx
async def mark_companion_dormant(
    user_id: int,
    *,
    session: AsyncSession | None = None,
) -> None:
    """Place a user into automatic dormancy after repeated unanswered DMs."""
    assert session is not None
    row = await session.get(AgentCompanionState, user_id)
    if row is None:
        return
    if row.pending_reply_since is not None:
        row.consecutive_ignored = max(
            _DORMANT_IGNORED_THRESHOLD,
            int(row.consecutive_ignored or 0) + 1,
        )
        row.pending_reply_since = None
    row.dormant = True


@with_tx
async def mark_companion_unreachable(
    user_id: int,
    *,
    session: AsyncSession | None = None,
) -> None:
    """Mark a user unreachable in Telegram DM (blocked / peer invalid)."""
    assert session is not None
    row = await _get_or_create_row(session, user_id)
    if row is None:
        return
    row.unreachable = True


@with_tx
async def note_companion_user_activity(
    user_id: int,
    *,
    is_private: bool,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Update reply-rate and backoff counters when the user talks to kmua.

    Returns True if a state transition occurred (replied, awakened, or unblocked).
    """
    assert session is not None
    row = await session.get(AgentCompanionState, user_id)
    if row is None:
        return False

    ts = _ensure_utc(now) or datetime.now(UTC)
    changed = False

    if is_private:
        if row.unreachable:
            row.unreachable = False
            changed = True
        if row.pending_reply_since is not None:
            pending_at = _ensure_utc(row.pending_reply_since)
            if pending_at is not None and (ts - pending_at) <= _REPLY_ATTRIBUTION_WINDOW:
                row.total_replied = int(row.total_replied or 0) + 1
            row.pending_reply_since = None
            changed = True
        if int(row.consecutive_ignored or 0) > 0:
            row.consecutive_ignored = 0
            changed = True
        if row.dormant:
            row.dormant = False
            changed = True
    else:
        # User actively talked to kmua in a group: wake up from dormancy gently
        # at tier 1 until they also engage in private chat.
        if row.dormant:
            row.dormant = False
            row.consecutive_ignored = 1
            row.pending_reply_since = None
            changed = True

    return changed


@with_session
async def count_companion_sent_today(
    day_bucket: str,
    *,
    session: AsyncSession | None = None,
) -> int:
    """Return total companion DMs delivered across all users for ``day_bucket``."""
    assert session is not None
    total = (
        await session.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(AgentCompanionState.daily_count), 0)
            ).where(AgentCompanionState.daily_bucket == day_bucket)
        )
    ).scalar_one()
    return int(total or 0)


@with_session
async def list_companion_eligible_users(
    *,
    whitelist: Sequence[int],
    whitelist_bypass_thresholds: bool,
    min_affection: int,
    active_window_days: int,
    min_recent_turns: int,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> list[CompanionCandidate]:
    """Return users eligible for proactive companion DMs (before pacing/timing)."""
    assert session is not None
    ts = _ensure_utc(now) or datetime.now(UTC)
    since = ts - timedelta(days=max(1, int(active_window_days)))
    wl_set = {int(uid) for uid in whitelist if int(uid) > 0}

    recent_stmt = (
        sa.select(AgentRun.user_id, sa.func.count(AgentRun.id))
        .where(
            AgentRun.user_id.is_not(None),
            AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
            AgentRun.status == "ok",
            AgentRun.started_at >= since,
        )
        .group_by(AgentRun.user_id)
    )
    if wl_set:
        recent_stmt = recent_stmt.where(AgentRun.user_id.in_(wl_set))
    recent_rows = (await session.execute(recent_stmt)).all()
    recent_counts: dict[int, int] = {
        int(uid): int(cnt) for uid, cnt in recent_rows if uid is not None
    }

    if wl_set:
        candidate_ids = sorted(wl_set)
    else:
        candidate_ids = sorted(
            uid for uid, cnt in recent_counts.items() if cnt >= max(1, min_recent_turns)
        )

    if not candidate_ids:
        return []

    users = (
        await session.execute(
            sa.select(UserData).where(
                UserData.id.in_(candidate_ids),
                UserData.is_blocked.is_(False),
                UserData.is_bot.is_(False),
                UserData.is_real_user.is_(True),
            )
        )
    ).scalars().all()
    if not users:
        return []

    user_ids = [int(u.id) for u in users]
    dm_rows = (
        await session.execute(
            sa.select(AgentRun.user_id)
            .where(
                AgentRun.user_id.in_(user_ids),
                AgentRun.chat_id == AgentRun.user_id,
                AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
                AgentRun.status == "ok",
            )
            .distinct()
        )
    ).scalars().all()
    dm_reachable_ids = {int(uid) for uid in dm_rows if uid is not None}

    state_rows = (
        await session.execute(
            sa.select(AgentCompanionState).where(
                AgentCompanionState.user_id.in_(user_ids)
            )
        )
    ).scalars().all()
    state_map = {int(row.user_id): CompanionStateSnapshot.from_row(row) for row in state_rows}

    result: list[CompanionCandidate] = []
    for user in users:
        uid = int(user.id)
        cfg = UserConfig.from_dict(user.config)
        is_wl = uid in wl_set
        bypass = is_wl and whitelist_bypass_thresholds
        turns = recent_counts.get(uid, 0)

        if not bypass:
            if cfg.affection < min_affection:
                continue
            if turns < max(1, min_recent_turns):
                continue
            if uid not in dm_reachable_ids:
                continue

        st = state_map.get(uid) or CompanionStateSnapshot(
            user_id=uid, exists_in_db=False
        )
        if not st.enabled or st.unreachable:
            continue
        if st.muted_until is not None and st.muted_until > ts:
            continue

        result.append(
            CompanionCandidate(
                user_id=uid,
                full_name=user.full_name or str(uid),
                username=user.username,
                affection=int(cfg.affection),
                lang=cfg.lang or "zh-CN",
                recent_turns=turns,
                is_whitelisted=is_wl,
                state=st,
            )
        )
    return result


@with_session
async def get_user_companion_activity_snapshot(
    user_id: int,
    *,
    local_tz: tzinfo,
    lookback_days: int = 30,
    snippet_limit: int = 6,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> CompanionActivitySnapshot:
    """Compute hourly activity histogram, last chat times, and recent snippets."""
    assert session is not None
    ts = _ensure_utc(now) or datetime.now(UTC)
    since = ts - timedelta(days=max(1, lookback_days))

    rows = (
        await session.execute(
            sa.select(
                AgentRun.id,
                AgentRun.chat_id,
                AgentRun.started_at,
                AgentRun.output_text,
            )
            .where(
                AgentRun.user_id == user_id,
                AgentRun.kind.in_(CONVERSATION_RUN_KINDS),
                AgentRun.status == "ok",
                AgentRun.started_at >= since,
            )
            .order_by(AgentRun.started_at.desc())
            .limit(300)
        )
    ).all()

    hour_counts: dict[int, int] = {}
    last_private: datetime | None = None
    last_any: datetime | None = None
    raw_snippets: list[tuple[int, int | None, bool, datetime, str]] = []

    for run_id, chat_id, started_at, output_text in rows:
        dt_utc = _ensure_utc(started_at)
        if dt_utc is None:
            continue
        if last_any is None:
            last_any = dt_utc
        is_private = chat_id == user_id
        if is_private and last_private is None:
            last_private = dt_utc
        local_hour = dt_utc.astimezone(local_tz).hour
        hour_counts[local_hour] = hour_counts.get(local_hour, 0) + 1

        if len(raw_snippets) < snippet_limit and output_text:
            cleaned = " ".join(str(output_text).split())
            if cleaned:
                raw_snippets.append(
                    (
                        int(run_id),
                        int(chat_id) if chat_id is not None else None,
                        is_private,
                        dt_utc,
                        cleaned[:180],
                    )
                )

    events_by_run = (
        await _fetch_events_for_runs(
            session,
            [item[0] for item in raw_snippets],
            kinds=("model_request",),
        )
        if raw_snippets
        else {}
    )

    snippets: list[RecentDialogueSnippet] = []
    for run_id, chat_id, is_private, dt_utc, out_cleaned in raw_snippets:
        raw_user = extract_user_text_from_events(chat_id, events_by_run.get(run_id, ()))
        user_cleaned = " ".join(raw_user.split())[:140] if raw_user else ""
        snippets.append(
            RecentDialogueSnippet(
                chat_id=chat_id,
                is_private=is_private,
                started_at=dt_utc,
                output_text=out_cleaned,
                user_text=user_cleaned,
            )
        )

    return CompanionActivitySnapshot(
        active_hour_counts=hour_counts,
        total_recent_runs=len(rows),
        last_private_chat_at=last_private,
        last_any_chat_at=last_any,
        recent_snippets=snippets,
    )


__all__ = [
    "CompanionActivitySnapshot",
    "CompanionCandidate",
    "CompanionStateSnapshot",
    "RecentDialogueSnippet",
    "count_companion_sent_today",
    "get_companion_state",
    "get_user_companion_activity_snapshot",
    "list_companion_eligible_users",
    "mark_companion_dormant",
    "mark_companion_unreachable",
    "note_companion_user_activity",
    "record_companion_sent",
    "update_companion_preferences",
]
