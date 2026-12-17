"""Storage for agent scheduled tasks.

The rows live in `agent_scheduled_tasks`; the tick job that fires them is in
`kmua.plugins.agent.scheduled_task`. Datetimes written here are UTC; SQLite
drops the offset and reads back naive, so naive values are treated as UTC.
"""

from __future__ import annotations

import datetime

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession

from kmua.database.db import with_session, with_tx
from kmua.database.models import AgentScheduledTask

MAX_TASKS_PER_CHAT = 20
"""Per-chat cap on enabled tasks, so a chat cannot queue unbounded agent runs."""


def _as_utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)


@with_session
async def count_scheduled_tasks(
    chat_id: int,
    *,
    enabled_only: bool = False,
    session: AsyncSession | None = None,
) -> int:
    assert session is not None
    stmt = (
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(AgentScheduledTask)
        .where(AgentScheduledTask.chat_id == chat_id)
    )
    if enabled_only:
        stmt = stmt.where(AgentScheduledTask.enabled.is_(True))
    return (await session.execute(stmt)).scalar() or 0


@with_session
async def list_scheduled_tasks(
    chat_id: int, session: AsyncSession | None = None
) -> list[AgentScheduledTask]:
    """All tasks of one chat, oldest first."""
    assert session is not None
    stmt = (
        sqlalchemy.select(AgentScheduledTask)
        .where(AgentScheduledTask.chat_id == chat_id)
        .order_by(AgentScheduledTask.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


@with_session
async def get_scheduled_task(
    task_id: int, session: AsyncSession | None = None
) -> AgentScheduledTask | None:
    assert session is not None
    return await session.get(AgentScheduledTask, task_id)


@with_session
async def get_due_scheduled_tasks(
    now: datetime.datetime, session: AsyncSession | None = None
) -> list[AgentScheduledTask]:
    """Enabled tasks whose next_run_at has come, oldest due first."""
    assert session is not None
    stmt = (
        sqlalchemy.select(AgentScheduledTask)
        .where(
            AgentScheduledTask.enabled.is_(True),
            AgentScheduledTask.next_run_at.is_not(None),
            AgentScheduledTask.next_run_at <= _as_utc(now),
        )
        .order_by(AgentScheduledTask.next_run_at.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


@with_tx
async def create_scheduled_task(
    *,
    chat_id: int,
    creator_id: int,
    title: str | None,
    prompt: str,
    schedule_kind: str,
    schedule_value: str,
    timezone: str,
    next_run_at: datetime.datetime,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Insert a task. Returns None when the chat already has the maximum."""
    assert session is not None
    enabled_count = await count_scheduled_tasks(
        chat_id, enabled_only=True, session=session
    )
    if enabled_count >= MAX_TASKS_PER_CHAT:
        return None
    task = AgentScheduledTask(
        chat_id=chat_id,
        creator_id=creator_id,
        title=title,
        prompt=prompt,
        schedule_kind=schedule_kind,
        schedule_value=schedule_value,
        timezone=timezone,
        next_run_at=_as_utc(next_run_at),
        enabled=True,
    )
    session.add(task)
    await session.flush()
    return task


@with_tx
async def mark_scheduled_task_fired(
    task_id: int,
    *,
    fired_at: datetime.datetime,
    next_run_at: datetime.datetime | None,
    enabled: bool,
    session: AsyncSession | None = None,
) -> bool:
    """Advance a task after claiming a firing.

    Done before the run starts so a crash mid-run cannot replay the firing on
    the next tick. `enabled=False`/`next_run_at=None` retires a one-time task.
    """
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return False
    task.last_run_at = _as_utc(fired_at)
    task.next_run_at = _as_utc(next_run_at) if next_run_at is not None else None
    task.enabled = enabled
    task.last_status = "running"
    task.last_error = None
    await session.flush()
    return True


@with_tx
async def finish_scheduled_task_run(
    task_id: int,
    *,
    status: str,
    error: str | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Record the outcome of a run that was claimed by mark_scheduled_task_fired."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return False
    task.last_status = status
    task.last_error = error[:512] if error else None
    await session.flush()
    return True


@with_tx
async def set_scheduled_task_enabled(
    task_id: int,
    *,
    enabled: bool,
    next_run_at: datetime.datetime | None,
    session: AsyncSession | None = None,
) -> AgentScheduledTask | None:
    """Pause (enabled=False, next_run_at=None) or resume with a new next run."""
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return None
    task.enabled = enabled
    task.next_run_at = _as_utc(next_run_at) if next_run_at is not None else None
    if enabled:
        task.last_status = None
        task.last_error = None
    await session.flush()
    return task


@with_tx
async def delete_scheduled_task(
    task_id: int, session: AsyncSession | None = None
) -> bool:
    assert session is not None
    task = await session.get(AgentScheduledTask, task_id)
    if task is None:
        return False
    await session.delete(task)
    await session.flush()
    return True


@with_tx
async def delete_finished_scheduled_tasks(
    before: datetime.datetime, session: AsyncSession | None = None
) -> int:
    """Drop one-time tasks that fired before `before`: they can never run again."""
    assert session is not None
    result = await session.execute(
        sqlalchemy.delete(AgentScheduledTask).where(
            AgentScheduledTask.schedule_kind == "once",
            AgentScheduledTask.enabled.is_(False),
            AgentScheduledTask.last_run_at.is_not(None),
            AgentScheduledTask.last_run_at < _as_utc(before),
        )
    )
    await session.flush()
    return result.rowcount or 0
