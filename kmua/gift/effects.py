"""Pluggable gift effect registry, active buff tracking, and weekly credit caps."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from kmua import affection, common, database
from kmua.config import app_config
from kmua.gift.define import (
    ALL_GIFTS,
    Gift,
    GiftID,
    GiftRarity,
    get_display_name,
    get_rarity_display_name,
    get_rarity_emoji,
)
from kmua.plugins.agent import state

# Guardrails on coins -> AI credits conversion so inflated coin balances cannot
# flood AI quota (weekly cap: 2 uses / 80 credits per ISO week).
MAX_WEEKLY_CREDIT_USES = 2
MAX_WEEKLY_CREDIT_AMOUNT = 80
DAWN_BELL_COOLDOWN_SECONDS = 86400
_WEEKLY_CAP_TTL = 86400 * 8
_DAILY_AFFECTION_CAP_TTL = 90_000  # 25 hours, safely covers a UTC day
_RECENT_GIFT_TTL = 7200  # 2 hours for Agent conversational awareness
_BUFF_STORAGE_TTL = 86400  # 24 hours max cache envelope; individual buffs expire by ts

EffectHandler = Callable[[int, Any, Gift], Awaitable[str | None]]
_EFFECT_REGISTRY: dict[GiftID, EffectHandler] = {}
_clover_lock = asyncio.Lock()
_gift_affection_lock = asyncio.Lock()


def register_effect(gift_id: GiftID) -> Callable[[EffectHandler], EffectHandler]:
    def decorator(fn: EffectHandler) -> EffectHandler:
        _EFFECT_REGISTRY[gift_id] = fn
        return fn

    return decorator


@dataclass(frozen=True)
class ActiveGiftBuff:
    key: str
    gift_id: str
    name: str
    summary: str
    expires_at: float

    @property
    def remaining_seconds(self) -> int:
        return max(0, int(self.expires_at - time.time()))


@dataclass(frozen=True)
class RecentGiftEvent:
    gift_id: str
    display_name: str
    rarity: int
    rarity_name: str
    emoji: str
    description: str
    sent_at: float


def _active_buffs_key(user_id: int) -> str:
    return f"gift_active_buffs:{user_id}"


def _recent_gift_key(user_id: int) -> str:
    return f"gift_recent_event:{user_id}"


def _weekly_credit_cap_key(user_id: int) -> str:
    week = datetime.now(UTC).strftime("%G-W%V")
    return f"gift_credit_week_cap:{user_id}:{week}"


def _daily_affection_cap_key(user_id: int) -> str:
    day = datetime.now(UTC).date().isoformat()
    return f"gift_perm_aff_day_cap:{user_id}:{day}"


def _lucky_clover_key(user_id: int) -> str:
    return f"gift_lucky_clover:{user_id}"


def _dawn_bell_cooldown_key(user_id: int) -> str:
    return f"gift_dawn_bell_cd:{user_id}"


def _format_cooldown_remaining(seconds: int) -> str:
    seconds = max(60, seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = max(1, rem // 60)
    if days > 0:
        return f"{days} 天 {hours} 小时" if hours > 0 else f"{days} 天"
    if hours > 0:
        return f"{hours} 小时 {mins} 分钟"
    return f"{mins} 分钟"


async def set_active_buff(
    user_id: int,
    *,
    key: str,
    gift_id: GiftID,
    name: str,
    summary: str,
    duration_seconds: int,
) -> None:
    if duration_seconds <= 0:
        return
    now = time.time()
    existing: dict[str, dict[str, Any]] = dict(
        await common.memttlcache.get(_active_buffs_key(user_id), {}) or {}
    )
    existing = {k: v for k, v in existing.items() if float(v.get("expires_at", 0)) > now}
    existing[key] = {
        "gift_id": str(gift_id),
        "name": name,
        "summary": summary,
        "expires_at": now + duration_seconds,
    }
    await common.memttlcache.set(
        _active_buffs_key(user_id), existing, ttl=_BUFF_STORAGE_TTL
    )


async def remove_active_buff(user_id: int, key: str) -> None:
    existing = await common.memttlcache.get(_active_buffs_key(user_id), None)
    if not isinstance(existing, dict) or key not in existing:
        return
    updated = {k: v for k, v in existing.items() if k != key}
    await common.memttlcache.set(
        _active_buffs_key(user_id), updated, ttl=_BUFF_STORAGE_TTL
    )


async def get_active_buffs(user_id: int) -> list[ActiveGiftBuff]:
    """Return unexpired gift buffs for `user_id`, sorted by soonest expiry."""
    now = time.time()
    raw = await common.memttlcache.get(_active_buffs_key(user_id), None)
    if not isinstance(raw, dict):
        return []
    buffs: list[ActiveGiftBuff] = []
    for key, item in raw.items():
        if not isinstance(item, dict):
            continue
        expires_at = float(item.get("expires_at", 0))
        if expires_at <= now:
            continue
        buffs.append(
            ActiveGiftBuff(
                key=key,
                gift_id=str(item.get("gift_id", "")),
                name=str(item.get("name", key)),
                summary=str(item.get("summary", "")),
                expires_at=expires_at,
            )
        )
    buffs.sort(key=lambda b: b.expires_at)
    return buffs


async def has_lucky_clover_charge(user_id: int) -> bool:
    """Return True if `user_id` currently has an unexpired Lucky Clover charge."""
    raw = await common.memttlcache.get(_lucky_clover_key(user_id), None)
    if not isinstance(raw, dict):
        return False
    return float(raw.get("expires_at", 0)) > time.time() and int(raw.get("charges", 0)) > 0


async def consume_lucky_clover_charge(user_id: int) -> int | None:
    """Atomically consume 1 free-bottle charge from an active Lucky Clover buff.

    Returns the remaining charge count (>= 0) when consumed, or `None` when
    no active Lucky Clover charges remain.
    """
    async with _clover_lock:
        raw = await common.memttlcache.get(_lucky_clover_key(user_id), None)
        if not isinstance(raw, dict):
            return None
        now = time.time()
        expires_at = float(raw.get("expires_at", 0))
        charges = int(raw.get("charges", 0))
        if expires_at <= now or charges <= 0:
            await common.memttlcache.delete(_lucky_clover_key(user_id))
            await remove_active_buff(user_id, "lucky_clover")
            return None

        remaining = charges - 1
        ttl = max(1, int(expires_at - now))
        if remaining > 0:
            await common.memttlcache.set(
                _lucky_clover_key(user_id),
                {"charges": remaining, "expires_at": expires_at},
                ttl=ttl,
            )
            await set_active_buff(
                user_id,
                key="lucky_clover",
                gift_id=GiftID.LUCKY_CLOVER,
                name="幸运草免币",
                summary=f"漂流瓶免币剩余 {remaining} 次",
                duration_seconds=ttl,
            )
        else:
            await common.memttlcache.delete(_lucky_clover_key(user_id))
            await remove_active_buff(user_id, "lucky_clover")
        return remaining


async def record_recent_gift(user_id: int, gift_def: Gift, rarity: int) -> None:
    event = RecentGiftEvent(
        gift_id=str(gift_def.id),
        display_name=get_display_name(gift_def.id),
        rarity=rarity,
        rarity_name=get_rarity_display_name(rarity),
        emoji=gift_def.emoji,
        description=gift_def.description,
        sent_at=time.time(),
    )
    await common.memttlcache.set(
        _recent_gift_key(user_id), event, ttl=_RECENT_GIFT_TTL
    )


async def get_recent_gift(user_id: int) -> RecentGiftEvent | None:
    event = await common.memttlcache.get(_recent_gift_key(user_id), None)
    return event if isinstance(event, RecentGiftEvent) else None


async def _grant_weekly_capped_credits(
    user_id: int, requested: int, *, gift_db_id: int, reason: str
) -> tuple[int, int]:
    """Grant AI credits subject to config switch and weekly use/amount caps.

    Returns `(granted_credits, new_balance)`. Raises ValueError before mutating
    anything when disabled or when the user already hit this week's cap.
    """
    if not app_config.gift_credit_exchange_enabled:
        raise ValueError("Credit exchange via gifts is currently disabled")

    cap_key = _weekly_credit_cap_key(user_id)
    state_dict: dict[str, int] = dict(
        await common.memttlcache.get(cap_key, None) or {"uses": 0, "amount": 0}
    )
    uses = int(state_dict.get("uses", 0))
    used_amount = int(state_dict.get("amount", 0))
    if uses >= MAX_WEEKLY_CREDIT_USES:
        raise ValueError(
            f"Weekly credit gift limit reached ({MAX_WEEKLY_CREDIT_USES}/week)"
        )
    remaining_cap = MAX_WEEKLY_CREDIT_AMOUNT - used_amount
    if remaining_cap <= 0:
        raise ValueError(
            f"Weekly credit conversion cap reached ({MAX_WEEKLY_CREDIT_AMOUNT}/week)"
        )
    grant = min(requested, remaining_cap)
    new_balance = await database.adjust_credits(
        database.SCOPE_USER,
        user_id,
        grant,
        reason=reason,
        ref=f"gift:{gift_db_id}",
    )
    await common.memttlcache.set(
        cap_key,
        {"uses": uses + 1, "amount": used_amount + grant},
        ttl=_WEEKLY_CAP_TTL,
    )
    return grant, new_balance


async def _apply_gift_permanent_affection(
    user_id: int,
    requested: int,
    *,
    strict: bool = False,
) -> tuple[int, int, int, int]:
    """Grant permanent affection from a gift subject to `gift_daily_affection_cap`.

    Returns `(before, after, granted_raw, daily_cap)`. When `strict=True` (for
    pure permanent-affection gifts), raises `ValueError` if today's cap is
    already exhausted so the gift item is not wasted.
    """
    cap = app_config.gift_daily_affection_cap
    if requested <= 0 or cap <= 0:
        before, after = await affection.update_user_affection(
            user_id=user_id, change=requested
        )
        return before, after, requested, cap

    async with _gift_affection_lock:
        key = _daily_affection_cap_key(user_id)
        used = max(0, int(await common.memttlcache.get(key, 0) or 0))
        remaining = max(0, cap - used)
        if remaining <= 0:
            if strict:
                raise ValueError(
                    f"Daily gift permanent affection limit reached ({cap}/day)"
                )
            base = await affection.get_base_affection(user_id)
            return base, base, 0, cap
        grant = min(requested, remaining)
        before, after = await affection.update_user_affection(
            user_id=user_id, change=grant
        )
        await common.memttlcache.set(key, used + grant, ttl=_DAILY_AFFECTION_CAP_TTL)
        return before, after, grant, cap


async def apply_gift_effect(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str | None:
    """Execute the registered handler for `gift_def.id` and record recent gift event."""
    handler = _EFFECT_REGISTRY.get(gift_def.id)
    detail = await handler(user_id, gift_item, gift_def) if handler else None
    await record_recent_gift(user_id, gift_def, gift_item.rarity)
    return detail


@register_effect(GiftID.AMARANTH_HEART_LAMP)
async def _effect_amaranth_heart_lamp(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    add_affection = int(gift_def.effects.get("add_affection", 80)) * rarity
    duration = int(gift_def.effects.get("duration", 1800)) * rarity
    await affection.set_user_temporary_affection_bonus(
        user_id=user_id,
        delta=add_affection,
        ttl=duration,
        source="temp_affection",
    )
    minutes = duration // 60
    await set_active_buff(
        user_id,
        key="temp_affection",
        gift_id=gift_def.id,
        name="临时好感加成",
        summary=f"临时好感 +{add_affection}",
        duration_seconds=duration,
    )
    return f"🏮 临时好感度 +{add_affection}，持续 {minutes} 分钟。"


@register_effect(GiftID.FIREFLY_WIND_CHIME)
async def _effect_firefly_wind_chime(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    base_gain = int(gift_def.effects.get("affection_change", 12)) * rarity
    before, after, granted, cap = await _apply_gift_permanent_affection(
        user_id, base_gain, strict=True
    )
    delta = after - before
    await set_active_buff(
        user_id,
        key="chime_echo",
        gift_id=gift_def.id,
        name="刚送过小风铃",
        summary="下次聊天 kmua 会记得这份礼物",
        duration_seconds=_RECENT_GIFT_TTL,
    )
    cap_note = (
        f"（受今日礼物好感上限 {cap} 影响，本次按 +{granted} 结算）"
        if cap > 0 and granted < base_gain
        else ""
    )
    return f"🎐 永久好感度 {before} → {after}（{delta:+d}）{cap_note}，kmua 记住你送的礼物啦。"


@register_effect(GiftID.LUCKY_CLOVER)
async def _effect_lucky_clover(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    add_charges = int(gift_def.effects.get("free_bottle_charges", 1)) * rarity
    duration = int(gift_def.effects.get("duration", 86400))
    aff_gain = int(gift_def.effects.get("affection_change", 5))

    async with _clover_lock:
        now = time.time()
        existing = await common.memttlcache.get(_lucky_clover_key(user_id), None)
        prev_charges = 0
        if isinstance(existing, dict) and float(existing.get("expires_at", 0)) > now:
            prev_charges = max(0, int(existing.get("charges", 0)))
        total_charges = prev_charges + add_charges
        expires_at = now + duration
        await common.memttlcache.set(
            _lucky_clover_key(user_id),
            {"charges": total_charges, "expires_at": expires_at},
            ttl=duration,
        )
        await set_active_buff(
            user_id,
            key="lucky_clover",
            gift_id=gift_def.id,
            name="幸运草免币",
            summary=f"漂流瓶免币剩余 {total_charges} 次",
            duration_seconds=duration,
        )
    before, after, granted, cap = await _apply_gift_permanent_affection(
        user_id, aff_gain, strict=False
    )
    if granted > 0:
        aff_text = f"，永久好感 {before} → {after}（{after - before:+d}）"
    else:
        aff_text = f"（今日礼物好感已达上限 {cap}，已跳过好感部分）"
    return (
        f"🍀 获得 {add_charges} 次漂流瓶免硬币机会（当前共 {total_charges} 次，24 小时内有效）"
        f"{aff_text}。"
    )


@register_effect(GiftID.MIRROR_BUTTERFLY)
async def _effect_mirror_butterfly(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    base_gain = int(gift_def.effects.get("affection_change", 10)) * rarity
    before, after, granted, cap = await _apply_gift_permanent_affection(
        user_id, base_gain, strict=True
    )
    delta = after - before
    cap_note = (
        f"（受今日礼物好感上限 {cap} 影响，本次按 +{granted} 结算）"
        if cap > 0 and granted < base_gain
        else ""
    )
    return (
        f"🦋 永久好感度 {before} → {after}（{delta:+d}）{cap_note}。\n"
        "提示：在群里回复好友发 /gift 可以把双生花首次转赠给对方，双方都能领硬币奖励。"
    )


@register_effect(GiftID.VOW_LOTUS_SEAL)
async def _effect_vow_lotus_seal(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    duration = int(gift_def.effects.get("duration", 7200)) * rarity
    table: dict[int, float] = gift_def.effects.get("stability_by_rarity", {})
    stability = float(table.get(rarity, max(0.2, 0.7 - 0.1 * rarity)))
    await common.memttlcache.set(
        f"affection_stability:{user_id}", stability, ttl=duration
    )
    hours = duration / 3600
    pct = round(stability * 100)
    await set_active_buff(
        user_id,
        key="affection_stability",
        gift_id=gift_def.id,
        name="好感防波动",
        summary=f"波动幅度缩至 {pct}%",
        duration_seconds=duration,
    )
    return f"🪷 好感度波动已降低（幅度缩至 {pct}%），持续 {hours:.1f} 小时。"


@register_effect(GiftID.AMBER_TIME_DEW)
async def _effect_amber_time_dew(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    table: dict[int, int] = gift_def.effects.get("credits_by_rarity", {})
    requested = int(table.get(rarity, 10 * rarity))
    granted, new_balance = await _grant_weekly_capped_credits(
        user_id,
        requested,
        gift_db_id=gift_item.id,
        reason=f"gift:{gift_def.id}:r{rarity}",
    )
    note = (
        f"（受本周 {MAX_WEEKLY_CREDIT_AMOUNT} 上限影响，实得 {granted}）"
        if granted < requested
        else ""
    )
    return f"🍯 AI 额度 +{granted} credits{note}，当前余额 {new_balance} credits。"


@register_effect(GiftID.FROST_FLOWER_WHISPER)
async def _effect_frost_flower_whisper(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    del gift_def
    from kmua.plugins.agent import user_memory as user_memory_service

    rarity = int(gift_item.rarity)
    memory = await user_memory_service.get_user_memory(user_id)
    memory_text = memory.to_text(is_group_chat=False) if memory is not None else "无"
    score = await affection.get_affection_score(user_id)
    percentile = await affection.get_affection_percentile(user_id)
    lines = [
        f"❄️ {get_rarity_emoji(rarity)} {get_rarity_display_name(rarity)}·低语霜花",
        f"当前对你的印象与记忆:\n{memory_text}",
        f"\n亲密度: {score:.1%} | 活跃用户排名: {percentile:.1%}",
    ]
    if rarity >= GiftRarity.RARE:
        base_val = await affection.get_base_affection(user_id)
        temp_bonus = await affection.get_temporary_affection_bonus(user_id)
        if temp_bonus != 0:
            lines.append(
                f"当前好感数值: {base_val}（临时 {temp_bonus:+d} → 生效 {base_val + temp_bonus}）"
            )
        else:
            lines.append(f"当前好感数值: {base_val}")
        buffs = await get_active_buffs(user_id)
        if buffs:
            buff_lines = [
                f"- {b.name}（{b.summary}，剩余 {max(1, b.remaining_seconds // 60)} 分钟）"
                for b in buffs
            ]
            lines.append("当前生效效果:\n" + "\n".join(buff_lines))
        else:
            lines.append("当前生效效果: 无")
    if rarity >= GiftRarity.LEGENDARY:
        stats = await database.get_user_herbarium_stats(user_id)
        total_sent = sum(v["sent_count"] for v in stats.values())
        unlocked = sum(1 for gid in ALL_GIFTS if gid in stats)
        lines.append(
            f"图鉴进度: 已解锁 {unlocked}/{len(ALL_GIFTS)} 种，累计送出 {total_sent} 件礼物。"
        )
    return "\n".join(lines)


@register_effect(GiftID.DAWN_BELL_HERB)
async def _effect_dawn_bell_herb(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    now = time.time()
    cd_key = _dawn_bell_cooldown_key(user_id)
    expires_at = await common.memttlcache.get(cd_key, None)
    if expires_at is not None and float(expires_at) > now:
        remaining = _format_cooldown_remaining(int(float(expires_at) - now))
        raise ValueError(f"Dawn bell herb cooldown active ({remaining})")

    cooldown = int(
        gift_def.effects.get("cooldown_seconds", DAWN_BELL_COOLDOWN_SECONDS)
    )
    rarity = int(gift_item.rarity)
    await common.memttlcache.delete(state.user_blocked_key(user_id))
    immune_duration = int(gift_def.effects.get("immune_duration", 1800)) * rarity
    if immune_duration > 0:
        await common.memttlcache.set(
            state.user_block_immune_key(user_id), True, ttl=immune_duration
        )
        await set_active_buff(
            user_id,
            key="block_immune",
            gift_id=gift_def.id,
            name="免疫拉黑",
            summary="免疫被拉黑",
            duration_seconds=immune_duration,
        )
    if cooldown > 0:
        await common.memttlcache.set(cd_key, now + cooldown, ttl=cooldown)
    minutes = immune_duration // 60
    extra = ""
    if rarity >= GiftRarity.LEGENDARY:
        heal = int(gift_def.effects.get("legendary_heal", 25))
        before, after, granted, _ = await _apply_gift_permanent_affection(
            user_id, heal, strict=False
        )
        if granted > 0:
            extra = (
                f"；禁华品质额外回复好感 {before} → {after}（{after - before:+d}）"
            )
    return f"🔔 已解除 AI 拉黑，接下来 {minutes} 分钟内免疫拉黑{extra}（每天限用 1 次）。"


@register_effect(GiftID.SEVERED_GRASS_SILENCE)
async def _effect_severed_grass_silence(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    from kmua.plugins.agent import user_memory as user_memory_service

    rarity = int(gift_item.rarity)
    await user_memory_service.clear_user_memory(user_id)
    parts = ["🌾 已清空对你的印象记忆。"]
    if rarity >= GiftRarity.RARE:
        from kmua.plugins.agent import agent as agent_plugin

        await agent_plugin._clear_conversation_session(
            user_id, user_id, is_private=True
        )
        parts.append("同时清空了私聊对话记录。")
    if rarity >= GiftRarity.LEGENDARY:
        rebirth_ttl = int(gift_def.effects.get("rebirth_duration", 3600))
        rebirth_boost = float(gift_def.effects.get("rebirth_boost", 1.5))
        await common.memttlcache.set(
            f"affection_boost:{user_id}", rebirth_boost, ttl=rebirth_ttl
        )
        await set_active_buff(
            user_id,
            key="rebirth_boost",
            gift_id=gift_def.id,
            name="好感加速",
            summary=f"正向好感增长 +{round((rebirth_boost - 1.0) * 100)}%",
            duration_seconds=rebirth_ttl,
        )
        parts.append(f"禁华品质附带 {rebirth_ttl // 60} 分钟好感加速。")
    return "".join(parts)


@register_effect(GiftID.STARDUST_TUBEROSE)
async def _effect_stardust_tuberose(
    user_id: int, gift_item: Any, gift_def: Gift
) -> str:
    rarity = int(gift_item.rarity)
    perm_gain = int(gift_def.effects.get("affection_change", 20)) * rarity
    temp_gain = int(gift_def.effects.get("add_affection", 100)) * rarity
    duration = int(gift_def.effects.get("duration", 7200))
    credits_req = int(gift_def.effects.get("credits_per_rarity", 10)) * rarity

    before, after, granted, cap = await _apply_gift_permanent_affection(
        user_id, perm_gain, strict=False
    )
    await affection.set_user_temporary_affection_bonus(
        user_id=user_id,
        delta=temp_gain,
        ttl=duration,
        source="starlight_blessing",
    )
    await set_active_buff(
        user_id,
        key="starlight_blessing",
        gift_id=gift_def.id,
        name="夜光花加成",
        summary=f"临时好感 +{temp_gain}",
        duration_seconds=duration,
    )

    credit_text = ""
    try:
        granted_credits, new_balance = await _grant_weekly_capped_credits(
            user_id,
            credits_req,
            gift_db_id=gift_item.id,
            reason=f"gift:{gift_def.id}:r{rarity}",
        )
        credit_text = f"\nAI 额度 +{granted_credits} credits（当前余额 {new_balance}）。"
    except ValueError as e:
        if "disabled" in str(e):
            credit_text = ""
        else:
            credit_text = "\n（本周 AI 额度兑换已达上限，已跳过额度部分。）"

    if granted > 0:
        cap_note = (
            f"（受今日上限 {cap} 影响按 +{granted} 结算）"
            if cap > 0 and granted < perm_gain
            else ""
        )
        perm_text = f"永久好感 {before} → {after}（{after - before:+d}）{cap_note}，"
    else:
        perm_text = f"（今日礼物好感已达上限 {cap}，已跳过永久好感），"

    return (
        f"✨ 夜光花生效：{perm_text}"
        f"临时好感再 +{temp_gain}（持续 {duration // 3600} 小时）。{credit_text}"
    )


__all__ = [
    "ActiveGiftBuff",
    "DAWN_BELL_COOLDOWN_SECONDS",
    "MAX_WEEKLY_CREDIT_AMOUNT",
    "MAX_WEEKLY_CREDIT_USES",
    "RecentGiftEvent",
    "apply_gift_effect",
    "consume_lucky_clover_charge",
    "get_active_buffs",
    "get_recent_gift",
    "has_lucky_clover_charge",
    "record_recent_gift",
    "register_effect",
    "remove_active_buff",
    "set_active_buff",
]
