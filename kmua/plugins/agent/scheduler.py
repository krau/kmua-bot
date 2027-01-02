"""Background executor and Telegram UI for Agent scheduled tasks.

Executes `mode="agent"` tasks through the real conversational message pipeline
(`kmua.plugins.agent.agent` + `runner.run_agent`) with read-only conversation
history, full toolset (minus `manage_scheduled_tasks` and `ask_user`), per-chat
and per-conversation locking, and crash-safe claim-before-run scheduling.
"""

from __future__ import annotations

import asyncio
import html
import types
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pyrogram
import pyrogram.enums
import pyrogram.errors
from pydantic_ai import ModelMessage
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
from kmua.plugins.agent.history import load_conversation_history
from kmua.plugins.agent.styling import convert_md_chunks
from kmua.plugins.agent.whitelist import is_chat_allowed

_MAX_TERMINAL_TASKS_SHOWN = 5
_MAX_CHAT_SCHEDULE_LOCKS = 512

_PERMANENT_SEND_ERRORS = (
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChannelPrivate,
    pyrogram.errors.UserIsBlocked,
    pyrogram.errors.PeerIdInvalid,
)

_inflight_task_ids: set[int] = set()
_chat_schedule_locks: dict[int, asyncio.Lock] = {}
_concurrency_sem: asyncio.Semaphore | None = None
_concurrency_limit: int = 0


def _get_concurrency_semaphore() -> asyncio.Semaphore:
    global _concurrency_sem, _concurrency_limit
    limit = app_config.agent_schedule_concurrency
    if _concurrency_sem is None or _concurrency_limit != limit:
        _concurrency_sem = asyncio.Semaphore(limit)
        _concurrency_limit = limit
    return _concurrency_sem


def _get_chat_schedule_lock(chat_id: int) -> asyncio.Lock:
    """Per-chat serialization lock so two scheduled tasks never interleave in one chat."""
    lock = _chat_schedule_locks.get(chat_id)
    if lock is None:
        if len(_chat_schedule_locks) >= _MAX_CHAT_SCHEDULE_LOCKS:
            for existing_chat_id, existing in list(_chat_schedule_locks.items()):
                if not existing.locked():
                    del _chat_schedule_locks[existing_chat_id]
        lock = asyncio.Lock()
        _chat_schedule_locks[chat_id] = lock
    return lock


def _is_forum_chat(chat: Any) -> bool:
    """Return True only when `chat` is a Telegram forum supergroup."""
    if chat is None:
        return False
    return bool(
        getattr(chat, "type", None) == pyrogram.enums.ChatType.FORUM
        or getattr(chat, "is_forum", False)
    )


def _normalize_forum_thread_id(thread_id: int | None, chat: Any) -> int | None:
    """Keep `thread_id` only for non-General topics (> 1) in a forum chat.

    Kurigram converts `message_thread_id` into `InputReplyToMessage(reply_to_msg_id=...)`,
    so passing a thread id in a non-forum chat (or General topic id 1) would turn
    a scheduled broadcast into an unexpected reply to another message.
    """
    if not _is_forum_chat(chat):
        return None
    if isinstance(thread_id, int) and thread_id > 1:
        return thread_id
    return None


async def _resolve_send_thread_id(
    client: PyrogramClient, chat_id: int, thread_id: int | None
) -> int | None:
    """Best-effort check that a stored `thread_id` still targets a forum topic."""
    if not isinstance(thread_id, int) or thread_id <= 1:
        return None
    try:
        chat = await client.get_chat(chat_id)
    except Exception:
        return thread_id
    return _normalize_forum_thread_id(thread_id, chat)


def _build_trigger_message(
    *,
    client: PyrogramClient,
    chat: tg_types.Chat,
    user: tg_types.User,
    text: str,
    thread_id: int | None = None,
    is_pseudo_user: bool = False,
) -> tg_types.Message:
    """Build a synthetic Pyrogram `Message(id=0)` for headless scheduled runs.

    There is no triggering user message to reply to, so `id` is 0 and
    `reply_text` sends a fresh message into `chat` (dropping `quote`,
    `reply_parameters`, and `ephemeral_message_parameters`) while tracking
    permanent Telegram delivery errors for auto-pause handling.
    """
    effective_thread = _normalize_forum_thread_id(thread_id, chat)
    message = tg_types.Message(
        id=0,
        chat=chat,
        from_user=None if is_pseudo_user else user,
        sender_chat=chat if is_pseudo_user else None,
        text=text,
        date=datetime.now(UTC),
        message_thread_id=effective_thread,
    )
    message._client = client
    setattr(message, "_schedule_unreachable", False)

    async def _reply_text(self: tg_types.Message, text: str, **kwargs: Any) -> Any:
        send_kwargs = dict(kwargs)
        send_kwargs.pop("quote", None)
        send_kwargs.pop("reply_parameters", None)
        send_kwargs.pop("ephemeral_message_parameters", None)
        thread = _normalize_forum_thread_id(
            send_kwargs.pop("message_thread_id", self.message_thread_id), chat
        )
        if thread is not None:
            send_kwargs["message_thread_id"] = thread
        try:
            sent = await client.send_message(chat.id, text, **send_kwargs)
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            sent = await client.send_message(chat.id, text, **send_kwargs)
        except _PERMANENT_SEND_ERRORS:
            setattr(self, "_schedule_unreachable", True)
            raise
        sent_id = getattr(sent, "id", None)
        if isinstance(sent_id, int) and sent_id > 0 and chat.id is not None and chat.id < 0:
            await common.tgmethod.record_chat_latest_message_id(chat.id, sent_id)
        return sent

    message.reply_text = types.MethodType(_reply_text, message)  # type: ignore[method-assign]
    return message


def _get_runtime_pipeline() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Return `(client, agent, model, multimodal_model, powermemory, run_registered)`."""
    from kmua.bot.client import client
    from kmua.plugins.agent import agent as agent_module

    return (
        client,
        agent_module.agent,
        agent_module.model,
        agent_module.multimodal_model,
        agent_module.powermemory,
        agent_module._run_registered,
    )


def build_scheduled_prompt(task: AgentScheduledTask, now: datetime) -> str:
    """Build the self-contained prompt fed to the main agent for a scheduled trigger."""
    try:
        tz = validate_timezone(task.timezone)
        local_now = ensure_utc(now).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        local_now = ensure_utc(now).isoformat()
    prev_section = ""
    prev_output = (getattr(task, "last_output", None) or "").strip()
    if prev_output:
        last_output_at = getattr(task, "last_output_at", None)
        if last_output_at is not None:
            try:
                tz = validate_timezone(task.timezone)
                prev_time = (
                    ensure_utc(last_output_at)
                    .astimezone(tz)
                    .strftime("%Y-%m-%d %H:%M %Z")
                )
            except ValueError:
                prev_time = ensure_utc(last_output_at).isoformat()
            prev_header = f"上次执行输出 ({prev_time}，仅供延续上下文与避免重复参考):"
        else:
            prev_header = "上次执行输出 (仅供延续上下文与避免重复参考):"
        prev_section = (
            f"\n\n{prev_header}\n"
            f"<previous_output>\n{prev_output}\n</previous_output>"
        )
    return (
        f"[定时任务触发]\n"
        f"- 任务标题: {task.title}\n"
        f"- 当前触发时间: {local_now}\n"
        f"- 调度类型: {task.schedule_type}"
        + (f" ({task.cron_expr})" if task.cron_expr else "")
        + "\n\n"
        f"任务指令:\n{task.prompt}"
        + prev_section
        + "\n\n"
        "要求:\n"
        "1. 直接完成任务并给出清晰、简洁的结果，不需要寒暄或复述任务元数据。\n"
        "2. 如果任务指令明确要求仅在满足某条件时通知且当前不满足条件，请直接调用 `EndTurn` 结束本轮，不要输出任何消息。\n"
        "3. 本次为后台定时触发，没有实时对话上下文；需要背景事实、成员信息或历史记录时，先主动调用可用工具（如群记忆、聊天记录、工作区文件等）查询，不要凭空猜测或向用户追问。\n"
        "4. 禁止在调用工具前输出“我先查一下”“正在翻记录”等过程播报；先静默完成所有查询，最后直接给出最终内容（或用 `tg` 工具发送）。"
    )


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


async def _is_group_admin(
    client: PyrogramClient, chat_id: int, user_id: int
) -> bool:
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


async def _resolve_task_lang(task: AgentScheduledTask) -> str:
    """Best-effort locale lookup for scheduled runs."""
    try:
        if task.is_group:
            cfg = await database.get_chat_config(task.chat_id)
        else:
            cfg = await database.get_user_config(task.user_id)
        if cfg is not None and getattr(cfg, "lang", None):
            return cfg.lang
    except Exception:
        pass
    return "zh"


async def _deliver_scheduled_output(
    chat_id: int,
    text: str,
    *,
    title: str,
    thread_id: int | None = None,
    creator_label: str | None = None,
) -> bool:
    """Send static reminder output to Telegram; returns False on permanent unreachability."""
    from kmua.bot.client import client

    body = text.strip()
    if body == title.strip():
        full_md = f"⏰ {body}"
    else:
        full_md = f"⏰ **{title}**\n\n{body}"
    if creator_label:
        full_md += f"\n\n_由 {creator_label} 设定_"
    kwargs: dict[str, Any] = {}
    effective_thread = await _resolve_send_thread_id(client, chat_id, thread_id)
    if effective_thread is not None:
        kwargs["message_thread_id"] = effective_thread

    for plain, entities in convert_md_chunks(full_md):
        sent: Any = None
        try:
            sent = await client.send_message(chat_id, plain, entities=entities, **kwargs)
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            sent = await client.send_message(chat_id, plain, entities=entities, **kwargs)
        except _PERMANENT_SEND_ERRORS:
            return False
        except Exception as e:
            logger.warning(
                f"schedule: styled send failed for chat {chat_id}: "
                f"{e.__class__.__name__}: {e}; falling back to plain text"
            )
            sent = await client.send_message(chat_id, plain, **kwargs)
        sent_id = getattr(sent, "id", None)
        if isinstance(sent_id, int) and sent_id > 0 and chat_id < 0:
            await common.tgmethod.record_chat_latest_message_id(chat_id, sent_id)
    return True


async def _notify_paused(
    chat_id: int, title: str, reason: str, *, thread_id: int | None = None
) -> None:
    """Best-effort notice when a task is automatically paused (e.g. quota exhausted)."""
    from kmua.bot.client import client

    kwargs: dict[str, Any] = {"parse_mode": pyrogram.enums.ParseMode.HTML}
    effective_thread = await _resolve_send_thread_id(client, chat_id, thread_id)
    if effective_thread is not None:
        kwargs["message_thread_id"] = effective_thread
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


async def _handle_quota_exhausted(
    task: AgentScheduledTask,
    ran_at: datetime,
    *,
    claimed_next_run: datetime | None = None,
    was_claimed: bool = False,
) -> None:
    """Pause one-shot tasks on quota exhaustion; skip cron slots up to max_failures."""
    if task.schedule_type == SCHEDULE_TYPE_CRON and task.cron_expr:
        next_slot = (
            claimed_next_run
            if was_claimed
            else compute_next_cron_run(task.cron_expr, task.timezone, after=ran_at)
        )
        updated = await database.record_scheduled_task_failure(
            task.id,
            error="quota_exhausted",
            max_failures=app_config.agent_schedule_max_failures,
            next_run_at=next_slot,
        )
        if updated is not None and updated.status == STATUS_PAUSED:
            await _notify_paused(
                task.chat_id,
                task.title,
                f"连续 {updated.fail_count} 次因 AI 额度用尽未能执行，补充额度后可使用 /schedules 恢复。",
                thread_id=task.thread_id,
            )
        else:
            logger.info(
                f"schedule: skipped cron task #{task.id} ({task.title!r}) due to "
                f"quota_exhausted (fail_count={getattr(updated, 'fail_count', '?')}, "
                f"next_run_at={next_slot})"
            )
        return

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


async def _claim_for_execution(
    task: AgentScheduledTask, ran_at: datetime
) -> AgentScheduledTask | None:
    """Atomically advance `next_run_at` before running so a crash never replays."""
    if task.next_run_at is None:
        return None
    next_run = _next_cron_after(task, ran_at)
    completed = task.schedule_type == SCHEDULE_TYPE_ONCE or next_run is None
    return await database.claim_scheduled_task(
        task.id,
        expected_next_run_at=task.next_run_at,
        ran_at=ran_at,
        next_run_at=next_run,
        completed=completed,
    )


async def execute_scheduled_task(
    task: AgentScheduledTask, *, now: datetime | None = None
) -> None:
    """Run one due scheduled task under per-chat/session locks and claim-before-run."""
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

    chat_lock = _get_chat_schedule_lock(task.chat_id)

    if task.mode == MODE_MESSAGE:
        creator_label = (
            await _format_creator_attribution(task.user_id) if task.is_group else None
        )
        async with chat_lock:
            claimed = await _claim_for_execution(task, ran_at)
            if claimed is None:
                logger.debug(
                    f"schedule: message task #{task.id} already claimed or modified; skipping"
                )
                return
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
                await database.clear_scheduled_task_error(task.id)
                logger.info(
                    f"schedule: sent static reminder #{task.id} ({task.title!r}) "
                    f"for user {task.user_id}"
                )
            except Exception as e:
                logger.warning(
                    f"schedule: message task #{task.id} failed: {e.__class__.__name__}: {e}"
                )
                await database.record_scheduled_task_failure(
                    task.id,
                    error=f"{e.__class__.__name__}: {e}",
                    max_failures=app_config.agent_schedule_max_failures,
                    next_run_at=claimed.next_run_at,
                )
        return

    subject = quota.Subject(
        user_id=None if task.user_id in quota.PSEUDO_USER_IDS else task.user_id,
        chat_id=task.chat_id,
        in_group=task.is_group,
    )
    if not await quota.can_start(subject):
        await _handle_quota_exhausted(task, ran_at, was_claimed=False)
        return

    # Lock order: per-chat schedule lock -> per-(chat, user) conversation lock ->
    # global concurrency semaphore. Acquiring session locks before the global
    # semaphore prevents multiple tasks in one chat from starving other chats.
    conv_lock = state.get_conversation_lock(task.chat_id, task.user_id)
    sem = _get_concurrency_semaphore()
    async with chat_lock:
        async with conv_lock:
            with state.scheduled_run_scope(task.chat_id, task.user_id):
                async with sem:
                    if not await quota.can_start(subject):
                        await _handle_quota_exhausted(task, ran_at, was_claimed=False)
                        return
                    claimed = await _claim_for_execution(task, ran_at)
                    if claimed is None:
                        logger.debug(
                            f"schedule: agent task #{task.id} already claimed or modified; skipping"
                        )
                        return

                    (
                        client,
                        main_agent,
                        main_model,
                        mm_model,
                        powermemory,
                        run_registered,
                    ) = _get_runtime_pipeline()
                    if main_agent is None or main_model is None:
                        await database.record_scheduled_task_failure(
                            task.id,
                            error="agent_not_initialized",
                            max_failures=app_config.agent_schedule_max_failures,
                            next_run_at=claimed.next_run_at,
                        )
                        return

                    from kmua.plugins.agent import prompt as prompt_module

                    try:
                        chat = await client.get_chat(task.chat_id)
                        is_group_chat = chat.type in GROUP_CHAT_TYPES
                        creator_label = (
                            await _format_creator_attribution(task.user_id)
                            if is_group_chat
                            else None
                        )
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
                            user_data = SimpleNamespace(
                                id=task.user_id,
                                full_name=str(task.user_id),
                                username=None,
                                user_config=None,
                            )

                        prompt_text = build_scheduled_prompt(task, ran_at)
                        effective_thread_id = _normalize_forum_thread_id(
                            task.thread_id, chat
                        )
                        trigger_msg = _build_trigger_message(
                            client=client,
                            chat=chat,
                            user=user,
                            text=prompt_text,
                            thread_id=effective_thread_id,
                            is_pseudo_user=task.user_id in quota.PSEUDO_USER_IDS,
                        )
                        # Group and recurring cron tasks run stateless so the
                        # creator's unrelated personal chat history or profile
                        # never pollutes the scheduled prompt or inflates tokens.
                        inherit_conversation_context = (
                            not is_group_chat
                            and task.schedule_type == SCHEDULE_TYPE_ONCE
                        )
                        history: list[ModelMessage] = (
                            await load_conversation_history(
                                task.chat_id, task.user_id, persist_pruned=False
                            )
                            if inherit_conversation_context
                            else []
                        )
                        instructions = (
                            app_config.agent_group_prompt
                            if is_group_chat and app_config.agent_group_prompt
                            else app_config.agent_prompt
                        )
                        prompt_override = await runner.get_chat_prompt_override(
                            task.chat_id
                        )
                        if prompt_override:
                            instructions = prompt_override
                        lang = await _resolve_task_lang(task)

                        ctx_info = (
                            None
                            if is_group_chat
                            else await prompt_module.build_ctx_info(
                                message=trigger_msg,
                                user=user,
                                user_data=user_data,
                                history=history,
                                is_group_chat=is_group_chat,
                            )
                        )
                        coverage = (
                            await common.memttlcache.get(
                                state.prompt_coverage_key(task.chat_id, task.user_id)
                            )
                            if inherit_conversation_context
                            else None
                        )
                        user_prompt, _, _ = await prompt_module.get_input_prompt(
                            client,
                            trigger_msg,
                            include_nearby=0,
                            ctx=ctx_info,
                            coverage=coverage,
                        )

                        deps = datatype.ContextDeps(
                            user_id=task.user_id,
                            chat_id=task.chat_id,
                            message=trigger_msg,
                            client=client,
                            instructions=instructions or "",
                            powermemory=powermemory,
                            history=history,
                            is_scheduled_run=True,
                        )
                        output_footer = (
                            f"_由 {creator_label} 设定_" if creator_label else None
                        )
                        delivered_text = await run_registered(
                            task.chat_id,
                            task.user_id,
                            runner.run_agent(
                                agi=main_agent,
                                client=client,
                                message=trigger_msg,
                                user_id=task.user_id,
                                chat_id=task.chat_id,
                                user_prompt=user_prompt,
                                history=history,
                                deps=deps,
                                multimodal_model=mm_model,
                                model=main_model,
                                lang=lang,
                                subject=subject,
                                trace_kind="scheduled_task",
                                coverage_meta=None,
                                persist_history=False,
                                timeout=app_config.agent_schedule_timeout,
                                raise_on_error=True,
                                output_footer_md=output_footer,
                            ),
                        )
                        if getattr(trigger_msg, "_schedule_unreachable", False):
                            await database.record_scheduled_task_failure(
                                task.id,
                                error="chat_unreachable",
                                max_failures=1,
                                next_run_at=None,
                                force_status=STATUS_PAUSED,
                            )
                            logger.info(
                                f"schedule: task #{task.id} paused because chat "
                                f"{task.chat_id} is unreachable"
                            )
                            return
                        await database.clear_scheduled_task_error(task.id)
                        if isinstance(delivered_text, str) and delivered_text.strip():
                            await database.record_scheduled_task_output(
                                task.id,
                                output=delivered_text,
                                output_at=ran_at,
                            )
                        logger.info(
                            f"schedule: executed task #{task.id} ({task.title!r}) "
                            f"for user {task.user_id}"
                        )
                    except runner.QuotaExhaustedError:
                        await _handle_quota_exhausted(
                            task,
                            ran_at,
                            claimed_next_run=claimed.next_run_at,
                            was_claimed=True,
                        )
                    except _PERMANENT_SEND_ERRORS:
                        await database.record_scheduled_task_failure(
                            task.id,
                            error="chat_unreachable",
                            max_failures=1,
                            next_run_at=None,
                            force_status=STATUS_PAUSED,
                        )
                        logger.info(
                            f"schedule: task #{task.id} paused because chat "
                            f"{task.chat_id} is unreachable"
                        )
                    except Exception as e:
                        logger.warning(
                            f"schedule: task #{task.id} failed: {e.__class__.__name__}: {e}"
                        )
                        updated = await database.record_scheduled_task_failure(
                            task.id,
                            error=f"{e.__class__.__name__}: {e}",
                            max_failures=app_config.agent_schedule_max_failures,
                            next_run_at=claimed.next_run_at,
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

    now = datetime.now(UTC)
    due_tasks = await database.get_due_scheduled_tasks(now, limit=20)
    if not due_tasks:
        return

    to_run: list[AgentScheduledTask] = []
    for task in due_tasks:
        if task.id in _inflight_task_ids:
            continue
        _inflight_task_ids.add(task.id)
        to_run.append(task)

    if not to_run:
        return

    async def _run_and_release(t: AgentScheduledTask) -> None:
        try:
            await execute_scheduled_task(t, now=now)
        finally:
            _inflight_task_ids.discard(t.id)

    for t in to_run:
        common.spawn(_run_and_release(t), name=f"agent-schedule-{t.id}")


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
    for idx, task in enumerate(visible_tasks, start=1):
        icon = status_icon.get(task.status, "•")
        if task.schedule_type == SCHEDULE_TYPE_CRON:
            sched = f"<code>{html.escape(task.cron_expr or '')}</code>"
        else:
            sched = "一次性"
        if task.next_run_at is not None:
            try:
                tz = validate_timezone(task.timezone)
                next_str = (
                    ensure_utc(task.next_run_at)
                    .astimezone(tz)
                    .strftime("%m-%d %H:%M")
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
            f"{icon} <b>#{idx} {html.escape(task.title)}</b> ({mode_badge})\n"
            f"   调度: {sched} | 下次: <code>{next_str}</code> | 已跑: {task.run_count}"
            f"{owner_suffix}"
        )
        row: list[InlineKeyboardButton] = []
        if task.status == STATUS_ACTIVE:
            row.append(
                InlineKeyboardButton(
                    f"⏸ 暂停 #{idx}",
                    callback_data=f"agent_sched:pause:{task.id}",
                )
            )
        elif task.status == STATUS_PAUSED:
            row.append(
                InlineKeyboardButton(
                    f"▶️ 恢复 #{idx}",
                    callback_data=f"agent_sched:resume:{task.id}",
                )
            )
        row.append(
            InlineKeyboardButton(
                f"🗑 删除 #{idx}",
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
        await database.set_scheduled_task_status(
            task_id, task.user_id, STATUS_PAUSED
        )
        notice = f"已暂停「{task.title}」"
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
        notice = f"已恢复「{task.title}」"
    else:
        await database.delete_scheduled_task(task_id, task.user_id)
        notice = f"已删除「{task.title}」"

    await callback_query.answer(notice, show_alert=False)
    if callback_query.message and msg_chat is not None:
        if msg_chat.type in GROUP_CHAT_TYPES and is_group_admin:
            tasks = await database.list_chat_scheduled_tasks(msg_chat.id)
            owner_names = await _resolve_owner_names(tasks)
            text, markup = _render_schedules_panel(
                tasks, show_owner=True, owner_names=owner_names
            )
        else:
            tasks = await database.list_scheduled_tasks(
                caller.id, chat_id=msg_chat.id
            )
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
    "build_scheduled_prompt",
    "execute_scheduled_task",
    "poll_scheduled_tasks",
]
