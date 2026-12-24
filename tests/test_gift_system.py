from __future__ import annotations

import importlib.util
import random
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import affection, common, database, gift
from kmua.config import app_config
from kmua.database.affection import AffectionHistogram, affection_bucket
from kmua.database.models import Base, UserData
from kmua.gift import effects as gift_effects
from kmua.gift import service as gift_service
from kmua.plugins.agent import datatype, prompt as agent_prompt, state as agent_state


@pytest.fixture
async def gift_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    for mod in (
        "kmua.database.db.AsyncSessionFactory",
        "kmua.database.user.AsyncSessionFactory",
        "kmua.database.chat.AsyncSessionFactory",
        "kmua.database.association.AsyncSessionFactory",
    ):
        monkeypatch.setattr(mod, session_factory)

    async with session_factory() as ss:
        async with ss.begin():
            ss.add(
                UserData(
                    id=1001,
                    full_name="Alice",
                    username="alice",
                    config={"coins": 50000, "affection": 100},
                )
            )
            ss.add(
                UserData(
                    id=2002,
                    full_name="Bob",
                    username="bob",
                    config={"coins": -500, "affection": 0},
                )
            )
            ss.add(
                UserData(
                    id=3003,
                    full_name="Carol",
                    username="carol",
                    config={"coins": 50000, "affection": 320},
                )
            )

    day = datetime.now(UTC).strftime("%Y-%m-%d")
    week = datetime.now(UTC).strftime("%G-W%V")
    for uid in (1001, 2002, 3003):
        for key in (
            f"gift_pity:{uid}",
            f"gift_active_buffs:{uid}",
            f"gift_recent_event:{uid}",
            f"gift_credit_week_cap:{uid}:{week}",
            f"gift_perm_aff_day_cap:{uid}:{day}",
            f"gift_lucky_clover:{uid}",
            f"gift_dawn_bell_cd:{uid}",
            f"gift_activity_drop:{uid}:{day}",
            f"gift_bot_return_cd:{uid}",
            f"user_affection_bonus:{uid}",
            f"user_affection_bonuses:{uid}",
            f"affection_stability:{uid}",
            f"affection_boost:{uid}",
            f"affection_passivation:{uid}",
            agent_state.memory_key(uid),
            agent_state.user_blocked_key(uid),
            agent_state.user_block_immune_key(uid),
        ):
            await common.memttlcache.delete(key)
    yield engine
    await engine.dispose()


def test_affection_bucket_is_monotonic_and_symmetric() -> None:
    assert affection_bucket(0) == 0
    assert affection_bucket(1) == 1
    assert affection_bucket(-1) == -1
    prev = affection_bucket(-3000)
    for x in range(-2999, 3001):
        b = affection_bucket(x)
        assert b >= prev, f"non-monotonic at {x}: {b} < {prev}"
        assert affection_bucket(-x) == -b
        if x != 0:
            assert b != 0
        prev = b


def test_affection_curve_asymmetric_damping_and_sigmoid_score() -> None:
    assert abs(affection.affection_to_score(0) - 0.5) < 1e-6
    assert 0.5 < affection.affection_to_score(10) < 0.55
    assert 0.45 < affection.affection_to_score(-10) < 0.5
    assert affection.affection_to_score(500) > 0.95
    assert affection.affection_to_score(-500) < 0.05

    # Moving away from 0 slows smoothly as |current| grows.
    gain_at_0 = affection.calculate_affection_update(0, 20) - 0
    gain_at_300 = affection.calculate_affection_update(300, 20) - 300
    gain_at_800 = affection.calculate_affection_update(800, 20) - 800
    assert gain_at_0 == 20
    assert 8 <= gain_at_300 <= 12  # ~0.5x at scale=300
    assert gain_at_800 == 3  # 0.15x floor

    # Recovering from negative affection toward 0 stays undamped (1.0x).
    assert affection.calculate_affection_update(-400, 20) == -380
    # High positive affection gets a gentle buffer on drops (floor 0.5x).
    loss_at_400 = 400 - affection.calculate_affection_update(400, -20)
    loss_at_1200 = 1200 - affection.calculate_affection_update(1200, -20)
    assert 12 <= loss_at_400 <= 16
    assert loss_at_1200 == 10  # 0.5x floor

    # Stability shrinks changes (including exact 0.1 boundary); boost amplifies positive gains.
    assert affection.calculate_affection_update(0, 20, stability=0.3) == 6
    assert affection.calculate_affection_update(0, 1, stability=0.1) == 1
    assert affection.calculate_affection_update(0, 20, boost=1.5) == 30
    assert affection.calculate_affection_update(0, -20, boost=1.5) == -20


async def test_histogram_empty_rebuild_bucket0_and_fallback_paths(gift_db) -> None:
    # Empty histogram returns neutral 0.5.
    assert await database.get_affection_percentile(100) == 0.5

    # Rebuild from seeded DB: Bob=0 (bucket 0), Alice=100, Carol=320.
    bucket_count = await database.rebuild_histogram()
    assert bucket_count == 3

    # Fallback SQLite path excludes 0-affection users and matches fast path.
    fast_alice = await database.get_affection_percentile(100, use_histogram=True)
    fallback_alice = await database.get_affection_percentile(100, use_histogram=False)
    assert abs(fast_alice - 0.25) < 1e-6
    assert abs(fallback_alice - 0.25) < 1e-6
    assert abs(await database.get_affection_percentile(320, use_histogram=True) - 0.75) < 1e-6
    # Untouched 0 sits below all positive active users (sum_before=0 -> 0.0).
    assert abs(await database.get_affection_percentile(0, use_histogram=True) - 0.0) < 1e-6

    # Simulate 2.6M untouched 0-affection users plus 100 active users.
    async with database.get_session() as s:
        async with s.begin():
            await s.execute(sa.delete(AffectionHistogram))
            s.add_all(
                [
                    AffectionHistogram(bucket=0, cnt=2_600_000),
                    AffectionHistogram(bucket=affection_bucket(-50), cnt=40),
                    AffectionHistogram(bucket=affection_bucket(2), cnt=30),
                    AffectionHistogram(bucket=affection_bucket(200), cnt=30),
                ]
            )

    pct_neg = await database.get_affection_percentile(-50)
    pct_zero = await database.get_affection_percentile(0)
    pct_pos2 = await database.get_affection_percentile(2)
    pct_pos200 = await database.get_affection_percentile(200)
    assert 0.15 <= pct_neg <= 0.25
    assert abs(pct_zero - 0.40) < 1e-6
    assert 0.50 <= pct_pos2 <= 0.60
    assert 0.80 <= pct_pos200 <= 0.90


async def test_temporary_affection_stacks_and_never_leaks_into_database(gift_db) -> None:
    lamp = await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=5)
    star = await database.add_gift_to_user(1001, gift.GiftID.STARDUST_TUBEROSE, rarity=3)

    await gift_service.send_gift_to_bot(1001, lamp.id)
    assert await affection.get_base_affection(1001) == 100
    assert await affection.get_temporary_affection_bonus(1001) == 400

    # Sending Stardust Tuberose stacks its +300 temp bonus with the lamp's +400 (total +700).
    await gift_service.send_gift_to_bot(1001, star.id)
    base_after_star = await affection.get_base_affection(1001)
    assert base_after_star > 100
    assert await affection.get_temporary_affection_bonus(1001) == 400 + 300
    assert await affection.get_user_affection(1001) == base_after_star + 700

    # Chat update must compute from permanent base, never persisting temp bonuses.
    before, after = await affection.update_user_affection(1001, 16)
    assert before == base_after_star
    assert base_after_star < after <= base_after_star + 16
    assert await affection.get_base_affection(1001) == after
    assert await affection.get_user_affection(1001) == after + 700


def test_user_memory_affection_change_no_change_is_zero() -> None:
    res = datatype.UserMemoryResult(
        profile_changed=False,
        affection_option=datatype.AffectionOption.NO_CHANGE,
        affection_change_amplitude=None,
    )
    assert res.get_affection_change() == 0


def test_weighted_rarity_soft_and_hard_pity() -> None:
    rng = random.Random(42)
    for _ in range(50):
        r = gift.roll_gift_rarity(gift.PITY_HARD_CAP, rng=rng)
        assert r >= gift.GiftRarity.RARE

    # Soft pity (pity_count = PITY_SOFT_START + 2) meaningfully boosts RARE+ rate vs base (25%).
    rng_base = random.Random(123)
    rng_soft = random.Random(123)
    base_rare = sum(
        1 for _ in range(1000) if gift.roll_gift_rarity(0, rng=rng_base) >= gift.GiftRarity.RARE
    )
    soft_rare = sum(
        1
        for _ in range(1000)
        if gift.roll_gift_rarity(gift.PITY_SOFT_START + 2, rng=rng_soft) >= gift.GiftRarity.RARE
    )
    assert soft_rare > base_rare + 150


async def test_buy_gift_affection_discounts_and_pity_transitions(gift_db) -> None:
    with pytest.raises(ValueError, match="not purchasable"):
        await gift_service.buy_gift(1001, gift.GiftID.STARDUST_TUBEROSE)

    # Low roll increments pity counter; hard pity forces RARE+ and resets to 0.
    class _FixedLowRng(random.Random):
        def choices(self, population, weights=None, *, cum_weights=None, k=1):  # type: ignore[override]
            return [population[0]] * k

    res_low = await gift_service.buy_gift(
        1001, gift.GiftID.LUCKY_CLOVER, rng=_FixedLowRng()
    )
    assert res_low.rarity == int(gift.GiftRarity.COMMON)
    assert res_low.pity_count == 1
    assert await gift_service.get_pity_count(1001) == 1

    # Alice (base affection=100) gets 10% discount; temporary lamp cannot unlock 20%.
    await affection.set_user_temporary_affection_bonus(1001, 500, ttl=600, source="temp_affection")
    await common.memttlcache.set("gift_pity:1001", gift.PITY_HARD_CAP)
    alice_before = (await database.get_user_config(1001)).coins
    res = await gift_service.buy_gift(
        1001, gift.GiftID.LUCKY_CLOVER, rng=random.Random(7)
    )
    assert res.pity_triggered is True
    assert res.rarity >= int(gift.GiftRarity.RARE)
    assert res.pity_count == 0
    assert res.price_paid == round(1499 * 0.9)
    assert (await database.get_user_config(1001)).coins == alice_before - round(1499 * 0.9)

    # Carol (base affection=320) gets 20% discount.
    carol_before = (await database.get_user_config(3003)).coins
    res_carol = await gift_service.buy_gift(
        3003, gift.GiftID.LUCKY_CLOVER, rng=random.Random(1)
    )
    assert res_carol.price_paid == round(1499 * 0.8)
    assert (await database.get_user_config(3003)).coins == carol_before - round(1499 * 0.8)


def test_all_shop_gift_prices_are_prime() -> None:
    def _is_prime(n: int) -> bool:
        return n > 1 and all(n % i != 0 for i in range(2, int(n**0.5) + 1))

    for item in gift.list_shop_gifts():
        assert _is_prime(item.price), f"{item.id} price {item.price} is not prime"
    assert gift.get_gift_by_id(gift.GiftID.DAWN_BELL_HERB).price == 15013


async def test_craft_upgrade_and_hybrid_consume_ingredients(gift_db) -> None:
    for _ in range(3):
        await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=1)
    upgrades, _ = await gift_service.list_craft_options(1001)
    assert len(upgrades) == 1
    assert upgrades[0].from_rarity == 1 and upgrades[0].to_rarity == 2

    upgraded = await gift_service.craft_upgrade(
        1001, gift.GiftID.AMARANTH_HEART_LAMP, 1
    )
    assert upgraded.rarity == 2
    assert upgraded.source == "craft"
    assert await database.count_user_gifts(1001, sent=False) == 1

    lamp = await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=3)
    frost = await database.add_gift_to_user(1001, gift.GiftID.FROST_FLOWER_WHISPER, rarity=4)
    _, hybrids = await gift_service.list_craft_options(1001)
    starlight = next(h for h in hybrids if h.recipe.id == "starlight_blossom")
    assert starlight.craftable is True

    minted = await gift_service.craft_hybrid(
        1001, "starlight_blossom", rng=random.Random(0)
    )
    assert minted.gift_id == str(gift.GiftID.STARDUST_TUBEROSE)
    assert minted.source == "hybrid"
    assert minted.rarity >= int(gift.GiftRarity.EPIC)
    # Both consumed ingredients must be gone (SQLite may reuse deleted rowids for `minted`).
    remaining = [
        (g.gift_id, g.rarity) for g in await database.get_all_user_gifts(1001, sent=False)
    ]
    assert len(remaining) == 2
    assert (str(gift.GiftID.AMARANTH_HEART_LAMP), 2) in remaining
    assert (str(gift.GiftID.STARDUST_TUBEROSE), minted.rarity) in remaining
    assert (str(gift.GiftID.FROST_FLOWER_WHISPER), 4) not in remaining
    assert (str(gift.GiftID.AMARANTH_HEART_LAMP), 3) not in remaining


async def test_amber_time_dew_weekly_cap_and_config_switch(gift_db, monkeypatch) -> None:
    g1 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=3)
    g2 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=5)
    g3 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=1)

    monkeypatch.setattr(app_config, "gift_credit_exchange_enabled", False)
    with pytest.raises(ValueError, match="currently disabled"):
        await gift_service.send_gift_to_bot(1001, g1.id)
    assert (await database.get_gift_by_db_id(g1.id)).sent_to_bot is False  # type: ignore[union-attr]

    monkeypatch.setattr(app_config, "gift_credit_exchange_enabled", True)
    r1 = await gift_service.send_gift_to_bot(1001, g1.id)
    assert r1.detail is not None and "+28 credits" in r1.detail
    assert await database.get_credit(database.SCOPE_USER, 1001) == 28

    r2 = await gift_service.send_gift_to_bot(1001, g2.id)
    assert r2.detail is not None and "+52 credits" in r2.detail
    assert await database.get_credit(database.SCOPE_USER, 1001) == 80

    with pytest.raises(ValueError, match="Weekly credit"):
        await gift_service.send_gift_to_bot(1001, g3.id)
    g3_after = await database.get_gift_by_db_id(g3.id)
    assert g3_after is not None and g3_after.sent_to_bot is False


async def test_transfer_mirror_butterfly_pays_only_once(gift_db) -> None:
    g = await database.add_gift_to_user(1001, gift.GiftID.MIRROR_BUTTERFLY, rarity=3)
    alice_before = (await database.get_user_config(1001)).coins
    bob_before = (await database.get_user_config(2002)).coins

    res1 = await gift_service.transfer_gift(1001, 2002, g.id)
    assert res1.bonus_coins_each == 450
    assert res1.already_transferred is False
    assert (await database.get_user_config(1001)).coins == alice_before + 450
    assert (await database.get_user_config(2002)).coins == bob_before + 450

    res2 = await gift_service.transfer_gift(2002, 1001, g.id)
    assert res2.bonus_coins_each == 0
    assert res2.already_transferred is True
    assert (await database.get_user_config(1001)).coins == alice_before + 450
    assert (await database.get_user_config(2002)).coins == bob_before + 450


async def test_all_other_gift_effects_overview_and_herbarium(gift_db, monkeypatch) -> None:
    # Firefly Wind Chime: permanent gain + recent gift + buff.
    chime = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=2)
    r_chime = await gift_service.send_gift_to_bot(1001, chime.id)
    assert r_chime.detail is not None and "永久好感度" in r_chime.detail
    recent = await gift_effects.get_recent_gift(1001)
    assert recent is not None and recent.gift_id == str(gift.GiftID.FIREFLY_WIND_CHIME)

    # Vow Lotus Seal: reduces affection volatility.
    lotus = await database.add_gift_to_user(1001, gift.GiftID.VOW_LOTUS_SEAL, rarity=5)
    r_lotus = await gift_service.send_gift_to_bot(1001, lotus.id)
    assert r_lotus.detail is not None and "20%" in r_lotus.detail
    b_before, b_after = await affection.update_user_affection(1001, -20)
    assert b_before - b_after == 4  # 20 * 0.20 = 4

    # Frost Flower Whisper (Rare): shows human-readable portrait, intimacy score, active rank, exact value, buffs.
    from kmua.plugins.agent import user_memory as user_memory_service

    await user_memory_service.store_user_memory_fact(1001, "interests", "喜欢猫")
    frost = await database.add_gift_to_user(1001, gift.GiftID.FROST_FLOWER_WHISPER, rarity=3)
    r_frost = await gift_service.send_gift_to_bot(1001, frost.id)
    assert r_frost.detail is not None
    assert "兴趣习惯: 喜欢猫" in r_frost.detail
    assert "UserMemoryProfile(" not in r_frost.detail
    assert "亲密度:" in r_frost.detail
    assert "当前好感数值:" in r_frost.detail

    # Dawn Bell Herb (Legendary): unblocks, sets immunity, heals affection, then enters 24h cooldown.
    await common.memttlcache.set(agent_state.user_blocked_key(1001), True, ttl=600)
    bell = await database.add_gift_to_user(1001, gift.GiftID.DAWN_BELL_HERB, rarity=5)
    bell2 = await database.add_gift_to_user(1001, gift.GiftID.DAWN_BELL_HERB, rarity=1)
    r_bell = await gift_service.send_gift_to_bot(1001, bell.id)
    assert r_bell.detail is not None and "免疫拉黑" in r_bell.detail
    assert await common.memttlcache.get(agent_state.user_blocked_key(1001)) is None
    assert await common.memttlcache.get(agent_state.user_block_immune_key(1001)) is True

    # Second use within 24 hours must be rejected without consuming bell2.
    with pytest.raises(ValueError, match="Dawn bell herb cooldown"):
        await gift_service.send_gift_to_bot(1001, bell2.id)
    bell2_after = await database.get_gift_by_db_id(bell2.id)
    assert bell2_after is not None and bell2_after.sent_to_bot is False

    # Severed Grass Silence (Legendary): clears memory, invokes full private session cleanup, sets boost.
    cleared_calls: list[tuple[int, int, bool]] = []

    async def _fake_clear(chat_id: int, user_id: int, *, is_private: bool) -> None:
        cleared_calls.append((chat_id, user_id, is_private))

    monkeypatch.setattr(
        "kmua.plugins.agent.agent._clear_conversation_session", _fake_clear
    )
    grass = await database.add_gift_to_user(1001, gift.GiftID.SEVERED_GRASS_SILENCE, rarity=5)
    r_grass = await gift_service.send_gift_to_bot(1001, grass.id)
    assert r_grass.detail is not None and "好感加速" in r_grass.detail
    assert await user_memory_service.get_user_memory(1001) is None
    assert cleared_calls == [(1001, 1001, True)]
    assert await common.memttlcache.get("affection_boost:1001") == 1.5

    # Overview & herbarium reflect unlocked species and active buffs.
    ov = await gift_service.get_gift_overview(1001)
    assert ov.unlocked_count == 5
    assert ov.discount_rate == 0.9
    assert len(ov.active_buffs) >= 3


async def test_lucky_clover_negative_coin_bottle_and_drops_and_return_gifts(gift_db) -> None:
    clover = await database.add_gift_to_user(2002, gift.GiftID.LUCKY_CLOVER, rarity=2)
    res = await gift_service.send_gift_to_bot(2002, clover.id)
    assert res.detail is not None and "2 次漂流瓶免硬币" in res.detail
    assert await gift_effects.has_lucky_clover_charge(2002) is True

    # Bob has negative coins (-500), yet free throw (cost=0) must succeed without throwing!
    await database.add_bottle(
        sender_id=2002, text="hello sea", file_id=None, media_type=None, cost=0
    )
    assert await gift_effects.consume_lucky_clover_charge(2002) == 1
    assert await gift_effects.consume_lucky_clover_charge(2002) == 0
    assert await gift_effects.consume_lucky_clover_charge(2002) is None
    assert await gift_effects.has_lucky_clover_charge(2002) is False

    # Activity drop: at most 1 per day.
    d1 = await gift_service.maybe_grant_activity_gift(
        1001, "waifu", chance=1.0, rng=random.Random(3)
    )
    assert d1 is not None and d1.source == "waifu"
    d2 = await gift_service.maybe_grant_activity_gift(
        1001, "bottle", chance=1.0, rng=random.Random(4)
    )
    assert d2 is None

    # Bot return gift: Bob (affection=5 < 20) blocked; Alice succeeds once then 7d cooldown.
    with pytest.raises(ValueError, match="Affection too low"):
        await gift_service.grant_bot_return_gift(2002)

    bot_gift = await gift_service.grant_bot_return_gift(
        1001, gift_id=gift.GiftID.FIREFLY_WIND_CHIME, rng=random.Random(9)
    )
    assert bot_gift.source == "bot_gift"
    assert bot_gift.gift_id == str(gift.GiftID.FIREFLY_WIND_CHIME)
    assert bot_gift.rarity <= int(gift.GiftRarity.RARE)
    with pytest.raises(ValueError, match="7-day cooldown"):
        await gift_service.grant_bot_return_gift(1001)


async def test_mid_conversation_gift_context_injected_for_agent(gift_db) -> None:
    fake_user = SimpleNamespace(id=1001, full_name="Alice", username="alice")
    fake_user_data = SimpleNamespace(
        id=1001,
        full_name="Alice",
        username="alice",
        user_config=SimpleNamespace(lang="zh-CN"),
    )
    fake_history = [object()]  # non-empty history

    # Without recent gifts/buffs, mid-conversation returns None.
    assert (
        await agent_prompt.build_ctx_info(
            message=None,  # type: ignore[arg-type]
            user=fake_user,  # type: ignore[arg-type]
            user_data=fake_user_data,
            history=fake_history,  # type: ignore[arg-type]
            is_group_chat=True,
        )
        is None
    )

    # After sending a gift, mid-conversation MUST still expose gift_context.
    chime = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=2)
    await gift_service.send_gift_to_bot(1001, chime.id)

    ctx = await agent_prompt.build_ctx_info(
        message=None,  # type: ignore[arg-type]
        user=fake_user,  # type: ignore[arg-type]
        user_data=fake_user_data,
        history=fake_history,  # type: ignore[arg-type]
        is_group_chat=True,
    )
    assert ctx is not None
    assert ctx.user_data is None  # doesn't repeat profile on follow-up turns
    assert ctx.gift_context is not None and "小风铃" in ctx.gift_context
    assert "<gift_context>" in ctx.to_text() and "</gift_context>" in ctx.to_text()


def test_alembic_gift_migration_backfill_and_downgrade() -> None:
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "b0c1d2e3f4a5_upgrade_gift_system.py"
    )
    spec = importlib.util.spec_from_file_location("gift_upgrade_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE gifts ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "owner_id BIGINT NOT NULL, "
                "rarity INTEGER NOT NULL, "
                "sent_to_bot BOOLEAN DEFAULT 0, "
                "gift_id VARCHAR(64) NOT NULL, "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO gifts (owner_id, rarity, sent_to_bot, gift_id, created_at) "
                "VALUES (1001, 2, 1, 'amaranth_heart_lamp', '2026-01-01 00:00:00'), "
                "       (1001, 1, 0, 'dawn_bell_herb', '2026-01-02 00:00:00')"
            )
        )
        conn.execute(
            sa.text(
                "CREATE TABLE affection_histogram (bucket INTEGER PRIMARY KEY, cnt BIGINT NOT NULL)"
            )
        )
        conn.execute(sa.text("INSERT INTO affection_histogram VALUES (0, 100)"))

        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

        cols = {c["name"] for c in sa.inspect(conn).get_columns("gifts")}
        assert {"source", "from_user_id", "sent_at"}.issubset(cols)
        rows = conn.execute(
            sa.text("SELECT sent_to_bot, source, sent_at, created_at FROM gifts ORDER BY id")
        ).fetchall()
        assert rows[0][0] == 1 and rows[0][1] == "shop" and rows[0][2] == rows[0][3]
        assert rows[1][0] == 0 and rows[1][1] == "shop" and rows[1][2] is None
        assert conn.execute(sa.text("SELECT COUNT(*) FROM affection_histogram")).scalar() == 0

        # Re-populate histogram with new-scheme buckets, then verify downgrade clears it too.
        conn.execute(sa.text("INSERT INTO affection_histogram VALUES (1, 42)"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        cols_after = {c["name"] for c in sa.inspect(conn).get_columns("gifts")}
        assert "source" not in cols_after
        assert "from_user_id" not in cols_after
        assert "sent_at" not in cols_after
        assert conn.execute(sa.text("SELECT COUNT(*) FROM affection_histogram")).scalar() == 0


async def test_gift_daily_permanent_affection_cap_prevents_spam(
    gift_db, monkeypatch
) -> None:
    from kmua.plugins.gift.store import _translate_gift_error

    monkeypatch.setattr(app_config, "gift_daily_affection_cap", 25)

    # First rare chime requests +36, capped to +25 raw gain.
    chime1 = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=3)
    chime2 = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=2)
    clover = await database.add_gift_to_user(1001, gift.GiftID.LUCKY_CLOVER, rarity=2)

    base_before = await affection.get_base_affection(1001)
    r1 = await gift_service.send_gift_to_bot(1001, chime1.id)
    assert r1.detail is not None and "上限 25" in r1.detail
    base_after_first = await affection.get_base_affection(1001)
    assert base_after_first > base_before

    # Second chime is refused so the item is not wasted once today's cap is full.
    with pytest.raises(ValueError, match="Daily gift permanent affection") as exc_info:
        await gift_service.send_gift_to_bot(1001, chime2.id)
    assert "今天通过礼物获得的好感度已达上限" in _translate_gift_error(str(exc_info.value))
    chime2_row = await database.get_gift_by_db_id(chime2.id)
    assert chime2_row is not None and chime2_row.sent_to_bot is False

    # Multi-effect gifts (Lucky Clover) still grant their main effect and skip affection.
    r_clover = await gift_service.send_gift_to_bot(1001, clover.id)
    assert r_clover.detail is not None and "跳过好感部分" in r_clover.detail
    assert await gift_effects.has_lucky_clover_charge(1001) is True
    assert await affection.get_base_affection(1001) == base_after_first
