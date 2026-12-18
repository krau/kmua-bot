import asyncio
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from secrets import randbits
from threading import Lock
from time import time_ns
from typing import Any
from uuid import UUID

from kmua.common.memory_store import memstore


def history_key(chat_id: int, user_id: int) -> str:
    return f"message_history_with_agent:{chat_id}:{user_id}"


@dataclass
class PromptCoverage:
    """Cursor of what the model has already seen in this conversation.

    last_message_id: nearby messages at or below this id were delivered in a
    previous turn (same conversation), so their re-appearance is skipped in
    the prompt. sent_media maps a file_unique_id to the media_number it was
    delivered under, so a re-sent copy is referenced instead of downloaded
    again. next_number is the first media_number of the next turn: numbers
    grow monotonically across the conversation, so a reference (old number)
    never collides with a freshly numbered item.
    """

    last_message_id: int = 0
    sent_media: dict[str, int] = field(default_factory=dict)
    next_number: int = 1


def prompt_coverage_key(chat_id: int, user_id: int) -> str:
    return f"agent_prompt_coverage:{chat_id}:{user_id}"


SESSION_KEY_PREFIX = "agent_conversation_session:"


def session_key(chat_id: int, user_id: int) -> str:
    """Key of this conversation's current instance id."""
    return f"{SESSION_KEY_PREFIX}{chat_id}:{user_id}"


_uuid7_lock = Lock()
_uuid7_last_ms = 0
_uuid7_counter = 0


def new_session_id() -> str:
    """A UUIDv7, as 32 hex characters (RFC 9562).

    Version 7 leads with a millisecond timestamp, so ids sort by when they were
    minted and one thread's instances read in order. Within a millisecond a counter
    keeps that order strict (RFC 9562 section 6.2, method 1), which is the same
    thing the standard library's own `uuid.uuid7` will do. Written here rather than
    borrowed from a dependency: the polyfill reachable from this project
    (`pydantic_ai._uuid`) is a private module that goes away once the interpreter
    provides one, and the implementation is a dozen lines.
    """
    global _uuid7_last_ms, _uuid7_counter
    with _uuid7_lock:
        millis = time_ns() // 1_000_000
        if millis <= _uuid7_last_ms:
            # Same millisecond, or a clock that stepped backwards: keep the last
            # timestamp and advance the counter, so ids never go down.
            # Masked only against arithmetic gone wrong: 2**42 ids in one
            # millisecond is not reachable.
            millis = _uuid7_last_ms
            _uuid7_counter = (_uuid7_counter + 1) & 0x3FFFFFFFFFF
        else:
            _uuid7_last_ms = millis
            _uuid7_counter = randbits(42)
        counter = _uuid7_counter
        tail = randbits(32)
    value = (
        ((millis & 0xFFFFFFFFFFFF) << 80)
        | (0x7 << 76)
        | ((counter >> 30) << 64)
        | (0b10 << 62)
        | ((counter & 0x3FFFFFFF) << 32)
        | tail
    )
    return UUID(int=value).hex


async def conversation_session(chat_id: int, user_id: int) -> str:
    """This conversation's instance id, created on first use.

    One conversation is one (chat, user) thread, and its id names one *instance* of
    it: a thread that starts over - the user runs /forget, or the bot restarts -
    gets a new id, so recorded runs can be grouped per instance rather than per
    participant pair.

    Kept in the process-local store rather than the TTL cache, so the read-write
    pair cannot interleave with another task's and hand one thread two ids; the
    trade is that a restart also opens a new instance, which is what "the bot
    forgot" means anyway.
    """
    key = session_key(chat_id, user_id)
    current = await memstore.get(key)
    if isinstance(current, str) and current:
        return current
    created = new_session_id()
    await memstore.set(key, created)
    return created


async def clear_conversation_session(chat_id: int, user_id: int) -> None:
    """Forget the instance id so the next run of this thread opens a new one."""
    await memstore.delete(session_key(chat_id, user_id))


def waiting_key(user_id: int) -> str:
    return f"agent_waiting:{user_id}"


# Per-conversation turn ownership. The wake/ask/follow-up entries acquire the
# lock for the whole run; a second message finding it locked is an interjection
# and gets queued instead of starting a concurrent run.
_conversation_locks: dict[tuple[int, int], asyncio.Lock] = {}


_MAX_CONVERSATION_LOCKS = 512


def get_conversation_lock(chat_id: int, user_id: int) -> asyncio.Lock:
    """The (chat, user) turn lock, created on first use.

    Unlocked locks are pruned once the registry outgrows a bound, so long
    runs with many distinct conversations do not grow without limit. A
    locked (in-flight) lock is never pruned.
    """
    key = (chat_id, user_id)
    lock = _conversation_locks.get(key)
    if lock is None:
        if len(_conversation_locks) >= _MAX_CONVERSATION_LOCKS:
            for existing_key, existing in list(_conversation_locks.items()):
                if not existing.locked():
                    del _conversation_locks[existing_key]
        lock = asyncio.Lock()
        _conversation_locks[key] = lock
    return lock


def is_running(chat_id: int, user_id: int) -> bool:
    lock = _conversation_locks.get((chat_id, user_id))
    return lock is not None and lock.locked()


# Tracks (chat, user) pairs whose conversation lock is currently held by a
# background scheduled run rather than a live user turn. Incoming user messages
# wait for the lock instead of being hijacked as interjections into a run whose
# history will not be persisted.
_scheduled_running: set[tuple[int, int]] = set()


def is_scheduled_running(chat_id: int, user_id: int) -> bool:
    return (chat_id, user_id) in _scheduled_running


@contextmanager
def scheduled_run_scope(chat_id: int, user_id: int) -> Iterator[None]:
    key = (chat_id, user_id)
    _scheduled_running.add(key)
    try:
        yield
    finally:
        _scheduled_running.discard(key)


_RECENT_BOT_REPLIES_MAX = 2048
_recent_bot_replies: OrderedDict[int, float] = OrderedDict()


def bot_last_reply_key(chat_id: int) -> str:
    return f"bot_last_reply:{chat_id}"


def mark_bot_replied(chat_id: int, ttl: float = 300.0) -> None:
    """Record in-process that the bot recently replied in `chat_id`."""
    if chat_id in _recent_bot_replies:
        _recent_bot_replies.move_to_end(chat_id)
    elif len(_recent_bot_replies) >= _RECENT_BOT_REPLIES_MAX:
        _recent_bot_replies.popitem(last=False)
    _recent_bot_replies[chat_id] = time.monotonic() + ttl


def has_recent_bot_reply(chat_id: int) -> bool:
    """Fast O(1) gate so follow-up skips chats without a recent bot reply."""
    expires_at = _recent_bot_replies.get(chat_id)
    if expires_at is None:
        return False
    if time.monotonic() >= expires_at:
        _recent_bot_replies.pop(chat_id, None)
        return False
    return True


def message_follow_up_lock_key(chat_id: int, message_id: int) -> str:
    return f"message_follow_up_lock:{chat_id}:{message_id}"


def user_messages_global_key(user_id: int) -> str:
    return f"user_messages_global:{user_id}"


def user_memory_update_key(user_id: int) -> str:
    return f"user_memory_last_update_from_cross_group:{user_id}"


def agent_messages_key(user_id: int) -> str:
    return f"agent_user_messages:{user_id}"


def agent_memory_update_key(user_id: int) -> str:
    return f"agent_memory_last_update:{user_id}"


def memory_key(user_id: int) -> str:
    return f"agent_user_memory:{user_id}"


def group_messages_key(chat_id: int) -> str:
    return f"group_messages:{chat_id}"


def group_memory_update_key(chat_id: int) -> str:
    return f"group_memory_last_update:{chat_id}"


def last_edited_image_key(chat_id: int, user_id: int) -> str:
    return f"agent_last_edited_image_fileid:{chat_id}:{user_id}"


def last_user_image_key(chat_id: int, user_id: int) -> str:
    return f"agent_last_user_image_fileid:{chat_id}:{user_id}"


def chat_model_override_key(chat_id: int, role: str = "main") -> str:
    """role: 'main' | 'multimodal' | 'small' (or any future role)."""
    return f"agent_chat_model_override:{role}:{chat_id}"


def periodic_sticker_counter_key(chat_id: int, user_id: int) -> str:
    return f"agent_periodic_sticker_counter:{chat_id}:{user_id}"


def periodic_reaction_counter_key(chat_id: int, user_id: int) -> str:
    return f"agent_periodic_reaction_counter:{chat_id}:{user_id}"


def chat_prompt_override_key(chat_id: int) -> str:
    """Replaces the default prompt for this chat."""
    return f"agent_chat_prompt_override:{chat_id}"


def user_blocked_key(user_id: int) -> str:
    """Whether the user is blocked from triggering the agent."""
    return f"agent_user_blocked:{user_id}"


def quota_notice_key(subject_key: str) -> str:
    """额度用尽提示的节流键(群聊里避免刷屏)。"""
    return f"agent_quota_notice:{subject_key}"


def user_block_immune_key(user_id: int) -> str:
    """Whether the user is immune to being blocked by the agent."""
    return f"agent_user_block_immune:{user_id}"


# Interjections: messages the user sends while their agent turn is running.
# Delivered straight into the live AgentRun (state.enqueue_interjection);
# this queue only covers the window before a run is registered or after it
# ends. A capability drains it as a fallback.
_steering_messages: dict[tuple[int, int], list[str]] = {}


_MAX_STEERING_MESSAGES = 20
_MAX_STEERING_CHARS = 8000


def queue_steering(chat_id: int, user_id: int, text: str) -> bool:
    """Queue a user interjection for the running turn.

    Bounded: an over-limit queue rejects the newest message instead of
    growing without limit into an oversized model request. Returns False
    when the message was not queued so the caller can tell the user.
    """
    from kmua.logger import logger

    key = (chat_id, user_id)
    queue = _steering_messages.setdefault(key, [])
    if len(queue) >= _MAX_STEERING_MESSAGES or (
        sum(len(item) for item in queue) + len(text) > _MAX_STEERING_CHARS
    ):
        logger.warning(
            f"Steering queue full for chat {chat_id} user {user_id}; "
            f"dropping the newest message"
        )
        return False
    queue.append(text)
    return True


def drain_steering(chat_id: int, user_id: int) -> list[str]:
    return _steering_messages.pop((chat_id, user_id), [])


def peek_steering(chat_id: int, user_id: int) -> list[str]:
    return list(_steering_messages.get((chat_id, user_id), []))


def clear_steering(chat_id: int, user_id: int) -> None:
    """Also clears its interjection budget so a fresh run starts with a full quota."""
    _steering_messages.pop((chat_id, user_id), None)
    _interjection_budget.pop((chat_id, user_id), None)


def clear_all_steering() -> int:
    count = sum(len(q) for q in _steering_messages.values())
    _steering_messages.clear()
    _interjection_budget.clear()
    return count


# The AgentRun currently executing for each conversation. Interjections
# enqueue into it directly (same event loop, safe from any task), so the
# pending-message drain delivers them on the very next model request - or
# via the end-of-run redirect - without waiting for a capability hook.
_active_runs: dict[tuple[int, int], Any] = {}


def register_active_run(chat_id: int, user_id: int, agent_run: Any) -> None:
    _active_runs[(chat_id, user_id)] = agent_run


def unregister_active_run(chat_id: int, user_id: int) -> None:
    _active_runs.pop((chat_id, user_id), None)
    _interjection_budget.pop((chat_id, user_id), None)


def get_active_run(chat_id: int, user_id: int) -> Any | None:
    return _active_runs.get((chat_id, user_id))


# Per-run interjection budget: the same caps as the steering queue apply to
# direct enqueue calls, so a run cannot accumulate unbounded pending input.
_interjection_budget: dict[tuple[int, int], tuple[int, int]] = {}


def enqueue_interjection(chat_id: int, user_id: int, text: str) -> bool:
    """Budget-checked enqueue into the live AgentRun (or the fallback queue).

    A run whose graph already ended (``result`` populated) is not enqueued
    into: its pending queue would never be drained. Returns False when the
    budget is exhausted or the fallback queue rejects; the budget is only
    charged on success and resets when the run ends.
    """
    key = (chat_id, user_id)
    count, chars = _interjection_budget.get(key, (0, 0))
    if count >= _MAX_STEERING_MESSAGES or (chars + len(text) > _MAX_STEERING_CHARS):
        return False
    run = _active_runs.get(key)
    if run is not None and run.result is None:
        run.enqueue(text, priority="asap")
    elif not queue_steering(chat_id, user_id, text):
        return False
    _interjection_budget[key] = (count + 1, chars + len(text))
    return True


def clear_all_locks() -> None:
    """Drop the conversation-lock registry (session-wide cleanup)."""
    _conversation_locks.clear()
