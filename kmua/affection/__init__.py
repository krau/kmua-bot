import math
import time
from datetime import UTC, datetime

from kmua import common, database
from kmua.config import app_config
from kmua.logger import logger

AFFECTION_LIMIT = 2000
DAMPING_SCALE = 300.0
MIN_DAMPING = 0.15
POSITIVE_LOSS_DAMPING_SCALE = 600.0
MIN_POSITIVE_LOSS_DAMPING = 0.5
SCORE_SCALE = 150.0
_TEMP_BONUS_STORAGE_TTL = 86400
_DAILY_CHAT_GAIN_TTL = 90000  # 25h so UTC day bucket stays alive through day rollover


def affection_to_score(affection: int) -> float:
    """Map absolute affection on [-2000, +2000] smoothly into (0.0, 1.0).

    Used by AI attitude prompts and block duration scaling so behavior depends
    on a user's actual relationship level rather than inactive-user percentiles.
    """
    clamped = max(-AFFECTION_LIMIT, min(AFFECTION_LIMIT, int(affection)))
    return 1.0 / (1.0 + math.exp(-clamped / SCORE_SCALE))


def calculate_affection_update(
    current: int,
    change: int,
    *,
    limit: int = AFFECTION_LIMIT,
    scale: float = DAMPING_SCALE,
    min_damping: float = MIN_DAMPING,
    stability: float = 1.0,
    boost: float = 1.0,
) -> int:
    """Apply an asymmetric damping curve to permanent affection changes.

    - Moving away from 0 (same sign as `current`) slows smoothly as `|current|`
      grows, preventing runaway inflation while keeping early growth responsive.
    - Recovering from negative affection toward 0 stays undamped (`1.0x`).
    - Losing trust from high positive affection gets a gentle buffer (floor
      `0.5x`) so long-term positive relationships do not collapse from a few
      misjudged banter turns while still declining steadily on sustained abuse.
    - `stability` (< 1.0, from Vow Lotus Seal) reduces volatility in both
      directions; `boost` (> 1.0, from Legendary Severed Grass) accelerates
      positive gains.
    """
    if change == 0:
        return max(-limit, min(limit, int(current)))

    if current * change > 0:
        damping = max(min_damping, 1.0 / (1.0 + (abs(current) / scale) ** 2))
    elif current > 0 and change < 0:
        damping = max(
            MIN_POSITIVE_LOSS_DAMPING,
            1.0 / (1.0 + (current / POSITIVE_LOSS_DAMPING_SCALE) ** 2),
        )
    else:
        damping = 1.0

    effective = float(change) * damping * max(0.05, min(1.0, stability))
    if change > 0 and boost > 1.0:
        effective *= boost

    delta = round(effective)
    if delta == 0 and stability >= 0.1:
        delta = 1 if change > 0 else -1

    return max(-limit, min(limit, int(current) + delta))


async def get_base_affection(user_id: int) -> int:
    """Return the user's permanent affection stored in the database."""
    user_config = await database.get_user_config(user_id)
    return int(user_config.affection)


def _temp_bonuses_key(user_id: int) -> str:
    return f"user_affection_bonuses:{user_id}"


async def get_temporary_affection_bonus(user_id: int) -> int:
    """Return the sum of all active temporary affection offsets from gifts."""
    now = time.time()
    raw = await common.memttlcache.get(_temp_bonuses_key(user_id), None)
    total = 0
    if isinstance(raw, dict):
        for item in raw.values():
            if not isinstance(item, dict):
                continue
            if float(item.get("expires_at", 0)) > now:
                total += int(item.get("delta", 0))
    # Backwards compatibility for any in-flight single-key cache entry.
    legacy = await common.memttlcache.get(f"user_affection_bonus:{user_id}", None)
    if legacy is not None:
        total += int(legacy)
    return total


async def set_user_temporary_affection_bonus(
    user_id: int,
    delta: int,
    ttl: int,
    *,
    source: str = "default",
) -> None:
    """Apply a keyed temporary affection delta that stacks across distinct sources.

    Stored separately from the permanent DB value so chat updates can never
    persist temporary boosts into the database.
    """
    now = time.time()
    raw = await common.memttlcache.get(_temp_bonuses_key(user_id), None)
    bonuses: dict[str, dict[str, float | int]] = (
        {
            k: v
            for k, v in raw.items()
            if isinstance(v, dict) and float(v.get("expires_at", 0)) > now
        }
        if isinstance(raw, dict)
        else {}
    )
    if ttl <= 0 or delta == 0:
        bonuses.pop(source, None)
    else:
        bonuses[source] = {
            "delta": int(delta),
            "expires_at": now + ttl,
        }
    if bonuses:
        max_ttl = max(
            _TEMP_BONUS_STORAGE_TTL,
            int(max(float(v["expires_at"]) - now for v in bonuses.values())) + 60,
        )
        await common.memttlcache.set(_temp_bonuses_key(user_id), bonuses, ttl=max_ttl)
    else:
        await common.memttlcache.delete(_temp_bonuses_key(user_id))


async def set_user_temporary_affection(user_id: int, affection: int, ttl: int) -> None:
    """Compatibility wrapper: set temporary effective affection via delta."""
    base = await get_base_affection(user_id)
    await set_user_temporary_affection_bonus(
        user_id, int(affection) - base, ttl=ttl, source="default"
    )


async def get_user_affection(user_id: int) -> int:
    """Return effective affection (`base + temporary bonus`), clamped to limits."""
    base = await get_base_affection(user_id)
    bonus = await get_temporary_affection_bonus(user_id)
    return max(-AFFECTION_LIMIT, min(AFFECTION_LIMIT, base + bonus))


async def get_affection_score(user_id: int) -> float:
    """Return smooth 0..1 intimacy score derived from effective affection."""
    effective = await get_user_affection(user_id)
    return affection_to_score(effective)


async def get_affection_rank(user_id: int) -> float:
    """Return smooth 0..1 intimacy score for prompts and block scaling."""
    return await get_affection_score(user_id)


async def get_affection_percentile(user_id: int) -> float:
    """Return active-user percentile rank (excluding untouched 0-affection users)."""
    effective = await get_user_affection(user_id)
    return await database.get_affection_percentile(effective)


async def _resolve_affection_modifiers(user_id: int) -> tuple[float, float]:
    """Read active stability (<1.0) and positive boost (>1.0) modifiers."""
    stability = 1.0
    boost = 1.0

    raw_stability = await common.memttlcache.get(
        f"affection_stability:{user_id}", None
    )
    if raw_stability is not None:
        stability = max(0.1, min(1.0, float(raw_stability)))
    else:
        # Backwards compatibility for in-flight legacy passivation cache entries.
        legacy = await common.memttlcache.get(
            f"affection_passivation:{user_id}", None
        )
        if legacy is not None:
            legacy_val = float(legacy)
            if legacy_val > 1.0:
                stability = max(0.15, 1.0 / (1.0 + legacy_val * 0.25))
            elif legacy_val < 0.1:
                boost = 1.5

    raw_boost = await common.memttlcache.get(f"affection_boost:{user_id}", None)
    if raw_boost is not None:
        boost = max(1.0, min(2.5, float(raw_boost)))

    return stability, boost


async def update_user_affection(user_id: int, change: int) -> tuple[int, int]:
    """Update a user's permanent affection in the database and return `(before, after)`.

    Always computes from the permanent database value so temporary gift boosts
    are never accidentally persisted.
    """
    base_affection = await get_base_affection(user_id)
    if change == 0:
        return base_affection, base_affection

    stability, boost = await _resolve_affection_modifiers(user_id)
    new_affection = calculate_affection_update(
        current=base_affection,
        change=change,
        stability=stability,
        boost=boost,
    )
    await database.update_user_affection(user_id, new_affection)
    logger.info(
        f"User {user_id} affection updated from {base_affection} to {new_affection} "
        f"(change: {change}, score: {affection_to_score(new_affection):.4f}, "
        f"stability: {stability:.2f}, boost: {boost:.2f})"
    )
    return base_affection, new_affection


def _daily_chat_gain_key(user_id: int, now: datetime | None = None) -> str:
    day = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    return f"affection_chat_daily_gain:{user_id}:{day}"


async def get_daily_chat_affection_gain(
    user_id: int, *, now: datetime | None = None
) -> int:
    """Return permanent positive affection already gained via chat today (UTC)."""
    raw = await common.memttlcache.get(_daily_chat_gain_key(user_id, now), 0)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


async def apply_chat_affection_change(
    user_id: int,
    change: int,
    *,
    daily_positive_cap: int | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Apply a chat-originated permanent affection change with a daily positive cap.

    Negative changes are never capped. Positive changes are damped as usual and
    then clamped to the remaining daily positive gain budget (measured in actual
    post-damping permanent affection gained). Gifts and other non-chat sources
    continue to call ``update_user_affection`` directly and bypass this cap.
    """
    if change <= 0:
        return await update_user_affection(user_id, change)

    cap = (
        int(app_config.agent_affection_daily_positive_cap)
        if daily_positive_cap is None
        else int(daily_positive_cap)
    )
    if cap <= 0:
        return await update_user_affection(user_id, change)

    base_affection = await get_base_affection(user_id)
    key = _daily_chat_gain_key(user_id, now)
    gained_today = await get_daily_chat_affection_gain(user_id, now=now)
    remaining = max(0, cap - gained_today)
    if remaining == 0:
        logger.info(
            f"User {user_id} chat affection gain capped "
            f"(gained_today={gained_today}, cap={cap}, requested_change={change})"
        )
        return base_affection, base_affection

    stability, boost = await _resolve_affection_modifiers(user_id)
    target = calculate_affection_update(
        current=base_affection,
        change=change,
        stability=stability,
        boost=boost,
    )
    actual_gain = target - base_affection
    if actual_gain <= 0:
        return base_affection, base_affection

    clamped_gain = min(actual_gain, remaining)
    new_affection = max(
        -AFFECTION_LIMIT, min(AFFECTION_LIMIT, base_affection + clamped_gain)
    )
    applied_gain = new_affection - base_affection
    if applied_gain <= 0:
        return base_affection, base_affection

    await database.update_user_affection(user_id, new_affection)
    await common.memttlcache.set(
        key, gained_today + applied_gain, ttl=_DAILY_CHAT_GAIN_TTL
    )
    logger.info(
        f"User {user_id} chat affection updated from {base_affection} to {new_affection} "
        f"(change: {change}, applied: +{applied_gain}, daily_gain: "
        f"{gained_today + applied_gain}/{cap}, score: {affection_to_score(new_affection):.4f}, "
        f"stability: {stability:.2f}, boost: {boost:.2f})"
    )
    return base_affection, new_affection


__all__ = [
    "AFFECTION_LIMIT",
    "DAMPING_SCALE",
    "MIN_DAMPING",
    "SCORE_SCALE",
    "affection_to_score",
    "apply_chat_affection_change",
    "calculate_affection_update",
    "get_affection_percentile",
    "get_affection_rank",
    "get_affection_score",
    "get_base_affection",
    "get_daily_chat_affection_gain",
    "get_temporary_affection_bonus",
    "get_user_affection",
    "set_user_temporary_affection",
    "set_user_temporary_affection_bonus",
    "update_user_affection",
]
