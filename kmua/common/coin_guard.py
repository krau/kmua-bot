"""Shared anti-farming guards for coin and activity rewards.

Centralizes:
- A per-user UTC daily cap across all non-daily-allowance activity coin sources
  (`coin_activity_daily_cap`), so stacking channels cannot mint unlimited coins.
- A cached minimum real-human group size check (`coin_group_min_members`) to
  block 1-4 person private farming supergroups without adding DB load on hot paths.
- Atomic reservation helpers backed by `memttlcache` + per-event-loop locks to
  eliminate check-then-act concurrency races across middleware, slash, bottle,
  waifu, and quote handlers.
"""

from __future__ import annotations

import asyncio
import time
import unicodedata
import weakref
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime

from kmua import database
from kmua.common.memory_store import memttlcache
from kmua.config import app_config
from kmua.logger import logger

_INVISIBLE_CHARS = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180e\u2800\u3164\uffa0"
)
_ACTIVITY_DAILY_COINS_FMT = "user:{user_id}:activity_coins:{day}"
_DAILY_KEY_TTL = 90_000  # 25 hours, safely covers a UTC day

# Local L1 cache for real-human group member counts (5 min TTL) so hot-path
# group messages do not touch DB or Redis on every message.
_GROUP_COUNT_L1_MAX = 10_000
_GROUP_COUNT_L1_TTL = 300.0
_group_member_count_l1: OrderedDict[int, tuple[float, int]] = OrderedDict()

_GUARD_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _guard_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _GUARD_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _GUARD_LOCKS[loop] = lock
    return lock


def utc_day_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def is_invisible_char(ch: str) -> bool:
    return (
        ch.isspace()
        or ch in _INVISIBLE_CHARS
        or unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp", "Zs"}
    )


def has_eligible_coin_text(text: str | None, min_len: int) -> bool:
    """Return True if `text` has at least `min_len` visible chars and >=1 letter/CJK char."""
    if min_len <= 0:
        return True
    if not text:
        return False
    cleaned = "".join(ch for ch in text if not is_invisible_char(ch))
    if len(cleaned) < min_len:
        return False
    return any(ch.isalpha() for ch in cleaned)


def clear_group_member_cache(chat_id: int | None = None) -> None:
    if chat_id is None:
        _group_member_count_l1.clear()
    else:
        _group_member_count_l1.pop(chat_id, None)


async def is_group_eligible_for_coins(chat_id: int | None) -> bool:
    """Return True if `chat_id` meets `coin_group_min_members` (or guard is disabled)."""
    min_members = app_config.coin_group_min_members
    if min_members <= 0 or chat_id is None:
        return True
    now = time.monotonic()
    cached = _group_member_count_l1.get(chat_id)
    if cached is not None:
        expires_at, count = cached
        if now < expires_at:
            _group_member_count_l1.move_to_end(chat_id)
            return count >= min_members
        _group_member_count_l1.pop(chat_id, None)

    try:
        count = await database.count_chat_human_members(chat_id)
    except Exception as e:
        logger.debug(
            f"coin_guard: failed to count human members for chat {chat_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        return False

    if len(_group_member_count_l1) >= _GROUP_COUNT_L1_MAX:
        _group_member_count_l1.popitem(last=False)
    _group_member_count_l1[chat_id] = (now + _GROUP_COUNT_L1_TTL, count)
    return count >= min_members


async def reserve_once_key(key: str, ttl: int, value: object = True) -> bool:
    """Atomically claim a one-shot key; returns True only on the first caller."""
    async with _guard_lock():
        if await memttlcache.get(key):
            return False
        await memttlcache.set(key, value, ttl=ttl)
        return True


async def reserve_daily_quota(
    *,
    daily_key: str,
    daily_limit: int,
    cooldown_key: str | None = None,
    cooldown_seconds: int = 0,
    extra_once_keys: Sequence[tuple[str, int]] = (),
    daily_ttl: int = _DAILY_KEY_TTL,
) -> bool:
    """Atomically check and reserve cooldown, dedup keys, and UTC daily count."""
    async with _guard_lock():
        for once_key, once_ttl in extra_once_keys:
            if once_ttl > 0 and await memttlcache.get(once_key):
                return False
        if cooldown_key and cooldown_seconds > 0 and await memttlcache.get(cooldown_key):
            return False
        used = 0
        if daily_limit > 0:
            used = int(await memttlcache.get(daily_key) or 0)
            if used >= daily_limit:
                return False

        for once_key, once_ttl in extra_once_keys:
            if once_ttl > 0:
                await memttlcache.set(once_key, True, ttl=once_ttl)
        if cooldown_key and cooldown_seconds > 0:
            await memttlcache.set(cooldown_key, True, ttl=cooldown_seconds)
        if daily_limit > 0:
            await memttlcache.set(daily_key, used + 1, ttl=daily_ttl)
        return True


async def grant_activity_coins(
    user_id: int,
    coins: int,
    *,
    soft_cap: int | None = None,
) -> int:
    """Grant activity/interaction coins capped by `coin_activity_daily_cap`.

    Returns the actual coin amount passed to `database.add_user_coins` (0 if capped).
    """
    if coins <= 0 or user_id <= 0:
        return 0
    cap = app_config.coin_activity_daily_cap
    grant = coins
    if cap > 0:
        day = utc_day_str()
        cap_key = _ACTIVITY_DAILY_COINS_FMT.format(user_id=user_id, day=day)
        async with _guard_lock():
            used = int(await memttlcache.get(cap_key) or 0)
            remaining = max(0, cap - used)
            if remaining <= 0:
                return 0
            grant = min(coins, remaining)
            await memttlcache.set(cap_key, used + grant, ttl=_DAILY_KEY_TTL)

    if soft_cap is not None:
        await database.add_user_coins(user_id, grant, soft_cap=soft_cap)
    else:
        await database.add_user_coins(user_id, grant)
    return grant


__all__ = [
    "clear_group_member_cache",
    "grant_activity_coins",
    "has_eligible_coin_text",
    "is_group_eligible_for_coins",
    "is_invisible_char",
    "reserve_daily_quota",
    "reserve_once_key",
    "utc_day_str",
]
