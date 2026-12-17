"""Scheduled task tools: let chat users ask the bot to do something later or
repeatedly (Gemini-style scheduled actions), stored in agent_scheduled_tasks and
fired by kmua.plugins.agent.scheduled_task on its tick.
"""

from __future__ import annotations

import datetime
from typing import Literal

from pydantic_ai import ModelRetry, RunContext
from pyrogram.enums import ChatType

from kmua import common, database
from kmua.config import app_config
from kmua.database.models import AgentScheduledTask
from kmua.database.scheduled_task import MAX_TASKS_PER_CHAT
from kmua.logger import logger
from kmua.plugins.agent import datatype
from kmua.plugins.agent.schedule import (
    SCHEDULE_KIND_CRON,
    SCHEDULE_KIND_ONCE,
    ScheduleError,
    compute_first_run,
    describe_schedule,
    format_local,
)

MAX_PROMPT_CHARS = 2000
MAX_TITLE_CHARS = 64


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _can_manage(
    ctx: RunContext[datatype.ContextDeps], task: AgentScheduledTask
) -> bool:
    """The creator may manage their task; in a group, chat admins may too."""
    if task.creator_id == ctx.deps.user_id:
        return True
    message = ctx.deps.message
    chat = message.chat if message is not None else None
    if chat is None or chat.type == ChatType.PRIVATE:
        return False
    try:
        return await common.can_user_manage_bot_in_chat(ctx.deps.user_id, chat)
    except Exception as e:
        logger.debug(f"scheduled task manage check failed: {e.__class__.__name__}: {e}")
        return False


async def schedule_task(
    ctx: RunContext[datatype.ContextDeps],
    prompt: str,
    schedule_kind: Literal["once", "cron"],
    schedule_value: str,
    timezone: str | None = None,
    title: str | None = None,
) -> str:
    """Create a scheduled task: `prompt` will be handled by you automatically at the scheduled time in this chat, and your reply will be sent here.

    Use this when the user asks for something to be done later or repeatedly,
    e.g. "每天早上8点给我一份今天的科技新闻摘要" or "明天下午3点提醒我开会".
    Only create a scheduled task when the user explicitly asks for a recurring
    or future task. First get the current time with time_info (use the same
    timezone) so the schedule you calculate is right.

    Args:
        prompt: The instruction to carry out when the task fires, written as a
            clear, self-contained request the future you can act on, e.g.
            "搜索今天的科技新闻，整理成 3 条短摘要发给用户" or
            "提醒用户：下午三点开会".
        schedule_kind: "once" for a single run, "cron" for a repeating task.
        schedule_value: For "once": an ISO 8601 datetime, e.g.
            "2026-12-18T08:00:00+08:00" (without an offset it is read in the
            timezone below). For "cron": a 5-field crontab expression
            "minute hour day-of-month month day-of-week", e.g. "0 8 * * *"
            for 08:00 every day, "30 9 * * 1-5" for 09:30 on weekdays.
        timezone: IANA timezone name, e.g. "Asia/Shanghai" or "UTC". Defaults
            to the bot's configured timezone.
        title: Optional short label for the task list.

    Returns:
        Confirmation with the new task id and its next run time, or an error
        message explaining why the task could not be created.
    """
    if not prompt or not prompt.strip():
        raise ModelRetry("prompt must not be empty.")
    prompt = prompt.strip()
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ModelRetry(
            f"prompt is too long ({len(prompt)} chars); limit is {MAX_PROMPT_CHARS}."
        )
    kind = schedule_kind
    if kind not in (SCHEDULE_KIND_ONCE, SCHEDULE_KIND_CRON):
        raise ModelRetry("schedule_kind must be 'once' or 'cron'.")
    value = (schedule_value or "").strip()
    if not value:
        raise ModelRetry("schedule_value must not be empty.")
    tz_name = (timezone or app_config.agent_scheduled_task_timezone).strip()
    title_clean = (title or "").strip()[:MAX_TITLE_CHARS] or None

    now = _now()
    try:
        next_run = compute_first_run(kind, value, tz_name, now=now)
    except ScheduleError as e:
        raise ModelRetry(str(e))

    task = await database.create_scheduled_task(
        chat_id=ctx.deps.chat_id,
        creator_id=ctx.deps.user_id,
        title=title_clean,
        prompt=prompt,
        schedule_kind=kind,
        schedule_value=value,
        timezone=tz_name,
        next_run_at=next_run,
    )
    if task is None:
        return (
            f"Cannot create scheduled task: this chat already has "
            f"{MAX_TASKS_PER_CHAT} enabled scheduled tasks. Cancel or pause one first."
        )
    when = format_local(next_run, tz_name)
    return (
        f"Scheduled task created: id={task.id}, schedule={describe_schedule(kind, value, tz_name)}, "
        f"next run: {when} ({tz_name})."
    )


async def list_scheduled_tasks(ctx: RunContext[datatype.ContextDeps]) -> str:
    """List this chat's scheduled tasks: id, title, schedule, next run and status.

    Returns one line per task, newest id first, or a note when there are none.
    """
    tasks = await database.list_scheduled_tasks(ctx.deps.chat_id)
    if not tasks:
        return "This chat has no scheduled tasks."
    lines = []
    for task in tasks:
        title = task.title or "(no title)"
        schedule = describe_schedule(
            task.schedule_kind, task.schedule_value, task.timezone
        )
        if task.enabled and task.next_run_at is not None:
            state = f"enabled, next run: {format_local(task.next_run_at, task.timezone)} ({task.timezone})"
        elif task.schedule_kind == SCHEDULE_KIND_ONCE and task.last_run_at is not None:
            state = f"finished ({task.last_status or 'done'})"
        elif task.schedule_kind == SCHEDULE_KIND_ONCE:
            state = "paused (not run yet)"
        else:
            state = f"paused (last: {task.last_status or 'never'})"
        lines.append(
            f"#{task.id} | {title} | {schedule} | {state} | creator id {task.creator_id}"
        )
    return "\n".join(lines)


async def cancel_scheduled_task(
    ctx: RunContext[datatype.ContextDeps], task_id: int
) -> str:
    """Cancel (delete) one of this chat's scheduled tasks by its id.

    Only the task's creator or a chat admin can cancel it.
    """
    task = await database.get_scheduled_task(task_id)
    if task is None or task.chat_id != ctx.deps.chat_id:
        return f"Scheduled task #{task_id} was not found in this chat."
    if not await _can_manage(ctx, task):
        return "Only the task's creator or a chat admin can cancel this task."
    await database.delete_scheduled_task(task_id)
    logger.info(
        f"scheduled task #{task_id} cancelled by user {ctx.deps.user_id} "
        f"in chat {ctx.deps.chat_id}"
    )
    return f"Scheduled task #{task_id} cancelled."


async def set_scheduled_task_enabled(
    ctx: RunContext[datatype.ContextDeps], task_id: int, enabled: bool
) -> str:
    """Pause (enabled=False) or resume (enabled=True) one of this chat's scheduled tasks.

    Use enabled=False to pause a periodic task without deleting it, and
    enabled=True to resume it: the next run is recomputed from now.
    Only the task's creator or a chat admin can change it.
    """
    task = await database.get_scheduled_task(task_id)
    if task is None or task.chat_id != ctx.deps.chat_id:
        return f"Scheduled task #{task_id} was not found in this chat."
    if not await _can_manage(ctx, task):
        return "Only the task's creator or a chat admin can change this task."

    if enabled:
        if task.enabled and task.next_run_at is not None:
            when = format_local(task.next_run_at, task.timezone)
            return f"Scheduled task #{task_id} is already enabled; next run: {when} ({task.timezone})."
        try:
            next_run = compute_first_run(
                task.schedule_kind, task.schedule_value, task.timezone, now=_now()
            )
        except ScheduleError as e:
            return f"Cannot resume scheduled task #{task_id}: {e}"
        await database.set_scheduled_task_enabled(
            task_id, enabled=True, next_run_at=next_run
        )
        when = format_local(next_run, task.timezone)
        return f"Scheduled task #{task_id} resumed; next run: {when} ({task.timezone})."

    if not task.enabled:
        return f"Scheduled task #{task_id} is already paused."
    await database.set_scheduled_task_enabled(task_id, enabled=False, next_run_at=None)
    return f"Scheduled task #{task_id} paused."


__all__ = [
    "schedule_task",
    "list_scheduled_tasks",
    "cancel_scheduled_task",
    "set_scheduled_task_enabled",
]
