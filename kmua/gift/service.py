"""Gift domain services shared by Telegram Bot, Agent, and Mini App."""

from __future__ import annotations

import asyncio
import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from kmua import affection, common, database
from kmua.config import app_config
from kmua.database.models import Gift as GiftRow
from kmua.gift.define import (
    ALL_GIFTS,
    CRAFT_UPGRADE_COST,
    HYBRID_RECIPES,
    PITY_HARD_CAP,
    SMALL_DROP_GIFT_POOL,
    GiftID,
    GiftRarity,
    HybridRecipe,
    compute_gift_price,
    get_display_name,
    get_gift_by_id,
    get_rarity_display_name,
    get_rarity_emoji,
    get_shop_discount,
    list_all_gifts,
    roll_gift_rarity,
)
from kmua.gift.effects import (
    ActiveGiftBuff,
    RecentGiftEvent,
    apply_gift_effect,
    get_active_buffs,
    get_recent_gift,
)

# Narrow process-local lock keeps double taps or parallel HTTP calls from
# applying an effect, spending coins, or consuming craft ingredients twice.
_gift_op_lock = asyncio.Lock()

_PITY_CACHE_TTL = 86400 * 30  # 30 days
_BOT_RETURN_GIFT_COOLDOWN = 86400 * 7  # 1 spontaneous return gift / user / 7 days
_BOT_RETURN_GIFT_MIN_AFFECTION = 20

# Gift recycle pricing: strictly non-arbitrageable across buy, transfer, and craft:
# - Transferred gifts always recycle at flat 80 coins (so MIRROR_BUTTERFLY bought at
#   80% = 1599 -> Legendary transfer 1500 + recycle 80 = 1580 < 1599, and free drops
#   cannot be laundered into 30% shop-price recycles via transfer).
# - Free drops and 3-to-1 crafted upgrades recycle by rarity (< 3x per tier).
# - Only directly shop-bought gifts recycle at 30% of base price (<< 80% min buy).
_RARITY_RECYCLE_SOURCES = frozenset(
    {"waifu", "bottle", "bot_gift", "checkin", "craft"}
)
FREE_DROP_RECYCLE_BY_RARITY: dict[int, int] = {
    int(GiftRarity.COMMON): 80,
    int(GiftRarity.ENCHANTED): 160,
    int(GiftRarity.RARE): 320,
    int(GiftRarity.EPIC): 500,
    int(GiftRarity.LEGENDARY): 800,
}
TRANSFER_RECYCLE_COINS = 80
SHOP_RECYCLE_RATE = 0.30
HYBRID_RECYCLE_COINS = 1200


def _pity_key(user_id: int) -> str:
    return f"gift_pity:{user_id}"


def _daily_drop_key(user_id: int) -> str:
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    return f"gift_activity_drop:{user_id}:{day}"


def _bot_return_gift_key(user_id: int) -> str:
    return f"gift_bot_return_cd:{user_id}"


def _transfer_out_day_key(user_id: int, day: str) -> str:
    return f"gift_xfer_out:{user_id}:{day}"


def _transfer_in_day_key(user_id: int, day: str) -> str:
    return f"gift_xfer_in:{user_id}:{day}"


def _transfer_bonus_day_key(user_id: int, day: str) -> str:
    return f"gift_xfer_bonus:{user_id}:{day}"


@dataclass(frozen=True)
class GiftUseResult:
    display_name: str
    rarity: int
    rarity_name: str
    emoji: str
    detail: str | None = None


@dataclass(frozen=True)
class GiftBuyResult:
    gift: GiftRow
    display_name: str
    rarity: int
    rarity_name: str
    emoji: str
    pity_count: int
    pity_triggered: bool
    price_paid: int
    discount_label: str | None = None


@dataclass(frozen=True)
class GiftTransferResult:
    gift: GiftRow
    display_name: str
    rarity: int
    rarity_name: str
    emoji: str
    bonus_coins_each: int
    already_transferred: bool = False


@dataclass(frozen=True)
class GiftRecycleResult:
    display_name: str
    rarity: int
    rarity_name: str
    emoji: str
    coins_refunded: int
    new_balance: int


@dataclass(frozen=True)
class CraftUpgradeOption:
    gift_id: GiftID
    display_name: str
    emoji: str
    from_rarity: int
    from_rarity_name: str
    to_rarity: int
    to_rarity_name: str
    owned_count: int
    required_count: int = CRAFT_UPGRADE_COST


@dataclass(frozen=True)
class CraftHybridOption:
    recipe: HybridRecipe
    result_display_name: str
    result_emoji: str
    ingredient_a_name: str
    ingredient_b_name: str
    has_a: bool
    has_b: bool

    @property
    def craftable(self) -> bool:
        return self.has_a and self.has_b


@dataclass(frozen=True)
class HerbariumEntry:
    gift_id: GiftID
    display_name: str
    emoji: str
    category: str
    description: str
    comment: str
    effect_scaling: str
    purchasable: bool
    price: int
    unlocked: bool
    in_bag: int
    sent_count: int
    max_rarity: int
    max_rarity_name: str


@dataclass(frozen=True)
class GiftOverview:
    coins: int
    base_affection: int
    discount_rate: float
    discount_label: str | None
    pity_count: int
    pity_hard_cap: int
    active_buffs: list[ActiveGiftBuff]
    recent_gift: RecentGiftEvent | None
    herbarium: list[HerbariumEntry]
    unlocked_count: int
    total_species: int
    upgrade_options: list[CraftUpgradeOption]
    hybrid_options: list[CraftHybridOption]


async def get_pity_count(user_id: int) -> int:
    val = await common.memttlcache.get(_pity_key(user_id), 0)
    return int(val or 0)


async def buy_gift(
    user_id: int,
    gift_id: GiftID,
    *,
    rng: random.Random | None = None,
) -> GiftBuyResult:
    """Purchase one catalog gift with affection discount and weighted rarity + pity."""
    async with _gift_op_lock:
        if gift_id not in ALL_GIFTS:
            raise ValueError("Gift not found")
        item = get_gift_by_id(gift_id)
        if not item.purchasable:
            raise ValueError("Gift is not purchasable")
        base_aff = await affection.get_base_affection(user_id)
        effective_price = compute_gift_price(item, base_aff)
        _, discount_label = get_shop_discount(base_aff)

        pity = await get_pity_count(user_id)
        rarity = roll_gift_rarity(pity, rng=rng)
        pity_triggered = pity >= PITY_HARD_CAP
        gift_entry = await database.buy_gift_for_user(
            user_id,
            gift_id,
            rarity=int(rarity),
            price_override=effective_price,
        )
        new_pity = 0 if rarity >= GiftRarity.RARE else pity + 1
        await common.memttlcache.set(_pity_key(user_id), new_pity, ttl=_PITY_CACHE_TTL)
        return GiftBuyResult(
            gift=gift_entry,
            display_name=get_display_name(gift_id),
            rarity=int(rarity),
            rarity_name=get_rarity_display_name(int(rarity)),
            emoji=item.emoji,
            pity_count=new_pity,
            pity_triggered=pity_triggered,
            price_paid=effective_price,
            discount_label=discount_label,
        )


async def send_gift_to_bot(user_id: int, gift_db_id: int) -> GiftUseResult:
    """Consume one of a user's gifts and apply its registered effect."""
    async with _gift_op_lock:
        return await _send_gift_to_bot(user_id, gift_db_id)


async def _send_gift_to_bot(user_id: int, gift_db_id: int) -> GiftUseResult:
    gift_item = await database.get_gift_by_db_id(gift_db_id)
    if gift_item is None:
        raise ValueError("Gift not found")
    if gift_item.owner_id != user_id:
        raise ValueError("This is not your gift")
    if gift_item.sent_to_bot:
        raise ValueError("Gift was already sent")
    try:
        gift_id = GiftID(gift_item.gift_id)
    except ValueError as e:
        raise ValueError("Unknown gift") from e
    if gift_id not in ALL_GIFTS:
        raise ValueError("Unknown gift")

    gift_def = get_gift_by_id(gift_id)
    detail = await apply_gift_effect(user_id, gift_item, gift_def)
    await database.mark_gift_as_sent(gift_db_id)
    from kmua.economy import service as economy_service

    await economy_service.record_quest_progress(user_id, "gift_action")
    return GiftUseResult(
        display_name=get_display_name(gift_def.id),
        rarity=gift_item.rarity,
        rarity_name=get_rarity_display_name(gift_item.rarity),
        emoji=gift_def.emoji,
        detail=detail,
    )


async def transfer_gift(
    from_user_id: int, to_user_id: int, gift_db_id: int
) -> GiftTransferResult:
    """Transfer an unsent gift to another user; Mirror Butterfly pays once per flower."""
    async with _gift_op_lock:
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        xfer_limit = app_config.gift_transfer_daily_limit
        out_key = _transfer_out_day_key(from_user_id, day)
        in_key = _transfer_in_day_key(to_user_id, day)
        out_cnt = int(await common.memttlcache.get(out_key, 0) or 0)
        in_cnt = int(await common.memttlcache.get(in_key, 0) or 0)
        if xfer_limit > 0 and (out_cnt >= xfer_limit or in_cnt >= xfer_limit):
            raise ValueError("Daily gift transfer limit reached")

        existing = await database.get_gift_by_db_id(gift_db_id)
        if existing is None:
            raise ValueError("Gift not found")
        try:
            gift_id = GiftID(existing.gift_id)
        except ValueError:
            gift_id = GiftID.OTHERWORLDLY_FLOWER
        gift_def = get_gift_by_id(gift_id)
        base_bonus = int(gift_def.effects.get("transfer_bonus_coins", 0))

        bonus_limit = app_config.gift_transfer_bonus_daily_limit
        sender_bonus_key = _transfer_bonus_day_key(from_user_id, day)
        target_bonus_key = _transfer_bonus_day_key(to_user_id, day)
        sender_bonus_cnt = int(await common.memttlcache.get(sender_bonus_key, 0) or 0)
        target_bonus_cnt = int(await common.memttlcache.get(target_bonus_key, 0) or 0)
        effective_bonus = base_bonus
        if (
            effective_bonus > 0
            and bonus_limit > 0
            and (sender_bonus_cnt >= bonus_limit or target_bonus_cnt >= bonus_limit)
        ):
            effective_bonus = 0

        transferred, bonus_each, already_transferred = (
            await database.transfer_gift_owner(
                gift_db_id,
                from_user_id,
                to_user_id,
                bonus_per_rarity=effective_bonus,
            )
        )
        if xfer_limit > 0:
            await common.memttlcache.set(out_key, out_cnt + 1, ttl=90_000)
            await common.memttlcache.set(in_key, in_cnt + 1, ttl=90_000)
        if bonus_each > 0 and bonus_limit > 0:
            await common.memttlcache.set(
                sender_bonus_key, sender_bonus_cnt + 1, ttl=90_000
            )
            await common.memttlcache.set(
                target_bonus_key, target_bonus_cnt + 1, ttl=90_000
            )
        from kmua.economy import service as economy_service

        await economy_service.record_quest_progress(from_user_id, "gift_action")
        return GiftTransferResult(
            gift=transferred,
            display_name=get_display_name(gift_def.id),
            rarity=int(transferred.rarity),
            rarity_name=get_rarity_display_name(int(transferred.rarity)),
            emoji=gift_def.emoji,
            bonus_coins_each=bonus_each,
            already_transferred=already_transferred,
        )


def compute_recycle_value(gift_row: GiftRow) -> int:
    """Compute coin refund for recycling an unsent gift (always non-arbitrageable)."""
    source = str(getattr(gift_row, "source", "shop") or "shop")
    rarity = max(int(GiftRarity.COMMON), min(int(GiftRarity.LEGENDARY), int(gift_row.rarity)))
    if source == "transfer":
        return TRANSFER_RECYCLE_COINS
    if source in _RARITY_RECYCLE_SOURCES:
        return FREE_DROP_RECYCLE_BY_RARITY.get(rarity, 80)
    try:
        gid = GiftID(str(gift_row.gift_id))
    except ValueError:
        return 50
    gdef = get_gift_by_id(gid)
    if source == "shop" and gdef.price > 0:
        return max(50, round(gdef.price * SHOP_RECYCLE_RATE))
    if source == "hybrid" and gid == GiftID.STARDUST_TUBEROSE:
        return HYBRID_RECYCLE_COINS
    return 50


async def recycle_gift(user_id: int, gift_db_id: int) -> GiftRecycleResult:
    """Atomically recycle one unsent gift in `user_id`'s bag for a coin refund."""
    async with _gift_op_lock:
        existing = await database.get_gift_by_db_id(gift_db_id)
        if existing is None:
            raise ValueError("Gift not found")
        if existing.owner_id != user_id:
            raise ValueError("This is not your gift")
        if existing.sent_to_bot:
            raise ValueError("Gift was already sent")
        refund = compute_recycle_value(existing)
        try:
            gid = GiftID(str(existing.gift_id))
        except ValueError:
            gid = GiftID.OTHERWORLDLY_FLOWER
        gdef = get_gift_by_id(gid)
        _, new_balance = await database.recycle_gift_for_user(
            user_id, gift_db_id, refund
        )
        from kmua.economy import service as economy_service

        await economy_service.record_quest_progress(user_id, "gift_action")
        return GiftRecycleResult(
            display_name=get_display_name(gdef.id),
            rarity=int(existing.rarity),
            rarity_name=get_rarity_display_name(int(existing.rarity)),
            emoji=gdef.emoji,
            coins_refunded=refund,
            new_balance=new_balance,
        )


async def maybe_grant_activity_gift(
    user_id: int,
    source: str,
    *,
    chance: float = 0.05,
    rng: random.Random | None = None,
) -> GiftRow | None:
    """Opt-in easter egg: occasionally drop a small gift from /waifu or /pickbottle.

    Strictly capped at 1 drop per UTC day across all activities so it can never
    be farmed or turned into a chore.
    """
    picker = rng or random
    if picker.random() >= chance:
        return None
    async with _gift_op_lock:
        drop_key = _daily_drop_key(user_id)
        if await common.memttlcache.get(drop_key):
            return None
        gift_id = picker.choice(SMALL_DROP_GIFT_POOL)
        rarity = picker.choices(
            [GiftRarity.COMMON, GiftRarity.ENCHANTED, GiftRarity.RARE],
            weights=[70.0, 25.0, 5.0],
            k=1,
        )[0]
        row = await database.add_gift_to_user(
            user_id, gift_id, rarity=int(rarity), source=source
        )
        await common.memttlcache.set(drop_key, True, ttl=86400)
        return row


async def grant_bot_return_gift(
    user_id: int,
    *,
    gift_id: GiftID | None = None,
    rng: random.Random | None = None,
) -> GiftRow:
    """Spontaneous small gift from the AI agent to `user_id` with strict guardrails.

    Guards against prompt-injection farming:
    - Requires permanent affection >= 20
    - Hard cooldown of 7 days per user
    - Limited to the small-gift whitelist (never credits or craft exclusives)
    - Rarity capped at RARE (mostly COMMON / ENCHANTED)
    """
    async with _gift_op_lock:
        base_aff = await affection.get_base_affection(user_id)
        if base_aff < _BOT_RETURN_GIFT_MIN_AFFECTION:
            raise ValueError(
                f"Affection too low for a return gift (need >= {_BOT_RETURN_GIFT_MIN_AFFECTION})"
            )
        cd_key = _bot_return_gift_key(user_id)
        if await common.memttlcache.get(cd_key):
            raise ValueError("Already gave this user a gift recently (7-day cooldown)")
        picker = rng or random
        chosen = gift_id if gift_id in SMALL_DROP_GIFT_POOL else picker.choice(
            SMALL_DROP_GIFT_POOL
        )
        rarity = picker.choices(
            [GiftRarity.COMMON, GiftRarity.ENCHANTED, GiftRarity.RARE],
            weights=[65.0, 28.0, 7.0],
            k=1,
        )[0]
        row = await database.add_gift_to_user(
            user_id, chosen, rarity=int(rarity), source="bot_gift"
        )
        await common.memttlcache.set(cd_key, True, ttl=_BOT_RETURN_GIFT_COOLDOWN)
        return row


async def craft_upgrade(
    user_id: int, gift_id: GiftID, from_rarity: int
) -> GiftRow:
    """Fuse 3 identical unsent gifts of `from_rarity` into 1 of `from_rarity + 1`."""
    async with _gift_op_lock:
        if gift_id not in ALL_GIFTS:
            raise ValueError("Unknown gift")
        if from_rarity < int(GiftRarity.COMMON) or from_rarity >= int(
            GiftRarity.LEGENDARY
        ):
            raise ValueError("This rarity cannot be upgraded further")
        bag = await database.get_all_user_gifts(user_id, sent=False)
        matching = [
            g for g in bag if g.gift_id == str(gift_id) and g.rarity == from_rarity
        ]
        if len(matching) < CRAFT_UPGRADE_COST:
            raise ValueError(
                f"Need {CRAFT_UPGRADE_COST} identical gifts of this rarity to upgrade"
            )
        to_consume = [g.id for g in matching[:CRAFT_UPGRADE_COST]]
        minted = await database.consume_and_mint_gift(
            user_id,
            to_consume,
            gift_id,
            from_rarity + 1,
            source="craft",
        )
        from kmua.economy import service as economy_service

        await economy_service.record_quest_progress(user_id, "gift_action")
        await economy_service.unlock_milestone(user_id, "first_craft")
        return minted


async def craft_hybrid(
    user_id: int,
    recipe_id: str,
    *,
    rng: random.Random | None = None,
) -> GiftRow:
    """Cross-breed two RARE+ gifts according to `recipe_id` into a hidden legend flower."""
    async with _gift_op_lock:
        recipe = HYBRID_RECIPES.get(recipe_id)
        if recipe is None:
            raise ValueError("Unknown hybrid recipe")
        bag = await database.get_all_user_gifts(user_id, sent=False)
        cands_a = sorted(
            (
                g
                for g in bag
                if g.gift_id == str(recipe.ingredient_a)
                and g.rarity >= int(recipe.min_rarity)
            ),
            key=lambda g: (g.rarity, g.id),
        )
        cands_b = sorted(
            (
                g
                for g in bag
                if g.gift_id == str(recipe.ingredient_b)
                and g.rarity >= int(recipe.min_rarity)
            ),
            key=lambda g: (g.rarity, g.id),
        )
        if not cands_a or not cands_b:
            raise ValueError("Missing required high-rarity flowers for hybridization")
        pick_a = cands_a[0]
        pick_b = next((g for g in cands_b if g.id != pick_a.id), None)
        if pick_b is None:
            raise ValueError("Missing required high-rarity flowers for hybridization")

        avg_rarity = math.ceil((pick_a.rarity + pick_b.rarity) / 2)
        picker = rng or random
        if (
            avg_rarity < int(GiftRarity.LEGENDARY)
            and picker.random() < recipe.breakthrough_chance
        ):
            avg_rarity += 1
        final_rarity = min(
            int(GiftRarity.LEGENDARY), max(int(recipe.min_rarity), avg_rarity)
        )
        minted = await database.consume_and_mint_gift(
            user_id,
            [pick_a.id, pick_b.id],
            recipe.result_gift_id,
            final_rarity,
            source="hybrid",
        )
        from kmua.economy import service as economy_service

        await economy_service.record_quest_progress(user_id, "gift_action")
        await economy_service.unlock_milestone(user_id, "first_hybrid")
        return minted


async def list_craft_options(
    user_id: int,
) -> tuple[list[CraftUpgradeOption], list[CraftHybridOption]]:
    bag = await database.get_all_user_gifts(user_id, sent=False)
    counts: Counter[tuple[str, int]] = Counter((g.gift_id, g.rarity) for g in bag)
    upgrades: list[CraftUpgradeOption] = []
    for (gid_str, rarity), cnt in sorted(
        counts.items(), key=lambda x: (x[0][0], x[0][1])
    ):
        if cnt < CRAFT_UPGRADE_COST or rarity >= int(GiftRarity.LEGENDARY):
            continue
        try:
            gid = GiftID(gid_str)
        except ValueError:
            continue
        if gid not in ALL_GIFTS:
            continue
        gdef = get_gift_by_id(gid)
        upgrades.append(
            CraftUpgradeOption(
                gift_id=gid,
                display_name=get_display_name(gid),
                emoji=gdef.emoji,
                from_rarity=rarity,
                from_rarity_name=get_rarity_display_name(rarity),
                to_rarity=rarity + 1,
                to_rarity_name=get_rarity_display_name(rarity + 1),
                owned_count=cnt,
            )
        )

    hybrids: list[CraftHybridOption] = []
    for recipe in HYBRID_RECIPES.values():
        has_a = any(
            g.gift_id == str(recipe.ingredient_a) and g.rarity >= int(recipe.min_rarity)
            for g in bag
        )
        has_b = any(
            g.gift_id == str(recipe.ingredient_b) and g.rarity >= int(recipe.min_rarity)
            for g in bag
        )
        res_def = get_gift_by_id(recipe.result_gift_id)
        hybrids.append(
            CraftHybridOption(
                recipe=recipe,
                result_display_name=get_display_name(recipe.result_gift_id),
                result_emoji=res_def.emoji,
                ingredient_a_name=get_display_name(recipe.ingredient_a),
                ingredient_b_name=get_display_name(recipe.ingredient_b),
                has_a=has_a,
                has_b=has_b,
            )
        )
    return upgrades, hybrids


async def get_herbarium(user_id: int) -> list[HerbariumEntry]:
    stats = await database.get_user_herbarium_stats(user_id)
    user_data = await database.get_user_by_id(user_id)
    persisted = (
        user_data.user_config.herbarium_unlocked if user_data is not None else {}
    )
    entries: list[HerbariumEntry] = []
    for item in list_all_gifts():
        gid_str = str(item.id)
        row = stats.get(gid_str)
        saved_r = int(persisted.get(gid_str, 0) or 0)
        unlocked = row is not None or saved_r > 0
        max_r = max(row["max_rarity"] if row else 0, saved_r)
        entries.append(
            HerbariumEntry(
                gift_id=item.id,
                display_name=get_display_name(item.id),
                emoji=item.emoji,
                category=str(item.category),
                description=item.description,
                comment=item.comment,
                effect_scaling=item.effect_scaling,
                purchasable=item.purchasable,
                price=item.price,
                unlocked=unlocked,
                in_bag=row["in_bag"] if row else 0,
                sent_count=row["sent_count"] if row else 0,
                max_rarity=max_r,
                max_rarity_name=get_rarity_display_name(max_r) if max_r > 0 else "",
            )
        )
    return entries


async def get_gift_overview(user_id: int) -> GiftOverview:
    user_cfg = await database.get_user_config(user_id)
    base_aff = int(user_cfg.affection)
    discount_rate, discount_label = get_shop_discount(base_aff)
    pity = await get_pity_count(user_id)
    buffs = await get_active_buffs(user_id)
    recent = await get_recent_gift(user_id)
    herbarium = await get_herbarium(user_id)
    upgrades, hybrids = await list_craft_options(user_id)
    unlocked = sum(1 for e in herbarium if e.unlocked)
    return GiftOverview(
        coins=user_cfg.coins,
        base_affection=base_aff,
        discount_rate=discount_rate,
        discount_label=discount_label,
        pity_count=pity,
        pity_hard_cap=PITY_HARD_CAP + 1,
        active_buffs=buffs,
        recent_gift=recent,
        herbarium=herbarium,
        unlocked_count=unlocked,
        total_species=len(herbarium),
        upgrade_options=upgrades,
        hybrid_options=hybrids,
    )


def format_gift_label(gift_id: GiftID | str, rarity: int) -> str:
    try:
        gid = GiftID(str(gift_id))
        gdef = get_gift_by_id(gid)
        name = get_display_name(gid)
        emoji = gdef.emoji
    except ValueError:
        name = str(gift_id)
        emoji = "🌸"
    return f"{get_rarity_emoji(rarity)} {get_rarity_display_name(rarity)}·{emoji}{name}"


__all__ = [
    "CraftHybridOption",
    "CraftUpgradeOption",
    "FREE_DROP_RECYCLE_BY_RARITY",
    "GiftBuyResult",
    "GiftOverview",
    "GiftRecycleResult",
    "GiftTransferResult",
    "GiftUseResult",
    "HYBRID_RECYCLE_COINS",
    "HerbariumEntry",
    "SHOP_RECYCLE_RATE",
    "TRANSFER_RECYCLE_COINS",
    "buy_gift",
    "compute_recycle_value",
    "craft_hybrid",
    "craft_upgrade",
    "format_gift_label",
    "get_gift_overview",
    "get_herbarium",
    "get_pity_count",
    "grant_bot_return_gift",
    "list_craft_options",
    "maybe_grant_activity_gift",
    "recycle_gift",
    "send_gift_to_bot",
    "transfer_gift",
]
