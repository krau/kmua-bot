from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import pyrogram
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAuthenticationError,
    ModelNotFoundError,
    ModelRequestRejectedError,
)
from pydantic_ai.usage import RunUsage
from pyrogram.client import Client

from kmua import affection, common, database, enums
from kmua.common.memory_store import memttlcache
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import decision, quota, state, trace
from kmua.plugins.agent.user_memory import get_user_memory, update_user_memory

from .whitelist import is_chat_allowed


def _get_memory_agent():
    from . import agent as agent_module

    return agent_module.memory_agent


def _get_powermemory():
    from . import agent as agent_module

    return agent_module.powermemory


def _get_personal_memory():
    from . import agent as agent_module

    return agent_module.personal_memory

# Paired user<->assistant dialogue trigger parameters for personal portrait memory.
_USER_MEMORY_TURN_TRIGGER = 20
_USER_MEMORY_IDLE_MIN_TURNS = 5
_USER_MEMORY_IDLE_SECONDS = 1800  # 30 minutes idle flush
_USER_MEMORY_COOLDOWN_SECONDS = 3600  # at most 1 background consolidation per hour
_USER_MEMORY_MAX_BUFFERED_TURNS = 30
_TURN_USER_TEXT_MAX_CHARS = 500
_TURN_BOT_REPLY_MAX_CHARS = 400

# Pyrogram stops dispatching within a group after the first matching handler.
_MEMORY_HANDLER_GROUP = 100
_GROUP_MEMORY_HANDLER_GROUP = 102

# Chats/users whose background memory update is currently running.
_group_memory_inflight_chats: set[int] = set()
_user_memory_inflight: set[int] = set()
_dialogue_memory_inflight: set[int] = set()

# Process-local bounded buffers so ordinary messages append in O(1).
_MAX_MEMORY_BUCKETS = 4096
_user_messages_buf: OrderedDict[int, list["UserMessageGlobal"]] = OrderedDict()
_dialogue_turns_buf: OrderedDict[int, list["DialogueTurn"]] = OrderedDict()
_dialogue_last_subject: dict[int, quota.Subject] = {}
_dialogue_idle_timers: dict[int, asyncio.TimerHandle] = {}
_group_messages_buf: OrderedDict[int, list["GroupMessage"]] = OrderedDict()
_group_idle_timers: dict[int, asyncio.TimerHandle] = {}
_group_hourly_runs: OrderedDict[int, list[float]] = OrderedDict()
_group_quota_backoff_until: dict[int, float] = {}

_GROUP_MEMORY_BATCH_TRIGGER = 100
_GROUP_MEMORY_MAX_BUFFERED = 150
_GROUP_MEMORY_HOURLY_WINDOW_SECONDS = 3600.0
_GROUP_MEMORY_QUOTA_BACKOFF_SECONDS = 60.0


def _cancel_group_idle_timer(chat_id: int) -> None:
    handle = _group_idle_timers.pop(chat_id, None)
    if handle is not None:
        handle.cancel()


def _within_group_hourly_limit(chat_id: int, *, now: float | None = None) -> bool:
    limit = int(app_config.agent_group_memory_max_updates_per_hour)
    if limit <= 0:
        return True
    ts_list = _group_hourly_runs.get(chat_id)
    if not ts_list:
        return True
    cur = time.monotonic() if now is None else now
    cutoff = cur - _GROUP_MEMORY_HOURLY_WINDOW_SECONDS
    recent = [t for t in ts_list if t >= cutoff]
    if recent:
        _group_hourly_runs[chat_id] = recent
    else:
        _group_hourly_runs.pop(chat_id, None)
    return len(recent) < limit


def _record_group_memory_run(chat_id: int, *, now: float | None = None) -> None:
    cur = time.monotonic() if now is None else now
    cutoff = cur - _GROUP_MEMORY_HOURLY_WINDOW_SECONDS
    recent = [t for t in _group_hourly_runs.get(chat_id, ()) if t >= cutoff]
    recent.append(cur)
    if len(_group_hourly_runs) >= _MAX_MEMORY_BUCKETS and chat_id not in _group_hourly_runs:
        _group_hourly_runs.popitem(last=False)
    _group_hourly_runs[chat_id] = recent
    _group_hourly_runs.move_to_end(chat_id)


def _get_buffer[T](buf: OrderedDict[int, list[T]], key: int) -> list[T]:
    items = buf.get(key)
    if items is None:
        if len(buf) >= _MAX_MEMORY_BUCKETS:
            evicted_key, _ = buf.popitem(last=False)
            if buf is _dialogue_turns_buf:
                _cancel_idle_timer(evicted_key)
                _dialogue_last_subject.pop(evicted_key, None)
            elif buf is _group_messages_buf:
                _cancel_group_idle_timer(evicted_key)
        items = []
        buf[key] = items
    else:
        buf.move_to_end(key)
    return items


def _cancel_idle_timer(user_id: int) -> None:
    handle = _dialogue_idle_timers.pop(user_id, None)
    if handle is not None:
        handle.cancel()


def clear_pending_user_turns(user_id: int) -> None:
    """Drop buffered dialogue turns and cancel any scheduled idle flush for `user_id`."""
    _cancel_idle_timer(user_id)
    _dialogue_turns_buf.pop(user_id, None)
    _dialogue_last_subject.pop(user_id, None)
    _user_messages_buf.pop(user_id, None)


_GROUP_MEMORY_MAX_CHARS = 2000
_GROUP_MEMORY_PREFIX = "群聊消息记录:\n"
_GROUP_MEMORY_FAILURE_BACKOFF_SECONDS = 300


def _is_unrecoverable_content_rejection(exc: BaseException) -> bool:
    """Return True when the provider rejected the prompt content itself (e.g. safety filter).

    Retrying the exact same batch unchanged will fail again immediately, so callers
    should drop the rejected batch/chunk instead of re-queuing it into the buffer.
    """
    if isinstance(exc, ContentFilterError):
        return True
    return isinstance(exc, ModelRequestRejectedError) and not isinstance(
        exc, (ModelAuthenticationError, ModelNotFoundError)
    )


@dataclass
class UserMessageGlobal:
    chat_id: int
    chat_name: str
    is_group: bool
    message_id: int
    date: datetime
    text: str


@dataclass
class DialogueTurn:
    chat_id: int
    chat_name: str
    is_group: bool
    date: datetime
    user_text: str
    bot_reply: str


@dataclass
class GroupMessage:
    chat_id: int
    message_id: int
    text: str
    sender_name: str
    sender_id: int
    date: datetime


def _group_memory_chunks(messages: list[GroupMessage]) -> list[str]:
    """Split a group batch into provider-safe, lossless text chunks."""
    budget = _GROUP_MEMORY_MAX_CHARS - len(_GROUP_MEMORY_PREFIX)
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0
    for message in messages:
        line = f"{message.sender_name}({message.sender_id})说: {message.text}"
        while line:
            separator = 1 if current else 0
            capacity = budget - current_size - separator
            if capacity <= 0:
                chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
                current = []
                current_size = 0
                continue
            piece, line = line[:capacity], line[capacity:]
            current.append(piece)
            current_size += separator + len(piece)
            if line:
                chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
                current = []
                current_size = 0
    if current:
        chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
    return chunks


async def _base_memory_filter_func(
    _, client: Client, message: pyrogram.types.Message
) -> bool:
    if not app_config.agent:
        return False
    if not message:
        return False
    if not message.from_user or not message.from_user.id:
        return False
    if not message.chat or not message.chat.id:
        return False
    user = message.from_user
    chat = message.chat
    if not chat.id or not user.id:
        return False
    if not is_chat_allowed(chat.id):
        return False
    if (
        user.is_bot
        or message.outgoing
        or message.service
        or message.automatic_forward
        or message.forward_from_chat
        or message.forward_from
        or message.forward_sender_name
        or message.via_bot
        or (
            user.id
            in (
                enums.ChatID.ANONYMOUS_ADMIN,
                enums.ChatID.SERVICE_CHAT,
                enums.ChatID.FAKE_CHANNEL,
            )
        )
    ):
        return False
    text = message.caption or message.text
    if not text or len(text) < 2 or len(text) > 2048:
        return False
    return True


base_memory_filter = pyrogram.filters.create(_base_memory_filter_func)
group_memory_filter = base_memory_filter & pyrogram.filters.group


def _to_utc_datetime(dt: datetime | None) -> datetime:
    """Normalize a Pyrogram naive local datetime or aware datetime to UTC."""
    if dt is None:
        return datetime.now(UTC)
    return dt.astimezone(UTC)


def format_dialogue_turns(turns: list[DialogueTurn]) -> str:
    """Format paired user/AI dialogue turns grouped by chat with UTC timestamps."""
    if not turns:
        return ""
    bot_name = app_config.nickname
    grouped: dict[int, list[DialogueTurn]] = {}
    for turn in turns:
        grouped.setdefault(turn.chat_id, []).append(turn)
    parts: list[str] = [f"对方与{bot_name}的双向对话记录(按聊天分组, 时间为 UTC):"]
    for chat_turns in grouped.values():
        first = chat_turns[0]
        header = "私聊" if not first.is_group else f"群聊「{first.chat_name}」"
        parts.append(f"[{header}]")
        for turn in chat_turns:
            ts = _to_utc_datetime(turn.date)
            u_text = turn.user_text.replace("\n", " ").strip()
            b_text = turn.bot_reply.replace("\n", " ").strip()
            parts.append(f"  {ts:%Y-%m-%d %H:%M} UTC 对方: {u_text}")
            if b_text:
                parts.append(f"  {ts:%Y-%m-%d %H:%M} UTC {bot_name}: {b_text}")
    return "\n".join(parts)


def format_cross_group_messages(messages: list[UserMessageGlobal]) -> str:
    """Format passive cross-group user messages grouped by chat with UTC timestamps."""
    if not messages:
        return ""
    grouped: dict[int, list[UserMessageGlobal]] = {}
    for msg in messages:
        grouped.setdefault(msg.chat_id, []).append(msg)
    parts: list[str] = ["对方在群聊中的近期发言记录(按聊天分组, 时间为 UTC):"]
    for msgs in grouped.values():
        first = msgs[0]
        header = "私聊" if not first.is_group else f"群聊「{first.chat_name}」"
        parts.append(f"[{header}]")
        for msg in msgs:
            ts = _to_utc_datetime(msg.date)
            text = msg.text.replace("\n", " ").strip()
            parts.append(f"  {ts:%Y-%m-%d %H:%M} UTC 对方: {text}")
    return "\n".join(parts)


def _restore_dialogue_batch(user_id: int, batch: list[DialogueTurn]) -> None:
    buf = _get_buffer(_dialogue_turns_buf, user_id)
    if len(buf) < _USER_MEMORY_MAX_BUFFERED_TURNS:
        buf[:] = (batch + buf)[-_USER_MEMORY_MAX_BUFFERED_TURNS:]


async def _load_dialogue_decision_context(
    user_id: int,
) -> tuple[int | None, str | None, list[str] | None]:
    """Fetch compact permanent affection & profile hints for decision evaluation."""
    base_aff: int | None = None
    relationship: str | None = None
    notes: list[str] | None = None
    try:
        base_aff = await affection.get_base_affection(user_id)
    except Exception:
        base_aff = None
    try:
        profile = await get_user_memory(user_id)
        if profile is not None:
            relationship = profile.relationship
            notes = list(profile.notes) if profile.notes else None
    except Exception:
        relationship = None
        notes = None
    return base_aff, relationship, notes


async def _run_dialogue_memory_update(
    user_id: int,
    batch: list[DialogueTurn],
    subject: quota.Subject,
    cooldown_key: str,
) -> None:
    affection_already_settled = False
    try:
        with trace.detached_trace():
            updated = False
            mem_agent = _get_memory_agent()
            if mem_agent is not None:
                formatted = format_dialogue_turns(batch)
                base_aff, relationship, notes = await _load_dialogue_decision_context(
                    user_id
                )
                outcome = await decision.evaluate_dialogue_batch_gate(
                    content=formatted,
                    user_id=user_id,
                    chat_id=subject.chat_id,
                    turns_count=len(batch),
                    subject=subject,
                    base_affection=base_aff,
                    relationship=relationship,
                    notes=notes,
                )
                affection_already_settled = (
                    outcome.affection_settled and outcome.affection_delta != 0
                )
                if not outcome.should_update_memory:
                    if affection_already_settled:
                        await memttlcache.set(
                            cooldown_key, True, ttl=_USER_MEMORY_COOLDOWN_SECONDS
                        )
                    return
                updated = await update_user_memory(
                    mem_agent,
                    formatted,
                    user_id,
                    subject,
                    turns_count=len(batch),
                    update_affection=not outcome.affection_settled,
                )
                # Also extract dated episodic/factual/project items into the
                # unbounded personal long-term vector vault once portrait update
                # succeeded (so throttled/timed-out retries never double-extract).
                personal_mem = _get_personal_memory()
                if (
                    updated
                    and app_config.agent_user_long_memory
                    and personal_mem is not None
                    and getattr(personal_mem, "is_ready", False)
                ):
                    try:
                        has_group_only = all(t.is_group for t in batch)
                        distinct_chats = {t.chat_id for t in batch}
                        batch_source_chat_id = (
                            next(iter(distinct_chats))
                            if len(distinct_chats) == 1
                            else None
                        )
                        coro = personal_mem.extract_and_store(
                            user_id=user_id,
                            dialogue_text=formatted,
                            is_group_chat=has_group_only,
                            source_chat_id=batch_source_chat_id,
                        )
                        timeout = app_config.agent_model_timeout
                        vault_res = (
                            await asyncio.wait_for(coro, timeout=timeout)
                            if timeout > 0
                            else await coro
                        )
                        if vault_res.usage is not None and vault_res.usage.requests > 0:
                            if await quota.can_start(subject):
                                await quota.settle(subject, vault_res.usage)
                            else:
                                await quota.record_usage_only(subject, vault_res.usage)
                        if (
                            vault_res.added
                            or vault_res.updated
                            or vault_res.superseded
                            or vault_res.deleted
                        ):
                            logger.info(
                                f"Personal memory vault updated for user {user_id}: "
                                f"+{vault_res.added} ~{vault_res.updated} "
                                f"^{vault_res.superseded} -{vault_res.deleted}"
                            )
                    except Exception as vault_err:
                        logger.warning(
                            f"Personal memory vault extraction failed for user {user_id}: "
                            f"{vault_err.__class__.__name__}: {vault_err}"
                        )
                if updated or affection_already_settled:
                    await memttlcache.set(
                        cooldown_key, True, ttl=_USER_MEMORY_COOLDOWN_SECONDS
                    )
                else:
                    _restore_dialogue_batch(user_id, batch)
                return
            if not updated:
                _restore_dialogue_batch(user_id, batch)
    except Exception as e:
        if _is_unrecoverable_content_rejection(e):
            logger.warning(
                f"dialogue user memory batch rejected by model for {user_id}, "
                f"dropping batch: {e.__class__.__name__}: {e}"
            )
            await memttlcache.set(
                cooldown_key, True, ttl=_USER_MEMORY_COOLDOWN_SECONDS
            )
        else:
            logger.warning(
                f"dialogue user memory update failed for {user_id}: "
                f"{e.__class__.__name__} - {e}"
            )
            if affection_already_settled:
                await memttlcache.set(
                    cooldown_key, True, ttl=_USER_MEMORY_COOLDOWN_SECONDS
                )
            else:
                _restore_dialogue_batch(user_id, batch)
    finally:
        _dialogue_memory_inflight.discard(user_id)


async def flush_user_dialogue_turns(
    user_id: int, *, chat_id: int | None = None
) -> bool:
    """Attempt to dispatch buffered dialogue turns for `user_id` to `memory_agent`.

    When ``chat_id`` is given (e.g. before ``/forget`` in one chat), only turns
    from that chat are popped and flushed so buffered turns from other chats
    stay intact. Existing idle timers are preserved whenever cooldown or an
    in-flight update defers the flush.
    """
    if _get_memory_agent() is None:
        return False
    if user_id in _dialogue_memory_inflight:
        return False
    buf = _dialogue_turns_buf.get(user_id)
    if not buf:
        return False

    if chat_id is not None:
        matching = [t for t in buf if t.chat_id == chat_id]
        if not matching:
            return False
        remaining = [t for t in buf if t.chat_id != chat_id]
        subject = quota.Subject(
            user_id=user_id,
            chat_id=chat_id,
            in_group=matching[-1].is_group,
        )
    else:
        matching = list(buf)
        remaining = []
        subject = _dialogue_last_subject.get(user_id)
        if subject is None:
            return False

    cooldown_key = state.agent_memory_update_key(user_id)
    if await memttlcache.get(cooldown_key):
        return False

    if not remaining:
        _cancel_idle_timer(user_id)
    batch = list(matching[-_USER_MEMORY_MAX_BUFFERED_TURNS:])
    if remaining:
        buf[:] = remaining
    else:
        buf.clear()
    _dialogue_memory_inflight.add(user_id)
    common.spawn(
        _run_dialogue_memory_update(user_id, batch, subject, cooldown_key),
        name=f"dialogue-memory-{user_id}",
    )
    return True


def _schedule_idle_flush(user_id: int) -> None:
    _cancel_idle_timer(user_id)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    def _on_idle() -> None:
        _dialogue_idle_timers.pop(user_id, None)
        common.spawn(
            flush_user_dialogue_turns(user_id),
            name=f"dialogue-memory-idle-{user_id}",
        )

    _dialogue_idle_timers[user_id] = loop.call_later(
        _USER_MEMORY_IDLE_SECONDS, _on_idle
    )


def record_dialogue_turn(
    *,
    user_id: int,
    chat_id: int,
    chat_name: str,
    is_group: bool,
    user_text: str,
    bot_reply: str,
    subject: quota.Subject,
    date: datetime | None = None,
) -> None:
    """Record one completed user<->AI turn and trigger portrait consolidation.

    Dispatches immediately when `_USER_MEMORY_TURN_TRIGGER` turns accumulate,
    or after `_USER_MEMORY_IDLE_SECONDS` of silence once at least
    `_USER_MEMORY_IDLE_MIN_TURNS` turns are buffered.
    """
    if not app_config.agent or _get_memory_agent() is None:
        return
    clean_user = (user_text or "").strip()[:_TURN_USER_TEXT_MAX_CHARS]
    clean_bot = (bot_reply or "").strip()[:_TURN_BOT_REPLY_MAX_CHARS]
    if not clean_user:
        return

    turns = _get_buffer(_dialogue_turns_buf, user_id)
    turns.append(
        DialogueTurn(
            chat_id=chat_id,
            chat_name=chat_name,
            is_group=is_group,
            date=_to_utc_datetime(date),
            user_text=clean_user,
            bot_reply=clean_bot,
        )
    )
    if len(turns) > _USER_MEMORY_MAX_BUFFERED_TURNS:
        turns[:] = turns[-_USER_MEMORY_MAX_BUFFERED_TURNS:]
    _dialogue_last_subject[user_id] = subject

    if len(turns) >= _USER_MEMORY_TURN_TRIGGER:
        _cancel_idle_timer(user_id)
        common.spawn(
            flush_user_dialogue_turns(user_id),
            name=f"dialogue-memory-flush-{user_id}",
        )
    elif len(turns) >= _USER_MEMORY_IDLE_MIN_TURNS:
        _schedule_idle_flush(user_id)


async def _run_user_memory_update(
    user_id: int,
    texts: str,
    subject: quota.Subject,
    last_update_key: str,
    batch: list[UserMessageGlobal],
) -> None:
    try:
        updated = False
        mem_agent = _get_memory_agent()
        if mem_agent is not None:
            if not await decision.passes_memory_decision_gate(
                content=texts,
                kind="user",
                chat_id=subject.chat_id,
                user_id=user_id,
                subject=subject,
            ):
                return
            updated = await update_user_memory(
                mem_agent,
                texts,
                user_id,
                subject,
                turns_count=len(batch),
                update_affection=False,
            )
        if updated:
            await memttlcache.set(last_update_key, True, ttl=3600)
        else:
            buf = _get_buffer(_user_messages_buf, user_id)
            if len(buf) < 100:
                buf[:] = (batch + buf)[-100:]
    except Exception as e:
        if _is_unrecoverable_content_rejection(e):
            logger.warning(
                f"cross-group user memory batch rejected by model for {user_id}, "
                f"dropping batch: {e.__class__.__name__}: {e}"
            )
            await memttlcache.set(last_update_key, True, ttl=3600)
        else:
            logger.warning(
                f"cross-group user memory update failed for {user_id}: "
                f"{e.__class__.__name__} - {e}"
            )
            buf = _get_buffer(_user_messages_buf, user_id)
            if len(buf) < 100:
                buf[:] = (batch + buf)[-100:]
    finally:
        _user_memory_inflight.discard(user_id)


async def _run_group_memory_update(
    chat_id: int,
    batch_messages: list[GroupMessage],
    subject: quota.Subject,
    last_update_key: str,
    *,
    is_cooldown_bypass: bool = False,
) -> None:
    powermemory = _get_powermemory()
    assert powermemory is not None
    total_usage = RunUsage()
    try:
        with trace.detached_trace():
            gate_preview = _GROUP_MEMORY_PREFIX + "\n".join(
                f"{m.sender_name}({m.sender_id})说: {m.text}" for m in batch_messages
            )
            if is_cooldown_bypass:
                bypass_threshold = max(
                    float(app_config.agent_decision_memory_threshold),
                    float(app_config.agent_decision_memory_cooldown_bypass_threshold),
                )
                passed = await decision.passes_memory_decision_gate(
                    content=gate_preview,
                    kind="group",
                    chat_id=chat_id,
                    user_id=None,
                    subject=subject,
                    threshold=bypass_threshold,
                    fail_open=False,
                    gate_label="memory:group_bypass",
                )
                if not passed:
                    return
                logger.info(
                    f"Group memory cooldown bypassed for chat {chat_id} "
                    f"({len(batch_messages)} messages, threshold={bypass_threshold:.2f})"
                )
            else:
                if not await decision.passes_memory_decision_gate(
                    content=gate_preview,
                    kind="group",
                    chat_id=chat_id,
                    user_id=None,
                    subject=subject,
                ):
                    return
            chunks = _group_memory_chunks(batch_messages)
            logger.debug(
                f"Updating group memory for chat {chat_id} with "
                f"{len(batch_messages)} messages in {len(chunks)} chunks"
            )
            for index, batch_text in enumerate(chunks, start=1):
                try:
                    coro = powermemory.add(batch_text, infer=True, chat_id=chat_id)
                    if app_config.agent_model_timeout > 0:
                        result = await asyncio.wait_for(
                            coro, timeout=app_config.agent_model_timeout
                        )
                    else:
                        result = await coro
                except Exception as chunk_err:
                    if _is_unrecoverable_content_rejection(chunk_err):
                        logger.warning(
                            f"group memory chunk {index}/{len(chunks)} rejected by model "
                            f"for chat {chat_id}, dropping chunk: "
                            f"{chunk_err.__class__.__name__}: {chunk_err}"
                        )
                        continue
                    raise
                if result.usage is not None:
                    total_usage.incr(result.usage)
                logger.debug(
                    f"Updated group memory chunk {index}/{len(chunks)} for chat "
                    f"{chat_id}, result: {result.results}"
                )
    except TimeoutError:
        logger.warning(f"group memory update timed out for chat {chat_id}")
        buf = _get_buffer(_group_messages_buf, chat_id)
        if len(buf) < _GROUP_MEMORY_MAX_BUFFERED:
            buf[:] = (batch_messages + buf)[-_GROUP_MEMORY_MAX_BUFFERED:]
        await memttlcache.set(
            last_update_key, True, ttl=_GROUP_MEMORY_FAILURE_BACKOFF_SECONDS
        )
    except Exception as e:
        logger.exception(
            f"group memory update failed for chat {chat_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        buf = _get_buffer(_group_messages_buf, chat_id)
        if len(buf) < _GROUP_MEMORY_MAX_BUFFERED:
            buf[:] = (batch_messages + buf)[-_GROUP_MEMORY_MAX_BUFFERED:]
        await memttlcache.set(
            last_update_key, True, ttl=_GROUP_MEMORY_FAILURE_BACKOFF_SECONDS
        )
    else:
        _record_group_memory_run(chat_id)
        cooldown_s = int(app_config.agent_group_memory_cooldown_seconds)
        if cooldown_s > 0:
            await memttlcache.set(last_update_key, True, ttl=cooldown_s)
    finally:
        _group_memory_inflight_chats.discard(chat_id)
    if total_usage.requests > 0:
        await quota.settle(subject, total_usage)


async def _dispatch_group_memory_batch(
    chat_id: int,
    *,
    trigger: Literal["batch", "idle"],
) -> bool:
    """Evaluate cooldown, hourly cap, and quota, then dispatch a group memory batch.

    When inside cooldown:
    - For full batches with a configured decision model and bypass enabled,
      dispatches a fail-closed high-threshold bypass check so important events
      during cooldown are not dropped.
    - Otherwise retains the most recent sliding window in memory instead of
      discarding buffered messages outright.
    """
    _cancel_group_idle_timer(chat_id)
    if not app_config.agent or not app_config.agent_group_memory:
        return False
    if _get_powermemory() is None:
        return False
    if chat_id in _group_memory_inflight_chats:
        return False

    group_messages = _group_messages_buf.get(chat_id)
    if not group_messages:
        return False
    if trigger == "idle":
        min_idle = int(app_config.agent_group_memory_idle_min_messages)
        if min_idle <= 0 or len(group_messages) < min_idle:
            return False

    if not _within_group_hourly_limit(chat_id):
        group_messages[:] = group_messages[-_GROUP_MEMORY_BATCH_TRIGGER:]
        logger.debug(
            f"Skip group memory update for chat {chat_id}: hourly limit "
            f"({app_config.agent_group_memory_max_updates_per_hour}/h) reached"
        )
        return False

    now_mono = time.monotonic()
    if _group_quota_backoff_until.get(chat_id, 0.0) > now_mono:
        group_messages[:] = group_messages[-_GROUP_MEMORY_BATCH_TRIGGER:]
        return False

    subject = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)
    if not await quota.can_start(subject):
        _group_quota_backoff_until[chat_id] = (
            now_mono + _GROUP_MEMORY_QUOTA_BACKOFF_SECONDS
        )
        logger.debug(f"Skip group memory update for chat {chat_id}: no quota")
        group_messages[:] = group_messages[-_GROUP_MEMORY_BATCH_TRIGGER:]
        return False
    _group_quota_backoff_until.pop(chat_id, None)

    last_update_key = state.group_memory_update_key(chat_id)
    in_cooldown = bool(await memttlcache.get(last_update_key))
    is_cooldown_bypass = False
    if in_cooldown:
        bypass_allowed = (
            trigger == "batch"
            and app_config.agent_decision_memory_gate
            and app_config.agent_decision_memory_cooldown_bypass_threshold > 0
            and bool(await decision.resolve_chat_decision_spec(chat_id))
        )
        if not bypass_allowed:
            # Keep a sliding window instead of clearing so recent messages are
            # still captured once cooldown expires.
            group_messages[:] = group_messages[-_GROUP_MEMORY_BATCH_TRIGGER:]
            return False
        is_cooldown_bypass = True

    batch_messages = list(group_messages[-_GROUP_MEMORY_BATCH_TRIGGER:])
    group_messages.clear()
    _group_memory_inflight_chats.add(chat_id)
    common.spawn(
        _run_group_memory_update(
            chat_id,
            batch_messages,
            subject,
            last_update_key,
            is_cooldown_bypass=is_cooldown_bypass,
        ),
        name=f"group-memory-{chat_id}",
    )
    return True


def _schedule_group_idle_flush(chat_id: int) -> None:
    _cancel_group_idle_timer(chat_id)
    idle_s = int(app_config.agent_group_memory_idle_seconds)
    if idle_s <= 0:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    def _on_idle() -> None:
        _group_idle_timers.pop(chat_id, None)
        common.spawn(
            _dispatch_group_memory_batch(chat_id, trigger="idle"),
            name=f"group-memory-idle-{chat_id}",
        )

    _group_idle_timers[chat_id] = loop.call_later(idle_s, _on_idle)


@Client.on_message(base_memory_filter, group=_MEMORY_HANDLER_GROUP)
async def record_memory(client: Client, message: pyrogram.types.Message):
    if not app_config.agent or not app_config.agent_cross_group_memory:
        return
    user = message.from_user
    chat = message.chat
    text = message.caption or message.text
    assert (
        user is not None
        and chat is not None
        and text is not None
        and user.id is not None
        and chat.id is not None
    ), "Invalid message state in record_memory"
    if not is_chat_allowed(chat.id):
        return
    in_group = chat.type in GROUP_CHAT_TYPES
    if in_group:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.ai_reply:
            return
        chat_name = chat.title or f"chat {chat.id}"
    else:
        chat_name = ""

    user_messages = _get_buffer(_user_messages_buf, user.id)
    user_messages.append(
        UserMessageGlobal(
            chat_id=chat.id,
            chat_name=chat_name,
            is_group=in_group,
            message_id=message.id,
            date=_to_utc_datetime(message.date),
            text=text,
        )
    )
    if len(user_messages) > 100:
        batch = user_messages[-100:]
        user_messages[:] = batch
        last_update_key = state.user_memory_update_key(user.id)
        if user.id not in _user_memory_inflight and not await memttlcache.get(
            last_update_key
        ):
            _user_memory_inflight.add(user.id)
            user_messages.clear()
            texts = format_cross_group_messages(batch)
            common.spawn(
                _run_user_memory_update(
                    user.id,
                    texts,
                    quota.subject_of(message),
                    last_update_key,
                    batch,
                ),
                name=f"user-memory-{user.id}",
            )


@Client.on_message(group_memory_filter, group=_GROUP_MEMORY_HANDLER_GROUP)
async def record_group_memory(client: Client, message: pyrogram.types.Message):
    if not app_config.agent:
        return
    user = message.from_user
    chat = message.chat
    text = message.caption or message.text
    assert (
        user is not None
        and chat is not None
        and text is not None
        and user.id is not None
        and chat.id is not None
    ), "Invalid message state in record_group_memory"
    if not is_chat_allowed(chat.id):
        return

    chat_config = None
    if (
        app_config.agent_companion_enabled
        and app_config.agent_companion_group_observe
    ):
        from kmua.plugins.agent import companion

        if companion.is_cached_eligible_user(user.id):
            db_chat = await database.get_chat_by_id(chat.id)
            if db_chat is None or not db_chat.is_blocked:
                chat_config = await database.get_chat_config(chat.id)
                if chat_config.ai_reply:
                    companion.observe_group_message(message)

    if not app_config.agent_group_memory:
        return
    if _get_powermemory() is None:
        return
    if chat_config is None:
        chat_config = await database.get_chat_config(chat.id)
    if not chat_config.ai_reply or not chat_config.group_memory_enabled:
        return

    group_messages = _get_buffer(_group_messages_buf, chat.id)
    group_messages.append(
        GroupMessage(
            chat_id=chat.id,
            message_id=message.id,
            text=text,
            sender_name=user.full_name or f"{user.id}",
            sender_id=user.id,
            date=message.date or datetime.now(UTC),
        )
    )
    if len(group_messages) > _GROUP_MEMORY_MAX_BUFFERED:
        group_messages[:] = group_messages[-_GROUP_MEMORY_MAX_BUFFERED:]

    if len(group_messages) >= _GROUP_MEMORY_BATCH_TRIGGER:
        await _dispatch_group_memory_batch(chat.id, trigger="batch")
    else:
        min_idle = int(app_config.agent_group_memory_idle_min_messages)
        if min_idle > 0 and len(group_messages) >= min_idle:
            _schedule_group_idle_flush(chat.id)
