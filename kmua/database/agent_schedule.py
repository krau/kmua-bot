"""Persistent storage and schedule-time math for Agent scheduled tasks.

Tasks are stored in the main database (`agent_scheduled_tasks`) rather than in
APScheduler's pickled jobstore so they stay queryable by user/chat, survive
refactors cleanly, and integrate directly with quota/billing and Telegram UI.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sqlalchemy as sa
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from kmua.database.db import with_session, with_tx
from kmua.database.models import Base


class AgentScheduledTask(Base):
    """One user-owned scheduled AI prompt (one-shot or recurring cron)."""

    __tablename__ = "agent_scheduled_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_group: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="agent",
        server_default=sa.text("'agent'"),
    )
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    schedule_type: Mapped[str] = mapped_column(String(16), nullable=False)
    cron_expr: Mapped[str | None] = mapped_column(String(128), nullable=True)
    timezone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="Asia/Shanghai",
        server_default=sa.text("'Asia/Shanghai'"),
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="active",
        server_default=sa.text("'active'"),
    )
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    run_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    max_runs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fail_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_output_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        sa.Index("ix_agent_scheduled_tasks_user_chat", "user_id", "chat_id"),
        sa.Index(
            "ix_agent_scheduled_tasks_due_active",
            "next_run_at",
            postgresql_where=sa.text("status = 'active'"),
            sqlite_where=sa.text("status = 'active'"),
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentScheduledTask(id={self.id}, user_id={self.user_id}, "
            f"status={self.status!r}, title={self.title!r})>"
        )

MODE_AGENT = "agent"
MODE_MESSAGE = "message"
VALID_MODES = frozenset((MODE_AGENT, MODE_MESSAGE))

MAX_PROMPT_LEN_MESSAGE = 1000
MAX_PROMPT_LEN_AGENT = 2000
MAX_LAST_OUTPUT_CHARS = 3000
_LAST_OUTPUT_HEAD_CHARS = 2000
_LAST_OUTPUT_TAIL_CHARS = 900

SCHEDULE_TYPE_ONCE = "once"
SCHEDULE_TYPE_CRON = "cron"
VALID_SCHEDULE_TYPES = frozenset((SCHEDULE_TYPE_ONCE, SCHEDULE_TYPE_CRON))

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
VALID_STATUSES = frozenset(
    (STATUS_ACTIVE, STATUS_PAUSED, STATUS_COMPLETED, STATUS_FAILED)
)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def validate_prompt_length(prompt: str, mode: str) -> str:
    """Validate that `prompt` is non-empty and within the per-mode length cap."""
    cleaned = (prompt or "").strip()
    if not cleaned:
        raise ValueError("Prompt must not be empty.")
    limit = (
        MAX_PROMPT_LEN_MESSAGE if mode == MODE_MESSAGE else MAX_PROMPT_LEN_AGENT
    )
    if len(cleaned) > limit:
        raise ValueError(
            f"Prompt length ({len(cleaned)}) exceeds the maximum allowed "
            f"({limit} chars) for mode='{mode}'."
        )
    return cleaned


def validate_timezone(tz_name: str) -> ZoneInfo:
    """Validate and return an IANA ZoneInfo instance."""
    cleaned = (tz_name or "").strip()
    if not cleaned:
        raise ValueError("Timezone must not be empty.")
    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"Unknown IANA timezone {cleaned!r} (example: 'Asia/Shanghai', 'UTC')."
        ) from exc


def validate_cron_expression(
    cron_expr: str,
    tz_name: str,
    *,
    min_interval_minutes: int = 30,
    now: datetime | None = None,
) -> CronTrigger:
    """Parse a 5-field crontab expression and enforce minimum trigger spacing."""
    expr = (cron_expr or "").strip()
    if not expr:
        raise ValueError("Cron expression must not be empty.")
    tz = validate_timezone(tz_name)
    try:
        trigger = CronTrigger.from_crontab(expr, timezone=tz)
    except ValueError as exc:
        raise ValueError(
            f"Invalid 5-field cron expression {expr!r}: {exc}"
        ) from exc

    ref = ensure_utc(now or datetime.now(UTC)).astimezone(tz)
    first = trigger.get_next_fire_time(None, ref)
    if first is None:
        raise ValueError(f"Cron expression {expr!r} has no upcoming fire time.")
    if min_interval_minutes > 0:
        prev = first
        for _ in range(12):
            nxt = trigger.get_next_fire_time(prev, prev + timedelta(seconds=1))
            if nxt is None:
                break
            gap_minutes = (nxt - prev).total_seconds() / 60.0
            if gap_minutes < min_interval_minutes:
                raise ValueError(
                    f"Cron interval ({gap_minutes:.1f} min) is shorter than the "
                    f"minimum allowed interval ({min_interval_minutes} min)."
                )
            prev = nxt
    return trigger


def compute_next_cron_run(
    cron_expr: str,
    tz_name: str,
    *,
    after: datetime | None = None,
) -> datetime:
    """Compute the next UTC fire time strictly after `after` (default: now)."""
    tz = validate_timezone(tz_name)
    trigger = CronTrigger.from_crontab(cron_expr.strip(), timezone=tz)
    base_utc = ensure_utc(after or datetime.now(UTC))
    base_local = (base_utc + timedelta(seconds=1)).astimezone(tz)
    nxt = trigger.get_next_fire_time(None, base_local)
    if nxt is None:
        raise ValueError(f"Cron expression {cron_expr!r} has no future fire time.")
    return ensure_utc(nxt)


def parse_run_at(run_at: str, tz_name: str) -> datetime:
    """Parse an ISO-8601 timestamp string into timezone-aware UTC.

    Naive timestamps are interpreted in `tz_name`.
    """
    raw = (run_at or "").strip()
    if not raw:
        raise ValueError("run_at must not be empty.")
    tz = validate_timezone(tz_name)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO-8601 datetime {raw!r} "
            "(example: '2026-12-20T09:00:00+08:00')."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


@with_tx
async def create_scheduled_task(
    *,
    user_id: int,
    chat_id: int,
    title: str,
    prompt: str,
    schedule_type: str,
    next_run_at: datetime,
    mode: str = MODE_AGENT,
    cron_expr: str | None = None,
    timezone: str = "Asia/Shanghai",
    thread_id: int | None = None,
    is_group: bool = False,
    max_runs: int | None = None,
    session: AsyncSession | None = None,
) -> AgentScheduledTask:
    """Insert and return a new active scheduled task."""
    assert session is not None
    task = AgentScheduledTask(
        user_id=user_id,
        chat_id=chat_id,
        thread_id=thread_id,
        is_group=is_group,
        mode=mode,
        title=title.strip()[:128],
        prompt=prompt.strip(),
        schedule_type=schedule_type,
        cron_expr=cron_expr.strip() if cron_expr else None,
        timezone=timezone,
        status=STATUS_ACTIVE,
        next_run_at=ensure_utc(next_run_at),
        max_runs=max_runs,
    )
    session.add(task)
    await session.flush()
    return task


@with_session
async def get_scheduled_task(
    task_id: int, session: AsyncSession | None = None
) -> AgentScheduledTask | None:
    """Fetch one scheduled task by primary key."""
    assert session is not None
    return await session.get(AgentScheduledTask, task_id)


@with_session
async def list_scheduled_tasks(
    user_id: int,
    *,
    chat_id: int | None = None,
    include_inactive: bool = True,
    session: AsyncSession | None = None,
) -> list[AgentScheduledTask]:
    """List scheduled tasks owned by `user_id`, optionally scoped to `chat_id`."""
    assert session is not None
    stmt = sa.select(AgentScheduledTask).where(
        AgentScheduledTask.user_id == user_id
    )
    if chat_id is not None:
        stmt = stmt.where(AgentScheduledTask.chat_id == chat_id)
    if not include_inactive:
        stmt = stmt.where(AgentScheduledTask.status == STATUS_ACTIVE)
    stmt = stmt.order_by(AgentScheduledTask.id.asc())
    return list((await session.execute(stmt)).scalars().all())


@with_session
async def list_chat_scheduled_tasks(
    chat_id: int,
    *,
    include_inactive: bool = True,
    session: AsyncSession | None = None,
) -> list[AgentScheduledTask]:
    """List all scheduled tasks in `chat_id` across all users (for group admins)."""
    assert session is not None
    stmt = sa.select(AgentScheduledTask).where(
        AgentScheduledTask.chat_id == chat_id
    )
    if not include_inactive:
        stmt = stmt.where(AgentScheduledTask.status == STATUS_ACTIVE)
    stmt = stmt.order_by(AgentScheduledTask.id.asc())
    return list((await session.execute(stmt)).scalars().all())


@with_session
async def count_active_scheduled_tasks(
    user_id: int, session: AsyncSession | None = None
) -> int:
    """Count active + paused (non-terminal) tasks owned by `user_id`."""
    assert session is not None
    stmt = (
        sa.select(sa.func.count())
        .select_from(AgentScheduledTask)
        .where(
            AgentScheduledTask.user_id == user_id,
            AgentScheduledTask.status.in_((STATUS_ACTIVE, STATUS_PAUSED)),
        )
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


@with_session
async def count_active_scheduled_tasks_in_chat(
    chat_id: int, session: AsyncSession | None = None
) -> int:
    """Count active + paused (non-terminal) tasks in `chat_id` across all users."""
    assert session is not None
    stmt = (
        sa.select(sa.func.count())
        .select_from(AgentScheduledTask)
        .where(
            AgentScheduledTask.chat_id == chat_id,
            AgentScheduledTask.status.in_((STATUS_ACTIVE, STATUS_PAUSED)),
        )
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


@with_tx
async def update_scheduled_task(
    task_id: int,
    user_id: int,
    *,
    mode: str | None = None,
    title: str | None = None,
    prompt: str | None = None,
    schedule_type: str | None = None,
    cron_expr: str | None = None,
    timezone: str | None = None,
    next_run_at: datetime | None = None,
    max_runs: int | None = None,
    clear_max_runs: bool = False,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Update mutable fields of a task owned by `user_id`."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None or task.user_id != user_id:
        return None
    if mode is not None:
        task.mode = mode
    if title is not None:
        task.title = title.strip()[:128]
    if prompt is not None:
        task.prompt = prompt.strip()
    if schedule_type is not None:
        task.schedule_type = schedule_type
    if cron_expr is not None:
        task.cron_expr = cron_expr.strip() or None
    elif schedule_type == SCHEDULE_TYPE_ONCE:
        task.cron_expr = None
    if timezone is not None:
        task.timezone = timezone
    if next_run_at is not None:
        task.next_run_at = ensure_utc(next_run_at)
        if task.status in (STATUS_COMPLETED, STATUS_FAILED):
            task.status = STATUS_ACTIVE
    if clear_max_runs:
        task.max_runs = None
    elif max_runs is not None:
        task.max_runs = max_runs
    task.fail_count = 0
    task.last_error = None
    await session.flush()
    return task


@with_tx
async def set_scheduled_task_status(
    task_id: int,
    user_id: int,
    status: str,
    *,
    next_run_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Transition status for a task owned by `user_id`."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None or task.user_id != user_id:
        return None
    task.status = status
    if next_run_at is not None:
        task.next_run_at = ensure_utc(next_run_at)
        if task.status in (STATUS_COMPLETED, STATUS_FAILED):
            task.status = STATUS_ACTIVE
    if status == STATUS_ACTIVE:
        task.fail_count = 0
        task.last_error = None
    await session.flush()
    return task


@with_tx
async def delete_scheduled_task(
    task_id: int, user_id: int, session: AsyncSession | None = None
) -> bool:
    """Delete a scheduled task owned by `user_id`. Returns True if deleted."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None or task.user_id != user_id:
        return False
    await session.delete(task)
    await session.flush()
    return True


@with_session
async def get_due_scheduled_tasks(
    now: datetime, *, limit: int = 20, session: AsyncSession | None = None
) -> list[AgentScheduledTask]:
    """Return active tasks whose `next_run_at` is at or before `now`."""
    assert session is not None
    cutoff = ensure_utc(now)
    stmt = (
        sa.select(AgentScheduledTask)
        .where(
            AgentScheduledTask.status == STATUS_ACTIVE,
            AgentScheduledTask.next_run_at.is_not(None),
            AgentScheduledTask.next_run_at <= cutoff,
        )
        .order_by(AgentScheduledTask.next_run_at.asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


@with_tx
async def claim_scheduled_task(
    task_id: int,
    *,
    expected_next_run_at: datetime,
    ran_at: datetime,
    next_run_at: datetime | None,
    completed: bool,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Atomically claim a due task and advance `next_run_at` before execution.

    Uses a single conditional UPDATE keyed on `(id, status='active',
    next_run_at=expected_next_run_at)` so PostgreSQL and SQLite share the same
    at-most-once semantics: if the process crashes mid-run or right after
    sending Telegram output, `next_run_at` has already moved forward (or a
    one-shot task has already transitioned to `completed`) and `run_count` is
    already incremented. Returns None if another worker claimed, paused,
    edited, or deleted the task first.
    """
    assert session is not None
    advance_to: datetime | None = None
    if not completed and next_run_at is not None:
        advance_to = ensure_utc(next_run_at)
    new_status = (
        STATUS_COMPLETED if (completed or advance_to is None) else STATUS_ACTIVE
    )
    stmt = (
        sa.update(AgentScheduledTask)
        .where(
            AgentScheduledTask.id == task_id,
            AgentScheduledTask.status == STATUS_ACTIVE,
            AgentScheduledTask.next_run_at == ensure_utc(expected_next_run_at),
        )
        .values(
            status=new_status,
            next_run_at=advance_to,
            last_run_at=ensure_utc(ran_at),
            run_count=AgentScheduledTask.run_count + 1,
        )
    )
    result = await session.execute(stmt)
    if result.rowcount != 1:
        return None
    return await session.get(AgentScheduledTask, task_id, populate_existing=True)


def _truncate_last_output(text: str) -> str:
    """Bound persisted task output while keeping both head and tail context."""
    cleaned = (text or "").strip()
    if len(cleaned) <= MAX_LAST_OUTPUT_CHARS:
        return cleaned
    return (
        f"{cleaned[:_LAST_OUTPUT_HEAD_CHARS].rstrip()}\n"
        f"...(truncated)...\n"
        f"{cleaned[-_LAST_OUTPUT_TAIL_CHARS:].lstrip()}"
    )


@with_tx
async def record_scheduled_task_output(
    task_id: int,
    *,
    output: str,
    output_at: datetime,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Persist the latest non-empty delivered output for cross-run continuity."""
    assert session is not None
    truncated = _truncate_last_output(output)
    if not truncated:
        return None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    task.last_output = truncated
    task.last_output_at = ensure_utc(output_at)
    await session.flush()
    return task


@with_tx
async def clear_scheduled_task_error(
    task_id: int,
    *,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Reset consecutive failure state after a pre-claimed run succeeds."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    if task.fail_count != 0 or task.last_error is not None:
        task.fail_count = 0
        task.last_error = None
        await session.flush()
    return task


@with_tx
async def record_scheduled_task_success(
    task_id: int,
    *,
    ran_at: datetime,
    next_run_at: datetime | None,
    completed: bool,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Record a completed run and advance or finalize the schedule."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    task.last_run_at = ensure_utc(ran_at)
    task.run_count += 1
    task.fail_count = 0
    task.last_error = None
    if completed or next_run_at is None:
        task.status = STATUS_COMPLETED
        task.next_run_at = None
    else:
        task.next_run_at = ensure_utc(next_run_at)
    await session.flush()
    return task


@with_tx
async def record_scheduled_task_failure(
    task_id: int,
    *,
    error: str,
    max_failures: int,
    next_run_at: datetime | None,
    force_status: str | None = None,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Record a failed run; auto-pause once `max_failures` is reached."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    task.fail_count += 1
    task.last_error = error[:500]
    if force_status is not None:
        task.status = force_status
        if force_status in (STATUS_PAUSED, STATUS_FAILED, STATUS_COMPLETED):
            task.next_run_at = None
    elif (
        task.schedule_type == SCHEDULE_TYPE_ONCE
        or next_run_at is None
        or task.fail_count >= max_failures
    ):
        is_exhausted_cron = (
            task.schedule_type == SCHEDULE_TYPE_CRON
            and next_run_at is None
            and task.max_runs is not None
            and task.run_count >= task.max_runs
        )
        if task.schedule_type == SCHEDULE_TYPE_ONCE or is_exhausted_cron:
            task.status = STATUS_FAILED
        else:
            task.status = STATUS_PAUSED
        task.next_run_at = None
    else:
        task.next_run_at = ensure_utc(next_run_at)
    await session.flush()
    return task


@with_tx
async def advance_misfired_task(
    task_id: int,
    *,
    next_run_at: datetime | None,
    reason: str = "missed_window",
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Skip a stale overdue trigger (advance cron, or fail one-shot)."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    if next_run_at is not None and task.schedule_type == SCHEDULE_TYPE_CRON:
        task.next_run_at = ensure_utc(next_run_at)
        task.last_error = reason
    else:
        task.status = STATUS_FAILED
        task.next_run_at = None
        task.last_error = reason
    await session.flush()
    return task


__all__ = [
    "AgentScheduledTask",
    "MAX_LAST_OUTPUT_CHARS",
    "MAX_PROMPT_LEN_AGENT",
    "MAX_PROMPT_LEN_MESSAGE",
    "MODE_AGENT",
    "MODE_MESSAGE",
    "VALID_MODES",
    "SCHEDULE_TYPE_CRON",
    "SCHEDULE_TYPE_ONCE",
    "STATUS_ACTIVE",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_PAUSED",
    "VALID_SCHEDULE_TYPES",
    "VALID_STATUSES",
    "advance_misfired_task",
    "claim_scheduled_task",
    "clear_scheduled_task_error",
    "compute_next_cron_run",
    "count_active_scheduled_tasks",
    "count_active_scheduled_tasks_in_chat",
    "create_scheduled_task",
    "delete_scheduled_task",
    "ensure_utc",
    "get_due_scheduled_tasks",
    "get_scheduled_task",
    "list_chat_scheduled_tasks",
    "list_scheduled_tasks",
    "parse_run_at",
    "record_scheduled_task_failure",
    "record_scheduled_task_output",
    "record_scheduled_task_success",
    "set_scheduled_task_status",
    "update_scheduled_task",
    "validate_cron_expression",
    "validate_prompt_length",
    "validate_timezone",
]
