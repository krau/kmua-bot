"""Background executor and Telegram UI for Agent scheduled tasks.

Agent-mode scheduled runs go through the same pipeline as a user message:
the task prompt is delivered as a synthetic trigger message (id 0) carrying
the conversation history, every tool, the chat's prompt override, ctx_info
and language. Usage and trace are recorded by that pipeline, not here.

The poller claims each due firing before it runs (advancing `next_run_at` in
a conditional UPDATE) and skips a conversation whose turn lock is held, so a
crash never replays a firing and a scheduled run never races a live turn.
"""

from __future__ import annotations

import asyncio
import html
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pyrogram
import pyrogram.enums
import pyrogram.errors
from pyrogram import types as tg_types
from pyrogram.client import Client as PyrogramClient
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua import common, database
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.database.agent_schedule import (
    MODE_MESSAGE,
    SCHEDULE_TYPE_CRON,
    SCHEDULE_TYPE_ONCE,
    STATUS_ACTIVE,
    STATUS_PAUSED,
    AgentScheduledTask,
    compute_next_cron_run,
    ensure_utc,
    validate_timezone,
)
from kmua.logger import logger
from kmua.plugins.agent import datatype, quota, runner, state
from kmua.plugins.agent.styling import convert_md_chunks
from kmua.plugins.agent.whitelist import is_chat_allowed

NO_NOTIFY_TOKEN = "[NO_NOTIFY]"
_MAX_TERMINAL_TASKS_SHOWN = 5

_inflight_task_ids: set[int] = set()
_concurrency_sem: asyncio.Semaphore | None = None
_concurrency_limit: int = 0


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _get_client() -> PyrogramClient:
    from kmua.bot.client import client

    return client


def _get_concurrency_semaphore() -> asyncio.Semaphore:
    global _concurrency_sem, _concurrency_limit
    limit = app_config.agent_schedule_concurrency
    if _concurrency_sem is None or _concurrency_limit != limit:
        _concurrency_sem = asyncio.Semaphore(limit)
        _concurrency_limit = limit
    return _concurrency_sem


def build_scheduled_prompt(task: AgentScheduledTask, now: datetime) -> str:
    """Build the trigger message text fed to the conversational agent."""
    try:
        tz = validate_timezone(task.timezone)
        local_now = ensure_utc(now).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        local_now = ensure_utc(now).isoformat()
    label = f" {task.title}" if task.title else ""
    return "\n".join(
        [
            f"[定时任务#{task.id}{label} | {local_now} ({task.timezone})]",
            "（这是用户此前设置的定时任务到点自动发出的指令，不是用户刚刚发的新消息。"
            "请直接执行下面的任务，并把结果回复到本聊天；回复要自包含，"
            "因为用户可能已经忘记这条任务的细节。不要提及这条系统说明。"
            f"如果任务要求仅在满足某条件时才通知、且当前不满足条件，只回复 `{NO_NOTIFY_TOKEN}`。）",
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
    thread_id: int | None = None,
    output_filter: Any = None,
) -> tg_types.Message:
    """A synthetic message that carries one scheduled run through the pipeline.

    There is no user message to reply to, so `id` is 0 and `reply_text` sends a
    fresh message in the chat (dropping reply_parameters) instead of replying
    to id 0. `output_filter`, when set, is consulted by `output.reply_output`
    with each outgoing text chunk; returning False suppresses that send.
    """
    message = tg_types.Message(
        id=0,
        chat=chat,
        from_user=user,
        text=text,
        date=_utcnow(),
        message_thread_id=thread_id,
    )
    message._client = client
    if output_filter is not None:
        message._output_filter = output_filter

    async def _reply_text(self: tg_types.Message, text: str, **kwargs: Any):
        kwargs.pop("reply_parameters", None)
        kwargs.pop("ephemeral_message_parameters", None)
        thread = kwargs.pop("message_thread_id", self.message_thread_id)
        return await client.send_message(
            chat_id=chat.id,
            text=text,
            message_thread_id=thread,
            **kwargs,
        )

    message.reply_text = types.MethodType(_reply_text, message)  # type: ignore[method-assign]
    return message


def is_silent_output(text: str) -> bool:
    """True when the model explicitly signaled that no notification should be sent."""
    cleaned = text.strip()
    return not cleaned or cleaned in (NO_NOTIFY_TOKEN, "NO_NOTIFY")


async def _format_creator_attribution(user_id: int) -> str | None:
    """Format a safe Markdown attribution link for group scheduled task outputs."""
    if user_id in quota.PSEUDO_USER_IDS:
        return None
    name = f"User {user_id}"
    try:
        db_user = await database.get_user_by_id(user_id)
        if db_user is not None and db_user.full_name:
            cleaned = (
                db_user.full_name.replace("[", "(")
                .replace("]", ")")
                .replace("\n", " ")
                .strip()
            )
            if cleaned:
                name = cleaned[:64]
    except Exception:
        pass
    return f"[{name}](tg://user?id={user_id})"


async def _is_group_admin(client: PyrogramClient, chat_id: int, user_id: int) -> bool:
    """Return True if `user_id` is a bot owner or an administrator of `chat_id`."""
    if user_id in app_config.owners:
        return True
    try:
        member = await common.get_chat_member(client, chat_id, user_id)
        return member.status in (
            pyrogram.enums.ChatMemberStatus.ADMINISTRATOR,
            pyrogram.enums.ChatMemberStatus.OWNER,
        )
    except Exception:
        return False


async def _deliver_scheduled_output(
    chat_id: int,
    text: str,
    *,
    title: str,
    thread_id: int | None = None,
    creator_label: str | None = None,
) -> bool:
    """Send scheduled task output to Telegram; returns False on permanent unreachability."""
    from kmua.bot.client import client

    body = text.strip()
    if body == title.strip():
        full_md = f"⏰ {body}"
    else:
        full_md = f"⏰ **{title}**\n\n{body}"
    if creator_label:
        full_md += f"\n\n_由 {creator_label} 设定_"
    kwargs: dict[str, Any] = {}
    if thread_id is not None:
        kwargs["message_thread_id"] = thread_id

    for plain, entities in convert_md_chunks(full_md):
        try:
            await client.send_message(chat_id, plain, entities=entities, **kwargs)
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            await client.send_message(chat_id, plain, entities=entities, **kwargs)
        except (
            pyrogram.errors.ChatWriteForbidden,
            pyrogram.errors.ChannelPrivate,
            pyrogram.errors.UserIsBlocked,
            pyrogram.errors.PeerIdInvalid,
        ):
            return False
        except Exception as e:
            logger.warning(
                f"schedule: styled send failed for chat {chat_id}: "
                f"{e.__class__.__name__}: {e}; falling back to plain text"
            )
            await client.send_message(chat_id, plain, **kwargs)
    return True


async def _notify_paused(
    chat_id: int, title: str, reason: str, *, thread_id: int | None = None
) -> None:
    """Best-effort notice when a task is automatically paused (e.g. quota exhausted)."""
    from kmua.bot.client import client

    kwargs: dict[str, Any] = {"parse_mode": pyrogram.enums.ParseMode.HTML}
    if thread_id is not None:
        kwargs["message_thread_id"] = thread_id
    try:
        await client.send_message(
            chat_id,
            f"⏸ 定时任务「<b>{html.escape(title)}</b>」已自动暂停: {html.escape(reason)}",
            **kwargs,
        )
    except Exception:
        pass


def _next_cron_after(task: AgentScheduledTask, after: datetime) -> datetime | None:
    if task.schedule_type != SCHEDULE_TYPE_CRON or not task.cron_expr:
        return None
    if task.max_runs is not None and (task.run_count + 1) >= task.max_runs:
        return None
    return compute_next_cron_run(task.cron_expr, task.timezone, after=after)


async def execute_scheduled_task(
    task: AgentScheduledTask, *, now: datetime | None = None
) -> None:
    """Run one due scheduled task under concurrency, quota, and failure guards."""
    ran_at = ensure_utc(now or datetime.now(UTC))
    grace_minutes = app_config.agent_schedule_misfire_grace_minutes
    if (
        grace_minutes > 0
        and task.next_run_at is not None
        and (ran_at - ensure_utc(task.next_run_at)) > timedelta(minutes=grace_minutes)
    ):
        next_slot = (
            compute_next_cron_run(task.cron_expr, task.timezone, after=ran_at)
            if task.schedule_type == SCHEDULE_TYPE_CRON and task.cron_expr
            else None
        )
        await database.advance_misfired_task(
            task.id, next_run_at=next_slot, reason="missed_window"
        )
        logger.info(
            f"schedule: skipped misfired task #{task.id} ({task.title!r}), "
            f"next_run_at={next_slot}"
        )
        return

    if not is_chat_allowed(task.chat_id):
        await database.record_scheduled_task_failure(
            task.id,
            error="chat_not_allowed",
            max_failures=1,
            next_run_at=None,
            force_status=STATUS_PAUSED,
        )
        return

    if task.is_group:
        if (
            task.mode == MODE_MESSAGE
            and not app_config.agent_schedule_allow_group_messages
        ):
            await database.record_scheduled_task_failure(
                task.id,
                error="group_messages_disabled",
                max_failures=1,
                next_run_at=None,
                force_status=STATUS_PAUSED,
            )
            return
        if task.mode != MODE_MESSAGE and not app_config.agent_schedule_allow_groups:
            await database.record_scheduled_task_failure(
                task.id,
                error="group_agent_disabled",
                max_failures=1,
                next_run_at=None,
                force_status=STATUS_PAUSED,
            )
            return

    creator_label = (
        await _format_creator_attribution(task.user_id) if task.is_group else None
    )

    if task.mode == MODE_MESSAGE:
        try:
            delivered = await _deliver_scheduled_output(
                task.chat_id,
                task.prompt,
                title=task.title,
                thread_id=task.thread_id,
                creator_label=creator_label,
            )
            if not delivered:
                await database.record_scheduled_task_failure(
                    task.id,
                    error="chat_unreachable",
                    max_failures=1,
                    next_run_at=None,
                    force_status=STATUS_PAUSED,
                )
                logger.info(
                    f"schedule: message task #{task.id} paused because chat "
                    f"{task.chat_id} is unreachable"
                )
                return
            next_run = _next_cron_after(task, ran_at)
            completed = task.schedule_type == SCHEDULE_TYPE_ONCE or next_run is None
            await database.record_scheduled_task_success(
                task.id,
                ran_at=ran_at,
                next_run_at=next_run,
                completed=completed,
            )
            logger.info(
                f"schedule: sent static reminder #{task.id} ({task.title!r}) "
                f"for user {task.user_id}"
            )
        except Exception as e:
            logger.warning(
                f"schedule: message task #{task.id} failed: {e.__class__.__name__}: {e}"
            )
            next_retry = (
                compute_next_cron_run(task.cron_expr, task.timezone, after=ran_at)
                if task.schedule_type == SCHEDULE_TYPE_CRON and task.cron_expr
                else None
            )
            await database.record_scheduled_task_failure(
                task.id,
                error=f"{e.__class__.__name__}: {e}",
                max_failures=app_config.agent_schedule_max_failures,
                next_run_at=next_retry,
            )
        return

    subject = quota.Subject(
        user_id=None if task.user_id in quota.PSEUDO_USER_IDS else task.user_id,
        chat_id=task.chat_id,
        in_group=task.is_group,
    )
    if not await quota.can_start(subject):
        await database.record_scheduled_task_failure(
            task.id,
            error="quota_exhausted",
            max_failures=1,
            next_run_at=None,
            force_status=STATUS_PAUSED,
        )
        await _notify_paused(
            task.chat_id,
            task.title,
            "AI 额度已用尽，补充额度后可使用 /schedules 恢复。",
            thread_id=task.thread_id,
        )
        return

    sem = _get_concurrency_semaphore()
    from kmua.plugins.agent import agent as agent_module
    from kmua.plugins.agent import prompt as prompt_module

    if agent_module.agent is None or agent_module.model is None:
        logger.warning(
            f"schedule: agent is not initialized; cannot run task #{task.id}"
        )
        next_retry = (
            _next_cron_after(task, ran_at)
            if task.schedule_type == SCHEDULE_TYPE_CRON
            else None
        )
        updated = await database.record_scheduled_task_failure(
            task.id,
            error="agent_not_configured",
            max_failures=app_config.agent_schedule_max_failures,
            next_run_at=next_retry,
        )
        if updated is not None and updated.status == STATUS_PAUSED:
            await _notify_paused(
                task.chat_id,
                task.title,
                f"连续失败 {updated.fail_count} 次（agent_not_configured）。",
                thread_id=task.thread_id,
            )
        return

    async with sem:
        client = _get_client()
        try:
            chat = await client.get_chat(task.chat_id)
        except Exception as e:
            logger.warning(
                f"schedule: task #{task.id} failed to load chat {task.chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )
            next_retry = (
                _next_cron_after(task, ran_at)
                if task.schedule_type == SCHEDULE_TYPE_CRON
                else None
            )
            updated = await database.record_scheduled_task_failure(
                task.id,
                error=f"get_chat: {e.__class__.__name__}: {e}",
                max_failures=app_config.agent_schedule_max_failures,
                next_run_at=next_retry,
            )
            if updated is not None and updated.status == STATUS_PAUSED:
                await _notify_paused(
                    task.chat_id,
                    task.title,
                    f"连续失败 {updated.fail_count} 次（{e.__class__.__name__}）。",
                    thread_id=task.thread_id,
                )
            return

        is_group_chat = chat.type in GROUP_CHAT_TYPES
        db_user = await database.get_user_by_id(task.user_id)
        if db_user is not None:
            user = tg_types.User(
                id=task.user_id,
                first_name=db_user.full_name or str(task.user_id),
                username=db_user.username,
                is_bot=bool(db_user.is_bot),
            )
            user_data: Any = db_user
        else:
            user = tg_types.User(
                id=task.user_id,
                first_name=str(task.user_id),
            )
            user_data = types.SimpleNamespace(
                id=task.user_id,
                full_name=str(task.user_id),
                username=None,
                user_config=None,
            )

        if is_group_chat:
            try:
                lang = (await database.get_chat_config(chat.id)).lang
            except Exception:
                lang = "zh-CN"
        else:
            try:
                lang = (await database.get_user_config(task.user_id)).lang
            except Exception:
                lang = "zh-CN"

        try:
            chat_id = task.chat_id
            user_id = task.user_id
            history = await common.memttlcache.get(
                state.history_key(chat_id, user_id), []
            )
            instructions = (
                app_config.agent_prompt
                if not is_group_chat
                else app_config.agent_group_prompt
                if app_config.agent_group_prompt
                else app_config.agent_prompt
            )
            prompt_override = await runner.get_chat_prompt_override(chat_id)
            if prompt_override:
                instructions = prompt_override
            message = _build_trigger_message(
                client=client,
                chat=chat,
                user=user,
                text=build_scheduled_prompt(task, ran_at),
                thread_id=task.thread_id,
                output_filter=lambda text: not is_silent_output(text),
            )
            ctx_info = await prompt_module.build_ctx_info(
                message=message,
                user=user,
                user_data=user_data,
                history=history,
                is_group_chat=is_group_chat,
            )
            nearby_count = (
                app_config.agent_group_context_nearby_message_count
                if is_group_chat
                else 0
            )
            coverage = await common.memttlcache.get(
                state.prompt_coverage_key(chat_id, user_id)
            )
            user_prompt, _, prompt_media_meta = await prompt_module.get_input_prompt(
                client,
                message,
                include_nearby=nearby_count,
                ctx=ctx_info,
                coverage=coverage,
            )
            async with state.get_conversation_lock(chat_id, user_id):
                await agent_module._run_registered(
                    chat_id,
                    user_id,
                    runner.run_agent(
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
                        coverage_meta=state.PromptCoverage(
                            last_message_id=message.id,
                            sent_media=prompt_media_meta,
                        ),
                    ),
                )
            next_run = _next_cron_after(task, ran_at)
            completed = task.schedule_type == SCHEDULE_TYPE_ONCE or next_run is None
            await database.record_scheduled_task_success(
                task.id,
                ran_at=ran_at,
                next_run_at=next_run,
                completed=completed,
            )
            logger.info(
                f"schedule: executed task #{task.id} ({task.title!r}) for user {task.user_id}"
            )
        except Exception as e:
            logger.warning(
                f"schedule: task #{task.id} failed: {e.__class__.__name__}: {e}"
            )
            next_retry = (
                _next_cron_after(task, ran_at)
                if task.schedule_type == SCHEDULE_TYPE_CRON
                else None
            )
            updated = await database.record_scheduled_task_failure(
                task.id,
                error=f"{e.__class__.__name__}: {e}",
                max_failures=app_config.agent_schedule_max_failures,
                next_run_at=next_retry,
            )
            if updated is not None and updated.status == STATUS_PAUSED:
                await _notify_paused(
                    task.chat_id,
                    task.title,
                    f"连续失败 {updated.fail_count} 次（{e.__class__.__name__}）。",
                    thread_id=task.thread_id,
                )


async def poll_scheduled_tasks() -> None:
    """Poll due tasks from the DB and dispatch them without overlapping runs."""
    if not (
        app_config.agent
        and app_config.agent_model
        and app_config.agent_schedules_enabled
    ):
        return

    from kmua.plugins.agent import agent as agent_module

    now = datetime.now(UTC)
    due_tasks = await database.get_due_scheduled_tasks(now, limit=20)
    if not due_tasks:
        return

    grace_minutes = app_config.agent_schedule_misfire_grace_minutes

    async def _run_and_release(t: AgentScheduledTask) -> None:
        try:
            await execute_scheduled_task(t, now=now)
        finally:
            _inflight_task_ids.discard(t.id)

    for task in due_tasks:
        if task.id in _inflight_task_ids:
            continue
        if task.mode != MODE_MESSAGE and (
            agent_module.agent is None or agent_module.model is None
        ):
            continue
        conv_lock = state.get_conversation_lock(task.chat_id, task.user_id)
        if conv_lock.locked():
            logger.info(
                f"schedule: task #{task.id} skipped: conversation "
                f"({task.chat_id}, {task.user_id}) is busy"
            )
            continue
        if (
            grace_minutes > 0
            and task.next_run_at is not None
            and (now - ensure_utc(task.next_run_at)) > timedelta(minutes=grace_minutes)
        ):
            next_slot = (
                compute_next_cron_run(task.cron_expr, task.timezone, after=now)
                if task.schedule_type == SCHEDULE_TYPE_CRON and task.cron_expr
                else None
            )
            await database.advance_misfired_task(
                task.id, next_run_at=next_slot, reason="missed_window"
            )
            logger.info(
                f"schedule: skipped misfired task #{task.id} ({task.title!r}), "
                f"next_run_at={next_slot}"
            )
            continue
        if task.next_run_at is None:
            continue
        next_run = _next_cron_after(task, now)
        completed = task.schedule_type == SCHEDULE_TYPE_ONCE or next_run is None
        claimed = await database.claim_scheduled_task_run(
            task.id,
            expected_next_run_at=task.next_run_at,
            next_run_at=next_run,
            completed=completed,
        )
        if not claimed:
            continue
        _inflight_task_ids.add(task.id)
        common.spawn(_run_and_release(task), name=f"agent-schedule-{task.id}")


async def _resolve_owner_names(
    tasks: list[AgentScheduledTask],
) -> dict[int, str]:
    """Best-effort map of user_id -> display name for admin /schedules view."""
    names: dict[int, str] = {}
    for uid in {t.user_id for t in tasks}:
        if uid in quota.PSEUDO_USER_IDS:
            names[uid] = "群管理员"
            continue
        try:
            db_user = await database.get_user_by_id(uid)
            if db_user is not None and db_user.full_name:
                names[uid] = db_user.full_name.strip()[:64]
                continue
        except Exception:
            pass
        names[uid] = f"User {uid}"
    return names


def _render_schedules_panel(
    tasks: list[AgentScheduledTask],
    *,
    show_owner: bool = False,
    owner_names: dict[int, str] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Render HTML summary and Pause/Resume/Delete inline buttons for /schedules."""
    if not tasks:
        return (
            "当前会话还没有定时任务。\n\n"
            "你可以直接用自然语言告诉我，例如：\n"
            "「半小时后提醒我开会」或「每天早上 8 点帮我搜一下 GitHub Trending 并总结」",
            None,
        )

    status_icon = {
        STATUS_ACTIVE: "🟢",
        STATUS_PAUSED: "⏸",
        "completed": "✅",
        "failed": "❌",
    }
    live_tasks = [t for t in tasks if t.status in (STATUS_ACTIVE, STATUS_PAUSED)]
    terminal_tasks = [
        t for t in tasks if t.status not in (STATUS_ACTIVE, STATUS_PAUSED)
    ]
    hidden_count = max(0, len(terminal_tasks) - _MAX_TERMINAL_TASKS_SHOWN)
    visible_tasks = live_tasks + terminal_tasks[-_MAX_TERMINAL_TASKS_SHOWN:]

    header = (
        "<b>本群定时任务列表（管理员视图）</b>\n"
        if show_owner
        else "<b>定时任务列表</b>\n"
    )
    lines = [header]
    buttons: list[list[InlineKeyboardButton]] = []
    for task in visible_tasks:
        icon = status_icon.get(task.status, "•")
        if task.schedule_type == SCHEDULE_TYPE_CRON:
            sched = f"<code>{html.escape(task.cron_expr or '')}</code>"
        else:
            sched = "一次性"
        if task.next_run_at is not None:
            try:
                tz = validate_timezone(task.timezone)
                next_str = (
                    ensure_utc(task.next_run_at).astimezone(tz).strftime("%m-%d %H:%M")
                )
            except ValueError:
                next_str = ensure_utc(task.next_run_at).strftime("%m-%d %H:%M UTC")
        else:
            next_str = "-"
        mode_badge = "💬 提醒" if task.mode == MODE_MESSAGE else "🤖 AI"
        owner_suffix = ""
        if show_owner:
            display = html.escape(
                (owner_names or {}).get(task.user_id, f"User {task.user_id}")
            )
            if task.user_id in quota.PSEUDO_USER_IDS:
                owner_suffix = f" | 创建者: {display}"
            else:
                owner_suffix = (
                    f' | 创建者: <a href="tg://user?id={task.user_id}">{display}</a>'
                )
        lines.append(
            f"{icon} <b>#{task.id} {html.escape(task.title)}</b> ({mode_badge})\n"
            f"   调度: {sched} | 下次: <code>{next_str}</code> | 已跑: {task.run_count}"
            f"{owner_suffix}"
        )
        row: list[InlineKeyboardButton] = []
        if task.status == STATUS_ACTIVE:
            row.append(
                InlineKeyboardButton(
                    f"⏸ 暂停 #{task.id}",
                    callback_data=f"agent_sched:pause:{task.id}",
                )
            )
        elif task.status == STATUS_PAUSED:
            row.append(
                InlineKeyboardButton(
                    f"▶️ 恢复 #{task.id}",
                    callback_data=f"agent_sched:resume:{task.id}",
                )
            )
        row.append(
            InlineKeyboardButton(
                f"🗑 删除 #{task.id}",
                callback_data=f"agent_sched:delete:{task.id}",
            )
        )
        buttons.append(row)

    if hidden_count > 0:
        lines.append(f"\n<i>另有 {hidden_count} 条历史已完成/失败任务已折叠。</i>")

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


@PyrogramClient.on_message(pyrogram.filters.command("schedules"), group=0)
async def schedules_command(
    client: PyrogramClient, message: pyrogram.types.Message
) -> None:
    """List and manage scheduled tasks in this chat (group admins see all group tasks)."""
    if not (app_config.agent and app_config.agent_schedules_enabled):
        return
    user = message.from_user
    chat = message.chat
    if not user or not user.id or not chat or not chat.id:
        return
    if not is_chat_allowed(chat.id):
        return
    is_group = chat.type in GROUP_CHAT_TYPES
    admin_view = is_group and await _is_group_admin(client, chat.id, user.id)
    if admin_view:
        tasks = await database.list_chat_scheduled_tasks(chat.id)
        owner_names = await _resolve_owner_names(tasks)
        text, markup = _render_schedules_panel(
            tasks, show_owner=True, owner_names=owner_names
        )
    else:
        tasks = await database.list_scheduled_tasks(user.id, chat_id=chat.id)
        text, markup = _render_schedules_panel(tasks)
    await message.reply_text(
        text,
        parse_mode=pyrogram.enums.ParseMode.HTML,
        reply_markup=markup,
    )


@PyrogramClient.on_callback_query(
    pyrogram.filters.regex(r"^agent_sched:(pause|resume|delete):(\d+)$"), group=0
)
async def on_schedule_callback(
    client: PyrogramClient, callback_query: pyrogram.types.CallbackQuery
) -> None:
    """Handle Pause / Resume / Delete button clicks on /schedules."""
    if not (app_config.agent and app_config.agent_schedules_enabled):
        return
    caller = callback_query.from_user
    if not caller or not caller.id:
        return
    parts = str(callback_query.data).split(":")
    action, task_id = parts[1], int(parts[2])

    task = await database.get_scheduled_task(task_id)
    msg_chat = callback_query.message.chat if callback_query.message else None
    is_owner = task is not None and task.user_id == caller.id
    is_group_admin = False
    if (
        task is not None
        and task.is_group
        and msg_chat is not None
        and msg_chat.id == task.chat_id
    ):
        is_group_admin = await _is_group_admin(client, task.chat_id, caller.id)

    if task is None or not (is_owner or is_group_admin):
        await callback_query.answer("任务不存在或无权操作。", show_alert=True)
        return

    if action == "pause":
        await database.set_scheduled_task_status(task_id, task.user_id, STATUS_PAUSED)
        notice = f"已暂停任务 #{task_id}"
    elif action == "resume":
        if task.is_group:
            if (
                task.mode == MODE_MESSAGE
                and not app_config.agent_schedule_allow_group_messages
            ):
                await callback_query.answer(
                    "当前群聊已禁用定时提醒，无法恢复。",
                    show_alert=True,
                )
                return
            if task.mode != MODE_MESSAGE and not app_config.agent_schedule_allow_groups:
                await callback_query.answer(
                    "当前群聊已禁用 AI 定时任务，无法恢复。",
                    show_alert=True,
                )
                return
        if task.max_runs is not None and task.run_count >= task.max_runs:
            await callback_query.answer(
                f"任务已达到最大执行次数（{task.run_count}/{task.max_runs}），无法恢复。",
                show_alert=True,
            )
            return
        now = datetime.now(UTC)
        next_run = task.next_run_at
        if task.schedule_type == SCHEDULE_TYPE_CRON and task.cron_expr:
            next_run = compute_next_cron_run(task.cron_expr, task.timezone, after=now)
        elif next_run is None or ensure_utc(next_run) <= now:
            await callback_query.answer(
                "一次性任务时间已过，请在对话中让 AI 重新设置时间。",
                show_alert=True,
            )
            return
        await database.set_scheduled_task_status(
            task_id, task.user_id, STATUS_ACTIVE, next_run_at=next_run
        )
        notice = f"已恢复任务 #{task_id}"
    else:
        await database.delete_scheduled_task(task_id, task.user_id)
        notice = f"已删除任务 #{task_id}"

    await callback_query.answer(notice, show_alert=False)
    if callback_query.message and msg_chat is not None:
        if msg_chat.type in GROUP_CHAT_TYPES and is_group_admin:
            tasks = await database.list_chat_scheduled_tasks(msg_chat.id)
            owner_names = await _resolve_owner_names(tasks)
            text, markup = _render_schedules_panel(
                tasks, show_owner=True, owner_names=owner_names
            )
        else:
            tasks = await database.list_scheduled_tasks(caller.id, chat_id=msg_chat.id)
            text, markup = _render_schedules_panel(tasks)
        try:
            await callback_query.message.edit_text(
                text,
                parse_mode=pyrogram.enums.ParseMode.HTML,
                reply_markup=markup,
            )
        except Exception:
            pass


_tool_registered = False


def register_schedule_tool() -> bool:
    """Attach `manage_scheduled_tasks` onto the conversational agent once."""
    global _tool_registered
    if _tool_registered:
        return True
    if not (app_config.agent and app_config.agent_schedules_enabled):
        return False
    from kmua.plugins.agent import agent as agent_module
    from kmua.plugins.agent.tools import manage_scheduled_tasks, prepare_schedule_tools

    if agent_module.agent is None:
        return False
    agent_module.agent.tool(prepare=prepare_schedule_tools)(manage_scheduled_tasks)
    _tool_registered = True
    logger.debug("schedule: registered manage_scheduled_tasks tool on main agent")
    return True


__all__ = [
    "register_schedule_tool",
    "NO_NOTIFY_TOKEN",
    "build_scheduled_prompt",
    "execute_scheduled_task",
    "is_silent_output",
    "poll_scheduled_tasks",
]
