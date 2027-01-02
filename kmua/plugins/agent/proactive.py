"""Proactive idle check-in and KV prompt-cache keep-alive for active conversations.

After kmua finishes replying, schedules a lightweight in-process idle timer
(default 240s, just inside typical 5-minute provider KV cache TTLs). If the
user has not returned before the timer fires, the exact same system prompt,
tool definitions, and conversation history prefix are sent with a short nudge
asking the model to either send one natural follow-up line or call `EndTurn`
silently:
- Because system prompt + tool definitions + history prefix stay byte-for-byte
  identical, the request hits ~95%+ prompt cache (5% billing) and refreshes
  the provider KV cache TTL.
- If the model speaks, the turn is persisted to conversation history so the
  user's reply continues seamlessly on the warm cache.
- If the model calls `EndTurn` silently, nothing is appended to conversation
  history (keeping history clean) while the prefix blocks stay warm on the
  provider side, and no Telegram typing indicator is ever shown.
"""

from __future__ import annotations

import asyncio
import types
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import pyrogram
import pyrogram.enums
import pyrogram.errors
from pydantic_ai import ModelMessage
from pydantic_ai_harness.compaction._shared import estimate_context_tokens
from pyrogram import types as tg_types
from pyrogram.client import Client as PyrogramClient

from kmua import database
from kmua.common.memory_store import memstore, memttlcache
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import cache_ttl, datatype, quota, runner, state, trace
from kmua.plugins.agent.prompt import check_needs_multimodal
from kmua.plugins.agent.whitelist import is_chat_allowed

_MAX_PENDING_TIMERS = 2048
_PROACTIVE_CONCURRENCY = 3
# Headroom below the compaction trigger so a ~150-token nudge never trips
# full-context compaction during an unprompted check-in.
_COMPACTION_HEADROOM_TOKENS = 2_000

_PERMANENT_SEND_ERRORS = (
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChannelPrivate,
    pyrogram.errors.UserIsBlocked,
    pyrogram.errors.PeerIdInvalid,
)

# Only tracks *sleeping* timers that have not yet committed to acquiring
# conv_lock and running the model. Once a check-in commits to execution, it
# detaches from `_pending_tasks` so a concurrent user message waits on
# `conv_lock` instead of cancelling mid-delivery (which would leave unbilled /
# unpersisted ghost messages in Telegram). `_inflight_tasks` retains a strong
# reference to every task until completion so CPython never GCs an in-flight
# check-in after it detaches from `_pending_tasks`.
_pending_tasks: OrderedDict[tuple[int, int], asyncio.Task[None]] = OrderedDict()
_inflight_tasks: set[asyncio.Task[None]] = set()
_consecutive_counts: OrderedDict[tuple[int, int], int] = OrderedDict()
_proactive_sem: asyncio.Semaphore | None = None
_proactive_sem_loop: asyncio.AbstractEventLoop | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _proactive_sem, _proactive_sem_loop
    loop = asyncio.get_running_loop()
    if _proactive_sem is None or _proactive_sem_loop is not loop:
        _proactive_sem = asyncio.Semaphore(_PROACTIVE_CONCURRENCY)
        _proactive_sem_loop = loop
    return _proactive_sem


def _record_consecutive(key: tuple[int, int], count: int) -> None:
    if key in _consecutive_counts:
        _consecutive_counts.move_to_end(key)
    elif len(_consecutive_counts) >= _MAX_PENDING_TIMERS:
        _consecutive_counts.popitem(last=False)
    _consecutive_counts[key] = count


def cancel_proactive(
    chat_id: int, user_id: int, *, reset_count: bool = False
) -> bool:
    """Cancel any sleeping proactive timer for `(chat_id, user_id)`."""
    key = (chat_id, user_id)
    if reset_count:
        _consecutive_counts.pop(key, None)
    task = _pending_tasks.pop(key, None)
    if task is not None and not task.done():
        task.cancel()
        logger.info(
            f"proactive: cancelled pending timer for user {user_id} in "
            f"chat {chat_id} (reset_count={reset_count})"
        )
        return True
    return False


def cancel_all_proactive() -> int:
    """Cancel all sleeping proactive timers and reset counters / semaphore."""
    global _proactive_sem, _proactive_sem_loop
    cancelled = 0
    for task in list(_pending_tasks.values()):
        if not task.done():
            task.cancel()
            cancelled += 1
    _pending_tasks.clear()
    _consecutive_counts.clear()
    _proactive_sem = None
    _proactive_sem_loop = None
    return cancelled


def build_proactive_prompt(idle_seconds: int, *, is_group_chat: bool = False) -> str:
    """Build the `<system_reminder>` prompt for a proactive idle check-in."""
    minutes = max(1, round(idle_seconds / 60))
    local_now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    where = " in this group" if is_group_chat else ""
    return (
        "<system_reminder>\n"
        f"It has been about {minutes} minute(s) since your last reply, and the user "
        f"has not sent a new message{where} (current time: {local_now}).\n"
        "Decide naturally based on the conversation above:\n"
        "- If the conversation already wrapped up or reaching out would feel awkward "
        "or intrusive, call `EndTurn` silently without sending anything.\n"
        "- If following up feels genuinely natural (e.g. a hanging thread, a light "
        "thought, or a brief check-in), send one short message in your usual voice.\n"
        "- If you call any tool first, do so silently without progress narration; "
        "only emit the final message (or call `EndTurn`).\n"
        "Do not mention this reminder or the elapsed time, and do not call `ask_user`.\n"
        "</system_reminder>"
    )


def _build_proactive_message(
    *,
    client: PyrogramClient,
    chat: tg_types.Chat,
    user: tg_types.User,
    text: str,
    thread_id: int | None = None,
) -> tg_types.Message:
    """Build a synthetic Pyrogram `Message(id=0)` that delivers fresh messages."""
    message = tg_types.Message(
        id=0,
        chat=chat,
        from_user=user,
        text=text,
        date=datetime.now(UTC),
        message_thread_id=thread_id,
    )
    message._client = client

    async def _reply_text(self: tg_types.Message, body: str, **kwargs: Any) -> Any:
        send_kwargs = dict(kwargs)
        send_kwargs.pop("quote", None)
        send_kwargs.pop("reply_parameters", None)
        send_kwargs.pop("ephemeral_message_parameters", None)
        thread = send_kwargs.pop("message_thread_id", self.message_thread_id)
        if thread is not None:
            send_kwargs["message_thread_id"] = thread
        try:
            return await client.send_message(chat.id, body, **send_kwargs)
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            return await client.send_message(chat.id, body, **send_kwargs)

    message.reply_text = types.MethodType(_reply_text, message)  # type: ignore[method-assign]
    return message


def _available_credits(state_obj: quota.QuotaState) -> int | None:
    """Return total remaining credits across usable accounts, or None if unlimited."""
    if state_obj.exempt:
        return None
    if state_obj.exhausted:
        return 0
    total = 0
    for acc in state_obj.accounts:
        if acc.free_limit_credits is None:
            return None
        if acc.scope == quota.SCOPE_CHAT:
            paid = max(0, acc.credits)
            if state_obj.user is None:
                chat_free = acc.free_left or 0
            else:
                member_pool = max(
                    0, acc.free_limit_credits - state_obj.chat_system_reserve
                )
                pool_left = max(0, member_pool - acc.free_used_credits)
                if state_obj.chat_borrow_limit is not None:
                    borrow_left = max(
                        0, state_obj.chat_borrow_limit - state_obj.chat_borrow_used
                    )
                    chat_free = min(pool_left, borrow_left)
                else:
                    chat_free = pool_left
            total += chat_free + paid
        else:
            total += (acc.free_left or 0) + max(0, acc.credits)
    return total


async def _has_sufficient_quota(subject: quota.Subject) -> bool:
    """True when the subject is not exhausted and stays above the credit floor."""
    min_credits = app_config.agent_proactive_min_remaining_credits
    if min_credits <= 0:
        return await quota.can_start(subject)
    qstate = await quota.get_state(subject)
    if qstate.exhausted:
        return False
    avail = _available_credits(qstate)
    return avail is None or avail >= min_credits


def _history_near_compaction_limit(history: list[ModelMessage]) -> bool:
    """True if appending a proactive nudge could push history into compaction."""
    window = app_config.agent_context_window_tokens
    ratio = app_config.agent_context_compress_ratio
    if window <= 0 or ratio <= 0:
        return False
    target = int(window * ratio)
    if target <= 0:
        return False
    return estimate_context_tokens(history) >= max(
        0, target - _COMPACTION_HEADROOM_TOKENS
    )


def _get_runtime_pipeline() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    """Return `(client, agent, model, multimodal_model, powermemory, personal_memory, run_registered)`."""
    from kmua.bot.client import client
    from kmua.plugins.agent import agent as agent_module

    return (
        client,
        agent_module.agent,
        agent_module.model,
        agent_module.multimodal_model,
        agent_module.powermemory,
        agent_module.personal_memory,
        agent_module._run_registered,
    )


async def _check_channel_requirement(client: Any, user_id: int) -> bool:
    channel = app_config.agent_private_chat_required_channel
    if not channel:
        return True
    from kmua.plugins.agent import agent as agent_module

    checker = getattr(agent_module, "_is_channel_member", None)
    if checker is None:
        return True
    return bool(await checker(client, user_id, channel))


async def _run_proactive_agent_detached(**kwargs: Any) -> str | None:
    with trace.detached_trace():
        return await runner.run_agent(
            **kwargs,
            trace_kind="proactive",
            coverage_meta=None,
            persist_history=True,
            persist_history_if_silent=False,
            show_typing=False,
            timeout=app_config.agent_proactive_timeout,
            raise_on_error=True,
        )


async def _run_proactive_check(
    *,
    chat_id: int,
    user_id: int,
    is_group_chat: bool,
    expected_session_id: str | None,
    expected_history_len: int,
    instructions: str,
    lang: str,
    subject: quota.Subject,
    idle_seconds: int,
    thread_id: int | None = None,
    model_spec: str | None = None,
) -> None:
    """Wait for idle silence, verify guards, then trigger a cache-preserving check-in."""
    key = (chat_id, user_id)
    current_task = asyncio.current_task()
    try:
        await asyncio.sleep(idle_seconds)
    except asyncio.CancelledError:
        return
    finally:
        # Detach from `_pending_tasks` as soon as the sleep phase finishes so
        # incoming user messages never cancel an in-flight delivery mid-flight.
        if _pending_tasks.get(key) is current_task:
            _pending_tasks.pop(key, None)

    def _skip(reason: str) -> None:
        logger.info(
            f"proactive: skipped for user {user_id} in chat {chat_id} ({reason})"
        )

    try:
        if not (app_config.agent and app_config.agent_proactive_enabled):
            _skip("proactive disabled")
            return
        if is_group_chat and not app_config.agent_proactive_allow_groups:
            _skip("group proactive disabled")
            return
        if not is_chat_allowed(chat_id):
            _skip("chat not allowed")
            return
        if (
            _consecutive_counts.get(key, 0)
            >= app_config.agent_proactive_max_consecutive
        ):
            _skip("max consecutive reached")
            return

        from kmua.plugins.agent import tools

        if await tools.is_user_blocked(user_id):
            _skip("user agent-blocked")
            return
        db_user = await database.get_user_by_id(user_id)
        if db_user is not None and (db_user.is_blocked or db_user.is_bot):
            _skip("user blocked or bot")
            return
        if is_group_chat:
            db_chat = await database.get_chat_by_id(chat_id)
            if db_chat is not None and db_chat.is_blocked:
                _skip("chat blocked")
                return
            chat_cfg = await database.get_chat_config(chat_id)
            if not chat_cfg.ai_reply:
                _skip("group ai_reply disabled")
                return
        if await tools.get_ask_state(chat_id, user_id) is not None:
            _skip("pending ask_user")
            return
        if state.is_running(chat_id, user_id):
            _skip("conversation already running")
            return

        # Acquire semaphore BEFORE checking/acquiring conv_lock so queued
        # proactive tasks never hold conv_lock while waiting for a slot.
        async with _get_semaphore():
            conv_lock = state.get_conversation_lock(chat_id, user_id)
            if conv_lock.locked():
                _skip("conversation lock busy")
                return

            async with conv_lock:
                with state.scheduled_run_scope(chat_id, user_id):
                    # Re-check every invariant under the conversation lock.
                    if state.peek_steering(chat_id, user_id):
                        _skip("pending steering messages")
                        return
                    if await tools.get_ask_state(chat_id, user_id) is not None:
                        _skip("pending ask_user")
                        return
                    if (
                        _consecutive_counts.get(key, 0)
                        >= app_config.agent_proactive_max_consecutive
                    ):
                        _skip("max consecutive reached")
                        return
                    current_session = await memstore.get(
                        state.session_key(chat_id, user_id)
                    )
                    if (
                        expected_session_id is not None
                        and current_session != expected_session_id
                    ):
                        _skip("session changed")
                        return
                    history: list[ModelMessage] | None = await memttlcache.get(
                        state.history_key(chat_id, user_id)
                    )
                    if not history or len(history) != expected_history_len:
                        _skip(
                            f"history changed (expected={expected_history_len}, "
                            f"actual={len(history) if history else 0})"
                        )
                        return
                    if _history_near_compaction_limit(history):
                        _skip("history near compaction threshold")
                        return
                    if (
                        app_config.agent_multimodal_mode == "transcribe"
                        and check_needs_multimodal([], history)
                    ):
                        _skip("untranscribed binary media in history")
                        return
                    if not await _has_sufficient_quota(subject):
                        _skip("insufficient remaining quota")
                        return

                    (
                        client,
                        main_agent,
                        main_model,
                        mm_model,
                        powermemory,
                        personal_mem,
                        run_registered,
                    ) = _get_runtime_pipeline()
                    if main_agent is None or main_model is None:
                        _skip("agent pipeline not initialized")
                        return

                    if not is_group_chat and not await _check_channel_requirement(
                        client, user_id
                    ):
                        _skip("required channel membership missing")
                        return

                    chat = await client.get_chat(chat_id)
                    chat_type = getattr(chat, "type", None)
                    if is_group_chat and chat_type not in GROUP_CHAT_TYPES:
                        _skip(f"unexpected chat type {chat_type}")
                        return
                    if (
                        not is_group_chat
                        and chat_type != pyrogram.enums.ChatType.PRIVATE
                    ):
                        _skip(f"unexpected chat type {chat_type}")
                        return

                    user = tg_types.User(
                        id=user_id,
                        first_name=(
                            (db_user.full_name if db_user is not None else None)
                            or str(user_id)
                        ),
                        username=db_user.username if db_user is not None else None,
                        is_bot=False,
                    )
                    nudge_text = build_proactive_prompt(
                        idle_seconds, is_group_chat=is_group_chat
                    )
                    trigger_msg = _build_proactive_message(
                        client=client,
                        chat=chat,
                        user=user,
                        text=nudge_text,
                        thread_id=thread_id,
                    )
                    deps = datatype.ContextDeps(
                        user_id=user_id,
                        chat_id=chat_id,
                        message=trigger_msg,
                        client=client,
                        instructions=instructions,
                        powermemory=powermemory,
                        personal_memory=personal_mem,
                        history=list(history),
                        is_scheduled_run=False,
                        is_proactive_run=True,
                    )
                    new_count = _consecutive_counts.get(key, 0) + 1
                    _record_consecutive(key, new_count)
                    logger.info(
                        f"proactive: firing check-in for user {user_id} in "
                        f"chat {chat_id} (idle={idle_seconds}s, "
                        f"attempt={new_count}/{app_config.agent_proactive_max_consecutive})"
                    )

                    await run_registered(
                        chat_id,
                        user_id,
                        _run_proactive_agent_detached(
                            agi=main_agent,
                            client=client,
                            message=trigger_msg,
                            user_id=user_id,
                            chat_id=chat_id,
                            user_prompt=[nudge_text],
                            history=list(history),
                            deps=deps,
                            multimodal_model=mm_model,
                            model=main_model,
                            lang=lang,
                            subject=subject,
                        ),
                    )

                    # Support multi-round keep-alive when configured (> 1),
                    # unless the user already reset counters mid-run.
                    if (
                        new_count < app_config.agent_proactive_max_consecutive
                        and _consecutive_counts.get(key, 0) == new_count
                    ):
                        updated_history = await memttlcache.get(
                            state.history_key(chat_id, user_id)
                        )
                        if updated_history:
                            next_idle, next_reason = (
                                await cache_ttl.resolve_proactive_idle_seconds(
                                    model_spec
                                )
                            )
                            schedule_proactive(
                                chat_id=chat_id,
                                user_id=user_id,
                                is_group_chat=is_group_chat,
                                expected_session_id=expected_session_id,
                                expected_history_len=len(updated_history),
                                instructions=instructions,
                                lang=lang,
                                subject=subject,
                                thread_id=thread_id,
                                model_spec=model_spec,
                                idle_seconds=next_idle,
                                idle_reason=next_reason,
                            )
    except asyncio.CancelledError:
        return
    except _PERMANENT_SEND_ERRORS:
        logger.info(f"proactive: chat {chat_id} unreachable for user {user_id}")
    except runner.QuotaExhaustedError:
        logger.info(f"proactive: quota exhausted mid-check for user {user_id}")
    except Exception as e:
        logger.warning(
            f"proactive: check-in failed for user {user_id} in "
            f"chat {chat_id}: {e.__class__.__name__}: {e}"
        )


def schedule_proactive(
    *,
    chat_id: int,
    user_id: int,
    is_group_chat: bool,
    expected_session_id: str | None,
    expected_history_len: int,
    instructions: str,
    lang: str,
    subject: quota.Subject,
    thread_id: int | None = None,
    model_spec: str | None = None,
    idle_seconds: int | None = None,
    idle_reason: str | None = None,
) -> asyncio.Task[None] | None:
    """Arm an idle timer for a proactive check-in + prompt-cache keep-alive."""
    if not (app_config.agent and app_config.agent_proactive_enabled):
        return None
    if app_config.agent_proactive_max_consecutive <= 0:
        return None
    if is_group_chat and not app_config.agent_proactive_allow_groups:
        return None
    if not is_chat_allowed(chat_id):
        return None
    if not user_id or user_id <= 0 or user_id in quota.PSEUDO_USER_IDS:
        return None
    if expected_history_len <= 0:
        return None

    key = (chat_id, user_id)
    if _consecutive_counts.get(key, 0) >= app_config.agent_proactive_max_consecutive:
        return None

    # Replace any existing sleeping timer without resetting consecutive count.
    cancel_proactive(chat_id, user_id, reset_count=False)

    if len(_pending_tasks) >= _MAX_PENDING_TIMERS:
        _, oldest = _pending_tasks.popitem(last=False)
        if not oldest.done():
            oldest.cancel()

    if idle_seconds is None:
        effective_idle, effective_reason = cache_ttl.resolve_proactive_idle_seconds_sync(
            model_spec
        )
    else:
        effective_idle = max(30, int(idle_seconds))
        effective_reason = idle_reason or "explicit"
    task = asyncio.create_task(
        _run_proactive_check(
            chat_id=chat_id,
            user_id=user_id,
            is_group_chat=is_group_chat,
            expected_session_id=expected_session_id,
            expected_history_len=expected_history_len,
            instructions=instructions,
            lang=lang,
            subject=subject,
            idle_seconds=effective_idle,
            thread_id=thread_id,
            model_spec=model_spec,
        ),
        name=f"agent-proactive-{chat_id}-{user_id}",
    )
    _pending_tasks[key] = task
    _inflight_tasks.add(task)
    task.add_done_callback(_inflight_tasks.discard)
    logger.info(
        f"proactive: scheduled for user {user_id} in chat {chat_id} "
        f"(idle={effective_idle}s [{effective_reason}], history_len={expected_history_len})"
    )
    return task


__all__ = [
    "build_proactive_prompt",
    "cancel_all_proactive",
    "cancel_proactive",
    "schedule_proactive",
]
