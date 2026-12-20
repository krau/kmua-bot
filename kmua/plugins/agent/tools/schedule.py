"""Agent tool for managing user-owned scheduled actions (Gemini-style).

Allows the conversational agent to create, list, update, pause, resume, and
delete one-shot or recurring (cron) scheduled prompts on behalf of the user.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from kmua import database
from kmua.database.agent_schedule import (
    MODE_AGENT,
    MODE_MESSAGE,
    SCHEDULE_TYPE_CRON,
    SCHEDULE_TYPE_ONCE,
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    compute_next_cron_run,
    ensure_utc,
    parse_run_at,
    validate_cron_expression,
    validate_prompt_length,
    validate_timezone,
)
from kmua.database.agent_schedule import AgentScheduledTask
from kmua.config import app_config

from .. import datatype


def _format_local_time(dt: datetime | None, tz_name: str) -> str:
    if dt is None:
        return "none"
    try:
        tz = validate_timezone(tz_name)
        return ensure_utc(dt).astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
    except ValueError:
        return ensure_utc(dt).isoformat()


def _format_task_summary(task: AgentScheduledTask) -> str:
    sched = (
        f"cron `{task.cron_expr}` ({task.timezone})"
        if task.schedule_type == SCHEDULE_TYPE_CRON
        else f"once ({task.timezone})"
    )
    next_str = _format_local_time(task.next_run_at, task.timezone)
    runs = (
        f"{task.run_count}/{task.max_runs}"
        if task.max_runs is not None
        else str(task.run_count)
    )
    line = (
        f"- #{task.id} [{task.status}|{task.mode}] {task.title} | {sched} | "
        f"next: {next_str} | runs: {runs}"
    )
    if task.last_error:
        line += f" | last_error: {task.last_error}"
    return line


def _check_group_mode_allowed(is_group: bool, target_mode: str) -> str | None:
    """Return an error message if `target_mode` is disallowed for this chat type."""
    if not is_group:
        return None
    if target_mode == MODE_AGENT and not app_config.agent_schedule_allow_groups:
        return (
            "Error: AI-executed scheduled tasks (mode='agent') are disabled "
            "in group chats. Use mode='message' for static reminders."
        )
    if (
        target_mode == MODE_MESSAGE
        and not app_config.agent_schedule_allow_group_messages
    ):
        return "Error: Scheduled reminders are disabled in group chats."
    return None


async def _check_task_limits(
    user_id: int, chat_id: int, is_group: bool
) -> str | None:
    """Enforce per-user and (for groups) per-chat active scheduled task caps."""
    user_limit = app_config.agent_schedule_max_per_user
    if user_limit > 0:
        active_count = await database.count_active_scheduled_tasks(user_id)
        if active_count >= user_limit:
            return (
                f"Error: Scheduled task limit reached ({active_count}/{user_limit}). "
                "Delete or complete an existing task first."
            )
    if is_group:
        chat_limit = app_config.agent_schedule_max_per_chat
        if chat_limit > 0:
            chat_count = await database.count_active_scheduled_tasks_in_chat(chat_id)
            if chat_count >= chat_limit:
                return (
                    f"Error: Group scheduled task limit reached "
                    f"({chat_count}/{chat_limit}). "
                    "Delete or complete an existing task in this group first."
                )
    return None


async def prepare_schedule_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Expose scheduled-task management only when enabled and allowed in this chat."""
    if not app_config.agent_schedules_enabled or ctx.deps.is_scheduled_run:
        return None
    if ctx.deps.is_group_chat and not (
        app_config.agent_schedule_allow_groups
        or app_config.agent_schedule_allow_group_messages
    ):
        return None
    return tool_def


async def manage_scheduled_tasks(
    ctx: RunContext[datatype.ContextDeps],
    operation: Literal["create", "list", "update", "pause", "resume", "delete"],
    task_id: int | None = None,
    mode: Literal["agent", "message"] | None = None,
    title: str | None = None,
    prompt: str | None = None,
    schedule_type: Literal["once", "cron"] | None = None,
    run_at: str | None = None,
    cron_expr: str | None = None,
    timezone: str | None = None,
    max_runs: int | None = None,
) -> str:
    """Create, list, update, pause, resume, or delete scheduled tasks and reminders.

    Supports two execution modes:
    - `mode="message"` (static reminder, 0 token cost): sends `prompt` verbatim
      to this chat at the scheduled time without invoking the LLM. Use this for
      simple one-shot or recurring reminders (e.g. "remind me in 30 minutes to
      join the meeting" or "remind me every night at 23:00 to sleep").
    - `mode="agent"` (AI task): wakes the background AI agent at the scheduled
      time to search the web, fetch pages, or synthesize an answer and send the
      result back to this chat (similar to Gemini Scheduled Actions).

    IMPORTANT guidelines when creating or updating a task:
    - Always pick `mode="message"` when no live data or AI reasoning is needed
      at trigger time; pick `mode="agent"` when the task needs web search,
      live status checks, or dynamic summarization.
    - Always resolve relative times (like "tomorrow at 8am" or "in 2 hours")
      against the current time first (call `time_info` if unsure).
    - For `mode="agent"`, rewrite `prompt` into a completely self-contained
      instruction that makes sense without prior conversation history (expand
      pronouns like "it" or "that repo" into explicit names/URLs).
    - For `mode="agent"`, if the user only wants to be notified when a condition
      is met (e.g. "tell me only if there's a new release"), instruct the future
      run in `prompt` to call `EndTurn` without sending a message when there is nothing to report.
    - Treat `task_id` as an internal identifier for tool calls; refer to tasks
      by their title when replying to the user rather than exposing raw IDs.

    Args:
        operation: Action to perform: "create", "list", "update", "pause",
            "resume", or "delete".
        task_id: Required for "update", "pause", "resume", and "delete".
        mode: "message" for static text reminders (0 token cost) or "agent" for
            AI-executed tasks (defaults to "agent" on create if omitted).
        title: Short human-readable title (required for "create").
        prompt: Exact reminder text (for mode="message") or self-contained AI
            instruction (for mode="agent"). Required for "create".
        schedule_type: "once" for a one-time run, or "cron" for recurring
            (required for "create").
        run_at: ISO-8601 datetime string for "once" tasks, e.g.
            "2026-12-20T09:00:00+08:00" (required when schedule_type="once").
        cron_expr: Standard 5-field crontab expression (min hour dom mon dow),
            e.g. "0 8 * * *" for daily at 08:00 (required when schedule_type="cron").
        timezone: IANA timezone name (defaults to bot config, e.g. "Asia/Shanghai").
        max_runs: Optional maximum number of executions for recurring tasks.
    """
    user_id = ctx.deps.user_id
    chat_id = ctx.deps.chat_id
    default_tz = app_config.agent_schedule_default_timezone
    min_interval = app_config.agent_schedule_min_interval_minutes

    if operation == "list":
        tasks = await database.list_scheduled_tasks(user_id, chat_id=chat_id)
        if not tasks:
            return "No scheduled tasks found in this chat."
        return "Scheduled tasks:\n" + "\n".join(_format_task_summary(t) for t in tasks)

    if operation == "create":
        if not title or not title.strip():
            return "Error: 'title' is required to create a scheduled task."
        if not prompt or not prompt.strip():
            return "Error: 'prompt' is required to create a scheduled task."
        if schedule_type not in (SCHEDULE_TYPE_ONCE, SCHEDULE_TYPE_CRON):
            return "Error: 'schedule_type' must be 'once' or 'cron'."
        target_mode = mode or MODE_AGENT
        if target_mode not in (MODE_AGENT, MODE_MESSAGE):
            return "Error: 'mode' must be 'agent' or 'message'."
        if group_err := _check_group_mode_allowed(ctx.deps.is_group_chat, target_mode):
            return group_err
        try:
            prompt = validate_prompt_length(prompt, target_mode)
        except ValueError as e:
            return f"Error: {e}"

        if limit_err := await _check_task_limits(
            user_id, chat_id, ctx.deps.is_group_chat
        ):
            return limit_err

        tz_name = (timezone or default_tz).strip()
        try:
            validate_timezone(tz_name)
        except ValueError as e:
            return f"Error: {e}"

        now = datetime.now(UTC)
        if schedule_type == SCHEDULE_TYPE_ONCE:
            if not run_at:
                return "Error: 'run_at' (ISO-8601 datetime) is required for 'once' tasks."
            try:
                next_run = parse_run_at(run_at, tz_name)
            except ValueError as e:
                return f"Error: {e}"
            if next_run <= now:
                return "Error: 'run_at' must be in the future."
            cron_clean = None
        else:
            if not cron_expr:
                return "Error: 'cron_expr' (5-field crontab) is required for 'cron' tasks."
            try:
                validate_cron_expression(
                    cron_expr, tz_name, min_interval_minutes=min_interval, now=now
                )
                next_run = compute_next_cron_run(cron_expr, tz_name, after=now)
            except ValueError as e:
                return f"Error: {e}"
            cron_clean = cron_expr.strip()

        if max_runs is not None and max_runs < 1:
            return "Error: 'max_runs' must be at least 1."

        thread_id = (
            getattr(ctx.deps.message, "message_thread_id", None)
            if ctx.deps.message is not None
            else None
        )
        task = await database.create_scheduled_task(
            user_id=user_id,
            chat_id=chat_id,
            thread_id=thread_id,
            is_group=ctx.deps.is_group_chat,
            mode=target_mode,
            title=title,
            prompt=prompt,
            schedule_type=schedule_type,
            cron_expr=cron_clean,
            timezone=tz_name,
            next_run_at=next_run,
            max_runs=max_runs,
        )
        return f"Created scheduled task:\n{_format_task_summary(task)}"

    if task_id is None:
        return f"Error: 'task_id' is required for operation '{operation}'."

    existing = await database.get_scheduled_task(task_id)
    if existing is None or existing.user_id != user_id:
        return f"Error: Scheduled task #{task_id} not found."

    if operation == "delete":
        await database.delete_scheduled_task(task_id, user_id)
        return f"Deleted scheduled task #{task_id} ({existing.title})."

    if operation == "pause":
        updated = await database.set_scheduled_task_status(
            task_id, user_id, STATUS_PAUSED
        )
        assert updated is not None
        return f"Paused scheduled task:\n{_format_task_summary(updated)}"

    if operation == "resume":
        if group_err := _check_group_mode_allowed(existing.is_group, existing.mode):
            return group_err
        if existing.max_runs is not None and existing.run_count >= existing.max_runs:
            return (
                f"Error: Task #{task_id} has already reached its max_runs limit "
                f"({existing.run_count}/{existing.max_runs}). "
                "Use operation='update' to raise 'max_runs' first."
            )
        if existing.status in (STATUS_COMPLETED, STATUS_FAILED):
            if limit_err := await _check_task_limits(
                user_id, existing.chat_id, existing.is_group
            ):
                return limit_err
        now = datetime.now(UTC)
        next_run: datetime | None = existing.next_run_at
        if existing.schedule_type == SCHEDULE_TYPE_CRON:
            if not existing.cron_expr:
                return f"Error: Task #{task_id} has no cron expression."
            try:
                next_run = compute_next_cron_run(
                    existing.cron_expr, existing.timezone, after=now
                )
            except ValueError as e:
                return f"Error: {e}"
        else:
            if next_run is None or ensure_utc(next_run) <= now:
                return (
                    f"Error: One-time task #{task_id} has already passed its run time. "
                    "Use operation='update' with a new future 'run_at' instead."
                )
        updated = await database.set_scheduled_task_status(
            task_id, user_id, STATUS_ACTIVE, next_run_at=next_run
        )
        assert updated is not None
        return f"Resumed scheduled task:\n{_format_task_summary(updated)}"

    # operation == "update"
    target_mode = mode or existing.mode
    if target_mode not in (MODE_AGENT, MODE_MESSAGE):
        return "Error: 'mode' must be 'agent' or 'message'."
    if group_err := _check_group_mode_allowed(existing.is_group, target_mode):
        return group_err
    effective_prompt = prompt if prompt is not None else existing.prompt
    try:
        validated_prompt = validate_prompt_length(effective_prompt, target_mode)
    except ValueError as e:
        return f"Error: {e}"
    if prompt is not None:
        prompt = validated_prompt
    target_type = schedule_type or existing.schedule_type
    target_tz = (timezone or existing.timezone).strip()
    try:
        validate_timezone(target_tz)
    except ValueError as e:
        return f"Error: {e}"

    now = datetime.now(UTC)
    new_next_run: datetime | None = None
    new_cron: str | None = cron_expr

    if target_type == SCHEDULE_TYPE_ONCE:
        if run_at is not None:
            try:
                new_next_run = parse_run_at(run_at, target_tz)
            except ValueError as e:
                return f"Error: {e}"
            if new_next_run <= now:
                return "Error: 'run_at' must be in the future."
        elif schedule_type == SCHEDULE_TYPE_ONCE:
            return "Error: Switching to 'once' requires a future 'run_at'."
    else:
        effective_cron = cron_expr or existing.cron_expr
        if not effective_cron:
            return "Error: 'cron_expr' is required for 'cron' tasks."
        if cron_expr is not None or timezone is not None or schedule_type is not None:
            try:
                validate_cron_expression(
                    effective_cron,
                    target_tz,
                    min_interval_minutes=min_interval,
                    now=now,
                )
                new_next_run = compute_next_cron_run(
                    effective_cron, target_tz, after=now
                )
            except ValueError as e:
                return f"Error: {e}"
            new_cron = effective_cron

    if max_runs is not None and max_runs < 1:
        return "Error: 'max_runs' must be at least 1."

    if new_next_run is not None and existing.status in (
        STATUS_COMPLETED,
        STATUS_FAILED,
    ):
        if limit_err := await _check_task_limits(
            user_id, existing.chat_id, existing.is_group
        ):
            return limit_err

    updated = await database.update_scheduled_task(
        task_id,
        user_id,
        mode=target_mode,
        title=title,
        prompt=prompt,
        schedule_type=target_type,
        cron_expr=new_cron,
        timezone=target_tz,
        next_run_at=new_next_run,
        max_runs=max_runs,
    )
    if updated is None:
        return f"Error: Scheduled task #{task_id} not found."
    return f"Updated scheduled task:\n{_format_task_summary(updated)}"


__all__ = ["manage_scheduled_tasks", "prepare_schedule_tools"]
