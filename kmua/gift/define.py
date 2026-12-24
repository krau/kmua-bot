from __future__ import annotations

import random
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Any


class GiftRarity(IntEnum):
    COMMON = 1
    ENCHANTED = 2
    RARE = 3
    EPIC = 4
    LEGENDARY = 5


RARETY_DISPLAY_NAMES: dict[GiftRarity, str] = {
    GiftRarity.COMMON: "凡芽",
    GiftRarity.ENCHANTED: "灵植",
    GiftRarity.RARE: "仪花",
    GiftRarity.EPIC: "秘种",
    GiftRarity.LEGENDARY: "禁华",
}

RARITY_EMOJIS: dict[GiftRarity, str] = {
    GiftRarity.COMMON: "🌱",
    GiftRarity.ENCHANTED: "🌿",
    GiftRarity.RARE: "🌸",
    GiftRarity.EPIC: "🪻",
    GiftRarity.LEGENDARY: "🌺",
}

RARITY_BASE_WEIGHTS: dict[GiftRarity, float] = {
    GiftRarity.COMMON: 45.0,
    GiftRarity.ENCHANTED: 30.0,
    GiftRarity.RARE: 15.0,
    GiftRarity.EPIC: 7.5,
    GiftRarity.LEGENDARY: 2.5,
}

# Soft pity for high-tier (RARE+) rolls: boosted from roll #5, guaranteed on roll #8.
PITY_SOFT_START = 4
PITY_HARD_CAP = 7
CRAFT_UPGRADE_COST = 3

# High-affection shop discount tiers (evaluated against permanent DB affection).
DISCOUNT_TIERS: tuple[tuple[int, float, str], ...] = (
    (150, 0.8, "好感≥150 享 8 折"),
    (50, 0.9, "好感≥50 享 9 折"),
)


def get_shop_discount(base_affection: int) -> tuple[float, str | None]:
    """Return `(multiplier, label)` for permanent affection shop discounts."""
    for threshold, rate, label in DISCOUNT_TIERS:
        if base_affection >= threshold:
            return rate, label
    return 1.0, None


def compute_gift_price(gift_item: Gift, base_affection: int) -> int:
    """Compute effective coin price for `gift_item` after affection discount."""
    if gift_item.price <= 0:
        return 0
    rate, _ = get_shop_discount(base_affection)
    return max(1, round(gift_item.price * rate))


def get_rarity_display_name(rarity: int) -> str:
    try:
        rarity_enum = GiftRarity(rarity)
    except ValueError:
        return "未知"
    return RARETY_DISPLAY_NAMES.get(rarity_enum, "未知")


def get_rarity_emoji(rarity: int) -> str:
    try:
        rarity_enum = GiftRarity(rarity)
    except ValueError:
        return "❓"
    return RARITY_EMOJIS.get(rarity_enum, "❓")


def roll_gift_rarity(
    pity_count: int = 0, *, rng: random.Random | None = None
) -> GiftRarity:
    """Roll a weighted gift rarity with soft/hard pity for RARE+ (仪花及以上)."""
    picker = rng or random
    if pity_count >= PITY_HARD_CAP:
        return picker.choices(
            [GiftRarity.RARE, GiftRarity.EPIC, GiftRarity.LEGENDARY],
            weights=[60.0, 30.0, 10.0],
            k=1,
        )[0]

    weights = dict(RARITY_BASE_WEIGHTS)
    if pity_count >= PITY_SOFT_START:
        boost = (pity_count - PITY_SOFT_START + 1) * 8.0
        weights[GiftRarity.COMMON] = max(10.0, weights[GiftRarity.COMMON] - boost)
        weights[GiftRarity.ENCHANTED] = max(
            10.0, weights[GiftRarity.ENCHANTED] - boost * 0.5
        )
        weights[GiftRarity.RARE] += boost * 0.9
        weights[GiftRarity.EPIC] += boost * 0.45
        weights[GiftRarity.LEGENDARY] += boost * 0.15

    rarities = list(weights.keys())
    return picker.choices(rarities, weights=[weights[r] for r in rarities], k=1)[0]


class GiftCategory(StrEnum):
    BOND = "bond"
    RITUAL = "ritual"
    SOCIAL = "social"
    ENERGY = "energy"
    LEGEND = "legend"


CATEGORY_DISPLAY_NAMES: dict[GiftCategory, str] = {
    GiftCategory.BOND: "好感",
    GiftCategory.RITUAL: "实用",
    GiftCategory.SOCIAL: "送人",
    GiftCategory.ENERGY: "额度",
    GiftCategory.LEGEND: "合成限定",
}


class GiftID(StrEnum):
    AMARANTH_HEART_LAMP = "amaranth_heart_lamp"
    FIREFLY_WIND_CHIME = "firefly_wind_chime"
    LUCKY_CLOVER = "lucky_clover"
    MIRROR_BUTTERFLY = "mirror_butterfly"
    VOW_LOTUS_SEAL = "vow_lotus_seal"
    FROST_FLOWER_WHISPER = "frost_flower_whisper"
    DAWN_BELL_HERB = "dawn_bell_herb"
    SEVERED_GRASS_SILENCE = "severed_grass_silence"
    AMBER_TIME_DEW = "amber_time_dew"
    STARDUST_TUBEROSE = "stardust_tuberose"
    OTHERWORLDLY_FLOWER = "otherworldly_flower"


GIFT_DISPLAY_NAMES: dict[GiftID, str] = {
    GiftID.AMARANTH_HEART_LAMP: "苋色心灯",
    GiftID.FIREFLY_WIND_CHIME: "小风铃",
    GiftID.LUCKY_CLOVER: "幸运草",
    GiftID.MIRROR_BUTTERFLY: "双生花",
    GiftID.VOW_LOTUS_SEAL: "誓印之莲",
    GiftID.FROST_FLOWER_WHISPER: "低语霜花",
    GiftID.DAWN_BELL_HERB: "晓钟之草",
    GiftID.SEVERED_GRASS_SILENCE: "默断之草",
    GiftID.AMBER_TIME_DEW: "糖霜蜜露",
    GiftID.STARDUST_TUBEROSE: "夜光花",
    GiftID.OTHERWORLDLY_FLOWER: "异界之花",
}


def get_display_name(gift_id: GiftID) -> str:
    return GIFT_DISPLAY_NAMES.get(gift_id, "Otherworldly Flower")


@dataclass(frozen=True)
class Gift:
    id: GiftID
    description: str
    price: int
    effects: dict[str, Any]
    consumable: bool = True
    comment: str = ""
    emoji: str = "🌸"
    category: GiftCategory = GiftCategory.RITUAL
    purchasable: bool = True
    effect_scaling: str = ""


ALL_GIFTS: dict[GiftID, Gift] = {
    GiftID.AMARANTH_HEART_LAMP: Gift(
        id=GiftID.AMARANTH_HEART_LAMP,
        description="灯火未央，心之所向；苋色如霞，暖意绵长",
        price=983,
        effects={"add_affection": 80, "duration": 1800},
        consumable=True,
        comment="短暂大幅提升好感度（不影响永久好感记录）",
        emoji="🏮",
        category=GiftCategory.BOND,
        purchasable=True,
        effect_scaling="临时好感 +80×品阶，持续 30×品阶 分钟",
    ),
    GiftID.FIREFLY_WIND_CHIME: Gift(
        id=GiftID.FIREFLY_WIND_CHIME,
        description="挂在窗边的小风铃，叮当一声让人心情变好",
        price=1277,
        effects={"affection_change": 12},
        consumable=True,
        comment="永久增加好感度（每日礼物永久好感共享上限），下次聊天 kmua 会记得你送过它",
        emoji="🎐",
        category=GiftCategory.BOND,
        purchasable=True,
        effect_scaling="永久好感基础增量 +12×品阶",
    ),
    GiftID.LUCKY_CLOVER: Gift(
        id=GiftID.LUCKY_CLOVER,
        description="难得一见的四叶小草，带着一点顺手的小运气",
        price=1499,
        effects={
            "free_bottle_charges": 1,
            "duration": 86400,
            "affection_change": 5,
        },
        consumable=True,
        comment="24 小时内扔/捞漂流瓶免硬币（按品阶 1~5 次），并小幅加好感",
        emoji="🍀",
        category=GiftCategory.RITUAL,
        purchasable=True,
        effect_scaling="漂流瓶免币 1×品阶 次（24h），永久好感 +5",
    ),
    GiftID.MIRROR_BUTTERFLY: Gift(
        id=GiftID.MIRROR_BUTTERFLY,
        description="一茎两朵的小花，首次转赠给群友时双方都能分到硬币奖励",
        price=1999,
        effects={"affection_change": 10, "transfer_bonus_coins": 150},
        consumable=True,
        comment="首次转赠给群友时双方各得硬币奖励；送给 kmua 也能加好感",
        emoji="🦋",
        category=GiftCategory.SOCIAL,
        purchasable=True,
        effect_scaling="首次转赠双方各得 150×品阶 硬币；送 kmua 永久好感 +10×品阶",
    ),
    GiftID.VOW_LOTUS_SEAL: Gift(
        id=GiftID.VOW_LOTUS_SEAL,
        description="以莲为誓，心如止水；愿君安然，无惧风浪",
        price=2473,
        effects={
            "duration": 7200,
            "stability_by_rarity": {1: 0.60, 2: 0.50, 3: 0.40, 4: 0.30, 5: 0.20},
        },
        consumable=True,
        comment="一段时间内大幅降低好感度波动",
        emoji="🪷",
        category=GiftCategory.RITUAL,
        purchasable=True,
        effect_scaling="波动幅度缩至 60% / 50% / 40% / 30% / 20%，持续 2×品阶 小时",
    ),
    GiftID.FROST_FLOWER_WHISPER: Gift(
        id=GiftID.FROST_FLOWER_WHISPER,
        description="花开静谧，心亦无声；洞悉万籁，以观人心",
        price=3701,
        effects={},
        consumable=True,
        comment="查看 kmua 当前对你的记忆、亲密度和活跃排名",
        emoji="❄️",
        category=GiftCategory.RITUAL,
        purchasable=True,
        effect_scaling="仪花+额外显示好感数值与生效效果；禁华附带图鉴统计",
    ),
    GiftID.SEVERED_GRASS_SILENCE: Gift(
        id=GiftID.SEVERED_GRASS_SILENCE,
        description="花色褪尽，草根断离；记忆并非被抹去，只是再也无人能够指认它曾经存在",
        price=4721,
        effects={"rebirth_duration": 3600, "rebirth_boost": 1.5},
        consumable=True,
        comment="清空 kmua 对你的印象记忆",
        emoji="🌾",
        category=GiftCategory.RITUAL,
        purchasable=True,
        effect_scaling="仪花+同步清空私聊上下文；禁华附带 1 小时好感 +50% 加速",
    ),
    GiftID.AMBER_TIME_DEW: Gift(
        id=GiftID.AMBER_TIME_DEW,
        description="甜甜的一小瓶花蜜，可以换成个人 AI 对话额度",
        price=12007,
        effects={"credits_by_rarity": {1: 10, 2: 18, 3: 28, 4: 42, 5: 60}},
        consumable=True,
        comment="兑换个人 AI 额度（credits），每周最多用 2 次、上限 80",
        emoji="🍯",
        category=GiftCategory.ENERGY,
        purchasable=True,
        effect_scaling="按品阶兑换 10 / 18 / 28 / 42 / 60 AI credits",
    ),
    GiftID.DAWN_BELL_HERB: Gift(
        id=GiftID.DAWN_BELL_HERB,
        description="晓钟一响，夜障皆消；草叶拂霜，晨光不灭",
        price=15013,
        effects={
            "unblock": True,
            "immune_duration": 1800,
            "legendary_heal": 25,
            "cooldown_seconds": 86400,
        },
        consumable=True,
        comment="解除 AI 拉黑并在一段时间内免疫拉黑（每天限用 1 次）",
        emoji="🔔",
        category=GiftCategory.RITUAL,
        purchasable=True,
        effect_scaling="免疫拉黑 30×品阶 分钟；禁华额外回复少量好感；每天限用 1 次",
    ),
    GiftID.STARDUST_TUBEROSE: Gift(
        id=GiftID.STARDUST_TUBEROSE,
        description="把两株高阶花合在一起才能种出的稀有夜光花",
        price=0,
        effects={
            "affection_change": 20,
            "add_affection": 100,
            "duration": 7200,
            "credits_per_rarity": 10,
        },
        consumable=True,
        comment="合成限定！同时加永久好感、临时好感，并附赠 AI 额度",
        emoji="✨",
        category=GiftCategory.LEGEND,
        purchasable=False,
        effect_scaling="永久好感 +20×阶、临时好感 +100×阶(2h)、AI credits +10×阶",
    ),
}

OTHERWORLDLY_FLOWER = Gift(
    id=GiftID.OTHERWORLDLY_FLOWER,
    description="本不应存在于此的花朵",
    price=9973,
    effects={},
    consumable=True,
    comment="异常礼物，不应出现",
    emoji="🥀",
    category=GiftCategory.RITUAL,
    purchasable=False,
)


@dataclass(frozen=True)
class HybridRecipe:
    id: str
    name: str
    description: str
    ingredient_a: GiftID
    ingredient_b: GiftID
    min_rarity: GiftRarity
    result_gift_id: GiftID
    breakthrough_chance: float = 0.2


HYBRID_RECIPES: dict[str, HybridRecipe] = {
    "starlight_blossom": HybridRecipe(
        id="starlight_blossom",
        name="夜光花配方 A",
        description="用仪花及以上的「苋色心灯」+「低语霜花」合成夜光花",
        ingredient_a=GiftID.AMARANTH_HEART_LAMP,
        ingredient_b=GiftID.FROST_FLOWER_WHISPER,
        min_rarity=GiftRarity.RARE,
        result_gift_id=GiftID.STARDUST_TUBEROSE,
        breakthrough_chance=0.25,
    ),
    "astral_dew": HybridRecipe(
        id="astral_dew",
        name="夜光花配方 B",
        description="用仪花及以上的「小风铃」+「糖霜蜜露」合成夜光花",
        ingredient_a=GiftID.FIREFLY_WIND_CHIME,
        ingredient_b=GiftID.AMBER_TIME_DEW,
        min_rarity=GiftRarity.RARE,
        result_gift_id=GiftID.STARDUST_TUBEROSE,
        breakthrough_chance=0.25,
    ),
}

# Small-gift whitelist for spontaneous drops (/waifu, /pickbottle) and bot return gifts.
SMALL_DROP_GIFT_POOL: tuple[GiftID, ...] = (
    GiftID.FIREFLY_WIND_CHIME,
    GiftID.LUCKY_CLOVER,
    GiftID.AMARANTH_HEART_LAMP,
    GiftID.MIRROR_BUTTERFLY,
)


def get_gift_by_id(gift_id: GiftID) -> Gift:
    gift = ALL_GIFTS.get(gift_id)
    if gift is None:
        return OTHERWORLDLY_FLOWER
    return gift


def list_all_gifts() -> list[Gift]:
    return list(ALL_GIFTS.values())


def list_shop_gifts() -> list[Gift]:
    return [g for g in ALL_GIFTS.values() if g.purchasable]


def list_affordable_gifts(coins: int, base_affection: int = 0) -> list[Gift]:
    return [
        g
        for g in ALL_GIFTS.values()
        if g.purchasable and compute_gift_price(g, base_affection) <= coins
    ]


def list_hybrid_recipes() -> list[HybridRecipe]:
    return list(HYBRID_RECIPES.values())
