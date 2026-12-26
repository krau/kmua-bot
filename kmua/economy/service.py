"""Active coin-earning services: 7-day check-in, daily light quests, and milestones.

All progress and claim state lives inside `UserData.config` (persisted in SQL)
and is mutated atomically under `@with_tx` + per-event-loop locks, so rewards
cannot be double-claimed under concurrency or reset by cache restarts.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from kmua import common, database
from kmua.database.db import with_tx
from kmua.database.models import Gift as GiftRow
from kmua.database.models import UserData
from kmua.gift.define import ALL_GIFTS, SMALL_DROP_GIFT_POOL, GiftRarity
from kmua.logger import logger

# 7-day check-in streak ladder (coins per day). Day 7 also grants a free small gift.
CHECKIN_REWARDS: tuple[int, ...] = (120, 140, 200, 160, 180, 200, 500)

FULL_CLEAR_KEY = "__all_clear__"
FULL_CLEAR_REQUIRED = 2
FULL_CLEAR_BONUS = 200


@dataclass(frozen=True)
class QuestDef:
    key: str
    title: str
    hint: str
    target: int
    reward: int


DAILY_QUEST_DEFS: dict[str, QuestDef] = {
    "waifu": QuestDef(
        key="waifu",
        title="抽一次今日老婆",
        hint="在群里使用 /waifu",
        target=1,
        reward=120,
    ),
    "bottle_reply": QuestDef(
        key="bottle_reply",
        title="认真回复 1 个漂流瓶",
        hint="使用 /pickbottle 并回复他人瓶子（≥4字或媒体）",
        target=1,
        reward=150,
    ),
    "chat_msg": QuestDef(
        key="chat_msg",
        title="在活跃群聊满 5 句有效消息",
        hint="≥5人超级群正常发言（每 30 秒计 1 次）",
        target=5,
        reward=120,
    ),
    "qquiz_win": QuestDef(
        key="qquiz_win",
        title="猜中 1 道语录作者",
        hint="使用 /qquiz 玩群语录猜猜",
        target=1,
        reward=150,
    ),
    "gift_action": QuestDef(
        key="gift_action",
        title="送出、合成或回收 1 次礼物",
        hint="在 /gift 背包或合成页操作",
        target=1,
        reward=120,
    ),
}
_DAILY_QUEST_SLOTS = 3


@dataclass(frozen=True)
class MilestoneDef:
    id: str
    title: str
    description: str
    reward: int


MILESTONE_DEFS: tuple[MilestoneDef, ...] = (
    MilestoneDef("first_waifu", "初遇今日老婆", "首次在群里抽到今日老婆", 300),
    MilestoneDef("first_bottle_reply", "漂流回信", "首次回复他人的漂流瓶", 300),
    MilestoneDef("first_qquiz", "语录侦探", "首次答对 1 道语录猜作者", 300),
    MilestoneDef("first_craft", "花艺进阶", "首次完成 3 合 1 礼物升阶", 500),
    MilestoneDef("first_hybrid", "夜光初绽", "首次合成限定✨夜光花", 800),
    MilestoneDef("first_marry", "喜结良缘", "首次在群内成功结婚", 500),
    MilestoneDef("book_3", "花房新手", "礼物图鉴解锁 3 种", 500),
    MilestoneDef("book_5", "花房园丁", "礼物图鉴解锁 5 种", 1000),
    MilestoneDef("book_8", "花房收藏家", "礼物图鉴解锁 8 种", 2000),
    MilestoneDef(
        "book_all",
        "全图鉴大师",
        f"集齐全部 {len(ALL_GIFTS)} 种礼物图鉴",
        4000,
    ),
)
_MILESTONE_BY_ID: dict[str, MilestoneDef] = {m.id: m for m in MILESTONE_DEFS}


@dataclass(frozen=True)
class CheckinResult:
    already_checked_in: bool
    streak: int
    coins_granted: int
    new_balance: int
    bonus_gift: GiftRow | None = None


@dataclass(frozen=True)
class QuestStatus:
    quest: QuestDef
    progress: int
    completed: bool
    claimed: bool


@dataclass(frozen=True)
class QuestClaimResult:
    claimed_titles: tuple[str, ...]
    full_clear_claimed: bool
    coins_granted: int
    new_balance: int


@dataclass(frozen=True)
class MilestoneStatus:
    milestone: MilestoneDef
    unlocked: bool
    claimed: bool


@dataclass(frozen=True)
class MilestoneClaimResult:
    claimed_titles: tuple[str, ...]
    coins_granted: int
    new_balance: int


@dataclass(frozen=True)
class EarnOverview:
    coins: int
    checked_in_today: bool
    streak: int
    next_checkin_reward: int
    quests: tuple[QuestStatus, ...]
    completed_quest_count: int
    full_clear_ready: bool
    full_clear_claimed: bool
    claimable_quest_coins: int
    milestones: tuple[MilestoneStatus, ...]
    claimable_milestone_count: int
    claimable_milestone_coins: int


def _today_utc(today: date | None = None) -> date:
    return today if today is not None else datetime.now(UTC).date()


def get_daily_quests_for_user(
    user_id: int, day_str: str | None = None
) -> tuple[QuestDef, ...]:
    """Deterministically pick 3 daily quests for `(user_id, day_str)`."""
    day = day_str or _today_utc().isoformat()
    digest = hashlib.sha256(f"kmua_quests:{user_id}:{day}".encode()).digest()
    seed = int.from_bytes(digest[:8], "big")
    rng = random.Random(seed)
    all_defs = list(DAILY_QUEST_DEFS.values())
    chosen = rng.sample(all_defs, k=min(_DAILY_QUEST_SLOTS, len(all_defs)))
    return tuple(chosen)


def _normalize_daily_quest_state(raw: dict[str, Any], day_str: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("day") != day_str:
        return {"day": day_str, "progress": {}, "claimed": []}
    prog = raw.get("progress")
    claimed = raw.get("claimed")
    return {
        "day": day_str,
        "progress": dict(prog) if isinstance(prog, dict) else {},
        "claimed": [str(x) for x in claimed if isinstance(x, str)]
        if isinstance(claimed, list)
        else [],
    }


def _is_human_user(user_data: UserData | None) -> bool:
    return bool(
        user_data is not None
        and user_data.id > 0
        and user_data.is_real_user
        and not user_data.is_bot
    )


async def daily_checkin(
    user_id: int,
    *,
    today: date | None = None,
    rng: random.Random | None = None,
) -> CheckinResult:
    """Perform once-per-UTC-day active check-in with 7-day streak ladder."""
    cur_date = _today_utc(today)
    today_str = cur_date.isoformat()
    yesterday_str = (cur_date - timedelta(days=1)).isoformat()

    async with database.user_config_lock(user_id):
        return await _daily_checkin_tx(
            user_id=user_id,
            today_str=today_str,
            yesterday_str=yesterday_str,
            rng=rng,
        )


@with_tx
async def _daily_checkin_tx(
    *,
    user_id: int,
    today_str: str,
    yesterday_str: str,
    rng: random.Random | None = None,
    session: AsyncSession | None = None,
) -> CheckinResult:
    assert session is not None
    user_data = await session.get(UserData, user_id, with_for_update=True)
    if not _is_human_user(user_data):
        raise ValueError("User not found")
    assert user_data is not None

    cfg = user_data.user_config
    if cfg.checkin_last_day == today_str:
        return CheckinResult(
            already_checked_in=True,
            streak=max(1, cfg.checkin_streak),
            coins_granted=0,
            new_balance=cfg.coins,
            bonus_gift=None,
        )

    if cfg.checkin_last_day == yesterday_str and cfg.checkin_streak > 0:
        new_streak = (cfg.checkin_streak % len(CHECKIN_REWARDS)) + 1
    else:
        new_streak = 1

    reward = CHECKIN_REWARDS[new_streak - 1]
    cfg.checkin_last_day = today_str
    cfg.checkin_streak = new_streak
    cfg.coins += reward
    user_data.user_config = cfg

    bonus_gift: GiftRow | None = None
    if new_streak == len(CHECKIN_REWARDS):
        picker = rng or random
        gift_id = picker.choice(SMALL_DROP_GIFT_POOL)
        rarity = picker.choices(
            [GiftRarity.COMMON, GiftRarity.ENCHANTED, GiftRarity.RARE],
            weights=[50.0, 35.0, 15.0],
            k=1,
        )[0]
        bonus_gift = await database.add_gift_to_user(
            user_id,
            gift_id,
            rarity=int(rarity),
            source="checkin",
            session=session,
        )

    await session.flush()
    return CheckinResult(
        already_checked_in=False,
        streak=new_streak,
        coins_granted=reward,
        new_balance=cfg.coins,
        bonus_gift=bonus_gift,
    )


async def record_quest_progress(
    user_id: int,
    quest_key: str,
    *,
    delta: int = 1,
    min_interval_seconds: int = 0,
    today: date | None = None,
) -> bool:
    """Increment today's quest progress if `quest_key` is active for `user_id`.

    Hot-path friendly: immediately returns False in O(1) CPU if `quest_key` is
    not in today's 3 quests, already completed, or still within cooldown.
    """
    if user_id <= 0 or delta <= 0 or quest_key not in DAILY_QUEST_DEFS:
        return False
    day_str = _today_utc(today).isoformat()
    todays_quests = get_daily_quests_for_user(user_id, day_str)
    quest_def = next((q for q in todays_quests if q.key == quest_key), None)
    if quest_def is None:
        return False

    done_cache_key = f"quest_done:{user_id}:{day_str}:{quest_key}"
    if await common.memttlcache.get(done_cache_key):
        return False

    cd_cache_key = f"quest_cd:{user_id}:{quest_key}"
    if min_interval_seconds > 0 and await common.memttlcache.get(cd_cache_key):
        return False

    try:
        async with database.user_config_lock(user_id):
            if await common.memttlcache.get(done_cache_key):
                return False
            if min_interval_seconds > 0 and await common.memttlcache.get(cd_cache_key):
                return False
            updated, reached_target = await _record_quest_progress_tx(
                user_id=user_id,
                day_str=day_str,
                quest_key=quest_key,
                target=quest_def.target,
                delta=delta,
            )
            if updated and min_interval_seconds > 0:
                await common.memttlcache.set(
                    cd_cache_key, True, ttl=min_interval_seconds
                )
            if reached_target:
                await common.memttlcache.set(done_cache_key, True, ttl=90_000)
            return updated
    except Exception as e:
        logger.debug(
            f"economy: record_quest_progress({quest_key}) skipped for {user_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        return False


@with_tx
async def _record_quest_progress_tx(
    *,
    user_id: int,
    day_str: str,
    quest_key: str,
    target: int,
    delta: int,
    session: AsyncSession | None = None,
) -> tuple[bool, bool]:
    assert session is not None
    user_data = await session.get(UserData, user_id, with_for_update=True)
    if not _is_human_user(user_data):
        return False, False
    assert user_data is not None

    cfg = user_data.user_config
    state = _normalize_daily_quest_state(cfg.daily_quests, day_str)
    cur = max(0, int(state["progress"].get(quest_key, 0) or 0))
    if cur >= target:
        return False, True
    nxt = min(target, cur + delta)
    state["progress"][quest_key] = nxt
    cfg.daily_quests = state
    user_data.user_config = cfg
    await session.flush()
    return True, nxt >= target


async def claim_all_completed_quests(
    user_id: int, *, today: date | None = None
) -> QuestClaimResult:
    """Atomically claim all completed-but-unclaimed daily quests + full-clear bonus."""
    day_str = _today_utc(today).isoformat()
    async with database.user_config_lock(user_id):
        return await _claim_all_completed_quests_tx(user_id=user_id, day_str=day_str)


@with_tx
async def _claim_all_completed_quests_tx(
    *,
    user_id: int,
    day_str: str,
    session: AsyncSession | None = None,
) -> QuestClaimResult:
    assert session is not None
    user_data = await session.get(UserData, user_id, with_for_update=True)
    if not _is_human_user(user_data):
        raise ValueError("User not found")
    assert user_data is not None

    cfg = user_data.user_config
    state = _normalize_daily_quest_state(cfg.daily_quests, day_str)
    claimed_set = set(state["claimed"])
    todays = get_daily_quests_for_user(user_id, day_str)

    newly_claimed: list[str] = []
    total_coins = 0
    completed_count = 0

    for q in todays:
        prog = max(0, int(state["progress"].get(q.key, 0) or 0))
        if prog >= q.target:
            completed_count += 1
            if q.key not in claimed_set:
                claimed_set.add(q.key)
                newly_claimed.append(q.title)
                total_coins += q.reward

    full_clear_claimed_now = False
    if completed_count >= FULL_CLEAR_REQUIRED and FULL_CLEAR_KEY not in claimed_set:
        claimed_set.add(FULL_CLEAR_KEY)
        full_clear_claimed_now = True
        total_coins += FULL_CLEAR_BONUS

    if total_coins > 0:
        state["claimed"] = sorted(claimed_set)
        cfg.daily_quests = state
        cfg.coins += total_coins
        user_data.user_config = cfg
        await session.flush()

    return QuestClaimResult(
        claimed_titles=tuple(newly_claimed),
        full_clear_claimed=full_clear_claimed_now,
        coins_granted=total_coins,
        new_balance=cfg.coins,
    )


async def unlock_milestone(user_id: int, milestone_id: str) -> bool:
    """Persistently unlock a one-time gameplay milestone (idempotent, cache-fast)."""
    if user_id <= 0 or milestone_id not in _MILESTONE_BY_ID:
        return False
    cache_key = f"milestone_unlocked:{user_id}:{milestone_id}"
    if await common.memttlcache.get(cache_key):
        return False
    try:
        async with database.user_config_lock(user_id):
            if await common.memttlcache.get(cache_key):
                return False
            is_human, changed = await _unlock_milestone_tx(
                user_id=user_id, milestone_id=milestone_id
            )
            if is_human:
                await common.memttlcache.set(cache_key, True, ttl=86400 * 7)
            return changed
    except Exception as e:
        logger.debug(
            f"economy: unlock_milestone({milestone_id}) skipped for {user_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        return False


@with_tx
async def _unlock_milestone_tx(
    *,
    user_id: int,
    milestone_id: str,
    session: AsyncSession | None = None,
) -> tuple[bool, bool]:
    assert session is not None
    user_data = await session.get(UserData, user_id, with_for_update=True)
    if not _is_human_user(user_data):
        return False, False
    assert user_data is not None

    cfg = user_data.user_config
    if (
        milestone_id in cfg.unlocked_milestones
        or milestone_id in cfg.claimed_milestones
    ):
        return True, False
    cfg.unlocked_milestones = [*cfg.unlocked_milestones, milestone_id]
    user_data.user_config = cfg
    await session.flush()
    return True, True


async def _compute_unlocked_milestone_ids(
    user_data: UserData,
    *,
    session: AsyncSession | None = None,
) -> set[str]:
    cfg = user_data.user_config
    unlocked: set[str] = set(cfg.unlocked_milestones) | set(cfg.claimed_milestones)

    herb_stats = await database.get_user_herbarium_stats(
        user_data.id, session=session
    )
    persisted_herb = cfg.herbarium_unlocked
    species_count = sum(
        1
        for gid in ALL_GIFTS
        if str(gid) in herb_stats or int(persisted_herb.get(str(gid), 0) or 0) > 0
    )
    if species_count >= 3:
        unlocked.add("book_3")
    if species_count >= 5:
        unlocked.add("book_5")
    if species_count >= 8:
        unlocked.add("book_8")
    if species_count >= len(ALL_GIFTS):
        unlocked.add("book_all")

    sources = await database.get_user_gift_sources(user_data.id, session=session)
    if "craft" in sources:
        unlocked.add("first_craft")
    if "hybrid" in sources:
        unlocked.add("first_hybrid")
    if user_data.is_married:
        unlocked.add("first_marry")

    return unlocked


async def get_milestones_status(
    user_id: int,
    *,
    user_data: UserData | None = None,
    session: AsyncSession | None = None,
) -> list[MilestoneStatus]:
    row = user_data
    if row is None:
        row = (
            await session.get(UserData, user_id)
            if session is not None
            else await database.get_user_by_id(user_id)
        )
    if not _is_human_user(row):
        return []
    assert row is not None
    claimed = set(row.user_config.claimed_milestones)
    unlocked = await _compute_unlocked_milestone_ids(row, session=session)
    return [
        MilestoneStatus(
            milestone=m,
            unlocked=(m.id in unlocked),
            claimed=(m.id in claimed),
        )
        for m in MILESTONE_DEFS
    ]


async def claim_all_milestones(user_id: int) -> MilestoneClaimResult:
    """Atomically claim all unlocked-but-unclaimed one-time milestones."""
    async with database.user_config_lock(user_id):
        return await _claim_all_milestones_tx(user_id=user_id)


@with_tx
async def _claim_all_milestones_tx(
    *,
    user_id: int,
    session: AsyncSession | None = None,
) -> MilestoneClaimResult:
    assert session is not None
    user_data = await session.get(UserData, user_id, with_for_update=True)
    if not _is_human_user(user_data):
        raise ValueError("User not found")
    assert user_data is not None

    unlocked = await _compute_unlocked_milestone_ids(user_data, session=session)
    cfg = user_data.user_config
    claimed_set = set(cfg.claimed_milestones)

    newly_claimed: list[str] = []
    total_coins = 0
    for m in MILESTONE_DEFS:
        if m.id in unlocked and m.id not in claimed_set:
            claimed_set.add(m.id)
            newly_claimed.append(m.title)
            total_coins += m.reward

    if total_coins > 0:
        cfg.claimed_milestones = sorted(claimed_set)
        cfg.coins += total_coins
        user_data.user_config = cfg
        await session.flush()

    return MilestoneClaimResult(
        claimed_titles=tuple(newly_claimed),
        coins_granted=total_coins,
        new_balance=cfg.coins,
    )


async def get_earn_overview(
    user_id: int, *, today: date | None = None
) -> EarnOverview:
    cur_date = _today_utc(today)
    today_str = cur_date.isoformat()
    yesterday_str = (cur_date - timedelta(days=1)).isoformat()

    user_data = await database.get_user_by_id(user_id)
    if not _is_human_user(user_data):
        raise ValueError("User not found")
    assert user_data is not None
    cfg = user_data.user_config

    checked_in = cfg.checkin_last_day == today_str
    if checked_in:
        effective_streak = max(1, cfg.checkin_streak)
        next_streak = (effective_streak % len(CHECKIN_REWARDS)) + 1
    elif cfg.checkin_last_day == yesterday_str and cfg.checkin_streak > 0:
        effective_streak = cfg.checkin_streak
        next_streak = (effective_streak % len(CHECKIN_REWARDS)) + 1
    else:
        effective_streak = 0
        next_streak = 1
    next_reward = CHECKIN_REWARDS[next_streak - 1]

    state = _normalize_daily_quest_state(cfg.daily_quests, today_str)
    claimed_q = set(state["claimed"])
    quests: list[QuestStatus] = []
    completed_count = 0
    claimable_q_coins = 0
    for q in get_daily_quests_for_user(user_id, today_str):
        prog = min(q.target, max(0, int(state["progress"].get(q.key, 0) or 0)))
        comp = prog >= q.target
        clm = q.key in claimed_q
        if comp:
            completed_count += 1
            if not clm:
                claimable_q_coins += q.reward
        quests.append(QuestStatus(quest=q, progress=prog, completed=comp, claimed=clm))

    full_clear_claimed = FULL_CLEAR_KEY in claimed_q
    full_clear_ready = completed_count >= FULL_CLEAR_REQUIRED and not full_clear_claimed
    if full_clear_ready:
        claimable_q_coins += FULL_CLEAR_BONUS

    milestones = await get_milestones_status(user_id, user_data=user_data)
    claimable_m = [ms for ms in milestones if ms.unlocked and not ms.claimed]

    return EarnOverview(
        coins=cfg.coins,
        checked_in_today=checked_in,
        streak=effective_streak,
        next_checkin_reward=next_reward,
        quests=tuple(quests),
        completed_quest_count=completed_count,
        full_clear_ready=full_clear_ready,
        full_clear_claimed=full_clear_claimed,
        claimable_quest_coins=claimable_q_coins,
        milestones=tuple(milestones),
        claimable_milestone_count=len(claimable_m),
        claimable_milestone_coins=sum(ms.milestone.reward for ms in claimable_m),
    )


__all__ = [
    "CHECKIN_REWARDS",
    "DAILY_QUEST_DEFS",
    "FULL_CLEAR_BONUS",
    "FULL_CLEAR_REQUIRED",
    "MILESTONE_DEFS",
    "CheckinResult",
    "EarnOverview",
    "MilestoneClaimResult",
    "MilestoneDef",
    "MilestoneStatus",
    "QuestClaimResult",
    "QuestDef",
    "QuestStatus",
    "claim_all_completed_quests",
    "claim_all_milestones",
    "daily_checkin",
    "get_daily_quests_for_user",
    "get_earn_overview",
    "get_milestones_status",
    "record_quest_progress",
    "unlock_milestone",
]
