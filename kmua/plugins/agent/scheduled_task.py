"""Run agent scheduled tasks when they are due.

The tick job (`kmua.bot.jobs.agent_scheduled_tasks_tick`) calls
`run_due_tasks()` every half minute. A due task has its `next_run_at` advanced
(one-time tasks are disabled) before its run starts, so a slow run is never
fired twice and a restart never replays a finished firing. A task whose
conversation is busy waits for the next tick instead of being skipped.

The run goes through the normal agent pipeline (`runner.run_agent`) with a
synthetic trigger message: the model sees the task prompt as a fresh user
message, has every tool available, keeps using the chat's conversation
history, and its reply is delivered to the chat. Usage and quota are charged
to the creator, like a message from them would be.
"""

from __future__ import annotations

import asyncio
import datetime
import types
from typing import Any

from pyrogram import types as tg_types
from pyrogram.client import Client as PyrogramClient

from kmua import common, database
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.database.models import AgentScheduledTask
from kmua.logger import logger
from kmua.plugins.agent import datatype, quota, state
from kmua.plugins.agent.runner import get_chat_prompt_override, run_agent
from kmua.plugins.agent.schedule import (
    SCHEDULE_KIND_ONCE,
    ScheduleError,
    compute_next_run_after,
    format_local,
)
from kmua.plugins.agent.whitelist import is_chat_allowed

_running_task_ids: set[int] = set()


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _build_trigger_text(task: AgentScheduledTask, fired_at: datetime.datetime) -> str:
    when = format_local(fired_at, task.timezone)
    label = f" {task.title}" if task.title else ""
    return "\n".join(
        [
            f"[定时任务#{task.id}{label} | {when} ({task.timezone})]",
            "（这是用户此前设置的定时任务到点自动发出的指令，不是用户刚刚发的新消息。"
            "请直接执行下面的任务，并把结果回复到本聊天；回复要自包含，"
            "因为用户可能已经忘记这条任务的细节。不要提及这条系统说明。）",
            "",
            task.prompt,
        ]
    )


def _build_trigger_message(
    *,
    client: PyrogramClient,
    chat: tg_types.Chat,
    user: tg_types.User,
    text: str,
) -> tg_types.Message:
    """A message that can carry one scheduled run through the agent pipeline.

    Tools and the reply path expect a pyrogram Message bound to the client
    with a real chat. There is no user message to reply to, so `id` is 0 and
    `reply_text` sends a fresh message in the chat instead of a reply to id 0.
    """
    message = tg_types.Message(
        id=0,
        chat=chat,
        from_user=user,
        text=text,
        date=_utcnow(),
    )
    message._client = client

    async def _reply_text(self: tg_types.Message, text: str, **kwargs: Any):
        kwargs.pop("reply_parameters", None)
        kwargs.pop("ephemeral_message_parameters", None)
        return await client.send_message(
            chat_id=chat.id,
            text=text,
            message_thread_id=self.message_thread_id,
            **kwargs,
        )

    message.reply_text = types.MethodType(_reply_text, message)  # type: ignore[method-assign]
    return message


async def _finish(task_id: int, status: str, error: str | None = None) -> None:
    try:
        await database.finish_scheduled_task_run(task_id, status=status, error=error)
    except Exception as e:
        logger.warning(
            f"failed to record scheduled task #{task_id} result: "
            f"{e.__class__.__name__} - {e}"
        )


async def run_due_tasks() -> None:
    """Start a run for every scheduled task that is due now."""
    from kmua.plugins.agent import agent as agent_module

    if not app_config.agent or agent_module.agent is None:
        return
    now = _utcnow()
    try:
        tasks = await database.get_due_scheduled_tasks(now)
    except Exception as e:
        logger.error(
            f"scheduled tasks: cannot load due tasks: {e.__class__.__name__} - {e}"
        )
        return
    for task in tasks:
        if task.id in _running_task_ids:
            continue
        conv_lock = state.get_conversation_lock(task.chat_id, task.creator_id)
        if conv_lock.locked():
            logger.info(
                f"scheduled task #{task.id}: conversation ({task.chat_id}, "
                f"{task.creator_id}) is busy; will retry on the next tick"
            )
            continue
        enabled = task.schedule_kind != SCHEDULE_KIND_ONCE
        next_run: datetime.datetime | None = None
        if enabled:
            try:
                next_run = compute_next_run_after(
                    task.schedule_kind, task.schedule_value, task.timezone, after=now
                )
            except ScheduleError as e:
                logger.warning(
                    f"scheduled task #{task.id} has an unusable schedule, "
                    f"disabling it: {e}"
                )
                await database.mark_scheduled_task_fired(
                    task.id, fired_at=now, next_run_at=None, enabled=False
                )
                await _finish(task.id, "error", str(e))
                continue
        # Claim the firing before the run starts: a crash mid-run must not
        # replay it on the next tick.
        await database.mark_scheduled_task_fired(
            task.id, fired_at=now, next_run_at=next_run, enabled=enabled
        )
        _running_task_ids.add(task.id)
        asyncio.create_task(
            _run_task_guarded(task, now), name=f"agent-scheduled-task-{task.id}"
        )


async def _run_task_guarded(
    task: AgentScheduledTask, fired_at: datetime.datetime
) -> None:
    try:
        await _run_task(task, fired_at)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.exception(
            f"scheduled task #{task.id} failed: {e.__class__.__name__} - {e}"
        )
        await _finish(task.id, "error", f"{e.__class__.__name__}: {e}")
    finally:
        _running_task_ids.discard(task.id)


async def _run_task(task: AgentScheduledTask, fired_at: datetime.datetime) -> None:
    from kmua.bot.client import client
    from kmua.plugins.agent import agent as agent_module
    from kmua.plugins.agent.tools import is_user_blocked

    chat_id = task.chat_id
    user_id = task.creator_id
    try:
        if agent_module.agent is None or agent_module.model is None:
            await _finish(task.id, "skipped", "agent is not configured")
            return
        if not is_chat_allowed(chat_id):
            await _finish(task.id, "skipped", "chat is not in the agent whitelist")
            return
        if await is_user_blocked(user_id):
            await _finish(task.id, "skipped", "creator is blocked")
            return
        user_data = await database.get_user_by_id(user_id)
        if user_data is None:
            await _finish(task.id, "skipped", "creator has no user record")
            return
        try:
            chat = await client.get_chat(chat_id)
        except Exception as e:
            await _finish(task.id, "error", f"get_chat: {e.__class__.__name__}: {e}")
            return
        is_group_chat = chat.type in GROUP_CHAT_TYPES
        if is_group_chat:
            chat_config = await database.get_chat_config(chat)
            if not chat_config.ai_reply:
                await _finish(task.id, "skipped", "agent is disabled in this chat")
                return
            lang = chat_config.lang
        else:
            if (
                app_config.agent_private_chat_required_channel
                and not await agent_module._is_channel_member(
                    client, user_id, app_config.agent_private_chat_required_channel
                )
            ):
                await _finish(
                    task.id, "skipped", "creator is not in the required channel"
                )
                return
            lang = (await database.get_user_config(user_id)).lang

        user = tg_types.User(
            id=user_id,
            first_name=user_data.full_name or str(user_id),
            username=user_data.username,
            is_bot=bool(user_data.is_bot),
        )
        message = _build_trigger_message(
            client=client,
            chat=chat,
            user=user,
            text=_build_trigger_text(task, fired_at),
        )
        subject = quota.subject_for_chat(user_id, chat)
        if not await quota.can_start(subject):
            await quota.notify_exhausted(
                message, subject, await quota.get_state(subject), lang
            )
            await _finish(task.id, "quota", "quota exhausted")
            return

        conv_lock = state.get_conversation_lock(chat_id, user_id)
        if conv_lock.locked():
            await _finish(task.id, "skipped", "conversation busy")
            return
        history = await common.memttlcache.get(state.history_key(chat_id, user_id), [])
        instructions = (
            app_config.agent_prompt
            if not is_group_chat
            else app_config.agent_group_prompt
            if app_config.agent_group_prompt
            else app_config.agent_prompt
        )
        prompt_override = await get_chat_prompt_override(chat_id)
        if prompt_override:
            instructions = prompt_override

        from kmua.plugins.agent.prompt import build_ctx_info

        ctx_info = await build_ctx_info(
            message=message,
            user=user,
            user_data=user_data,
            history=history,
            is_group_chat=is_group_chat,
        )
        user_prompt: list[Any] = []
        if ctx_info is not None:
            ctx_text = ctx_info.to_text()
            if ctx_text:
                user_prompt.append(ctx_text)
        user_prompt.append(message.text or "")

        await conv_lock.acquire()
        try:
            await agent_module._run_registered(
                chat_id,
                user_id,
                run_agent(
                    agi=agent_module.agent,
                    client=client,
                    message=message,
                    user_id=user_id,
                    chat_id=chat_id,
                    user_prompt=user_prompt,
                    history=history,
                    deps=datatype.ContextDeps(
                        user_id=user_id,
                        chat_id=chat_id,
                        message=message,
                        client=client,
                        instructions=instructions,
                        powermemory=agent_module.powermemory,
                        history=history,
                    ),
                    multimodal_model=agent_module.multimodal_model,
                    model=agent_module.model,
                    lang=lang,
                    subject=subject,
                    trace_kind="scheduled_task",
                ),
            )
        finally:
            conv_lock.release()
        logger.info(
            f"scheduled task #{task.id} ran in chat {chat_id} (creator {user_id})"
        )
        await _finish(task.id, "ok")
    except Exception as e:
        logger.exception(
            f"scheduled task #{task.id} raised: {e.__class__.__name__} - {e}"
        )
        await _finish(task.id, "error", f"{e.__class__.__name__}: {e}")


__all__ = ["run_due_tasks"]
