from __future__ import annotations

import importlib.util
import random
from datetime import UTC, datetime
from pathlib import Path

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
from kmua.plugins.agent import datatype


@pytest.fixture
async def gift_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("kmua.database.db.AsyncSessionFactory", session_factory)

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
                    config={"coins": 500, "affection": 0},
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
            f"gift_lucky_clover:{uid}",
            f"gift_activity_drop:{uid}:{day}",
            f"gift_bot_return_cd:{uid}",
            f"user_affection_bonus:{uid}",
            f"affection_stability:{uid}",
            f"affection_boost:{uid}",
            f"affection_passivation:{uid}",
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

    # Moving toward 0 (recovery from negative or loss from high positive) is undamped.
    assert affection.calculate_affection_update(-400, 20) == -380
    assert affection.calculate_affection_update(400, -20) == 380

    # Stability shrinks changes; boost amplifies positive gains.
    assert affection.calculate_affection_update(0, 20, stability=0.3) == 6
    assert affection.calculate_affection_update(0, 20, boost=1.5) == 30
    assert affection.calculate_affection_update(0, -20, boost=1.5) == -20


async def test_active_user_percentile_ignores_zero_affection_users(gift_db) -> None:
    # Simulate 2.6M untouched 0-affection users plus 100 active users.
    async with database.get_session() as s:
        async with s.begin():
            s.add_all(
                [
                    AffectionHistogram(bucket=0, cnt=2_600_000),
                    AffectionHistogram(bucket=affection_bucket(-50), cnt=40),
                    AffectionHistogram(bucket=affection_bucket(2), cnt=30),
                    AffectionHistogram(bucket=affection_bucket(200), cnt=30),
                ]
            )

    pct_neg = await database.get_affection_percentile(-50)
    pct_pos2 = await database.get_affection_percentile(2)
    pct_pos200 = await database.get_affection_percentile(200)
    # Previously +2 jumped to 99.9% and -50 crashed to 0.001%; now spread cleanly.
    assert 0.15 <= pct_neg <= 0.25
    assert 0.50 <= pct_pos2 <= 0.60
    assert 0.80 <= pct_pos200 <= 0.90


async def test_temporary_affection_never_leaks_into_database(gift_db) -> None:
    lamp = await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=5)
    await gift_service.send_gift_to_bot(1001, lamp.id)
    assert await affection.get_base_affection(1001) == 100
    assert await affection.get_temporary_affection_bonus(1001) == 400
    assert await affection.get_user_affection(1001) == 500

    # Chat update must compute from permanent base (100), never from temp (500).
    before, after = await affection.update_user_affection(1001, 16)
    assert before == 100
    assert 112 <= after <= 116
    assert await affection.get_base_affection(1001) == after
    assert await affection.get_user_affection(1001) == after + 400


def test_user_memory_affection_change_no_change_is_zero() -> None:
    res = datatype.UserMemoryResult(
        disposition=None,
        interests=None,
        doings=None,
        works=None,
        wishes=None,
        worries=None,
        skills=None,
        attitudes_to_model=None,
        experiences_with_model=None,
        extra_info=None,
        affection_option="no_change",
        affection_change_amplitude=None,
    )
    assert res.get_affection_change() == 0


def test_weighted_rarity_and_hard_pity() -> None:
    rng = random.Random(42)
    for _ in range(50):
        r = gift.roll_gift_rarity(gift.PITY_HARD_CAP, rng=rng)
        assert r >= gift.GiftRarity.RARE


async def test_buy_gift_affection_discounts_and_pity(gift_db) -> None:
    with pytest.raises(ValueError, match="not purchasable"):
        await gift_service.buy_gift(1001, gift.GiftID.STARDUST_TUBEROSE)

    # Alice (base affection=100) gets 10% discount; temporary lamp cannot unlock 20%.
    await affection.set_user_temporary_affection_bonus(1001, 500, ttl=600)
    await common.memttlcache.set("gift_pity:1001", gift.PITY_HARD_CAP)
    alice_before = (await database.get_user_config(1001)).coins
    res = await gift_service.buy_gift(
        1001, gift.GiftID.LUCKY_CLOVER, rng=random.Random(7)
    )
    assert res.pity_triggered is True
    assert res.rarity >= int(gift.GiftRarity.RARE)
    assert res.pity_count == 0
    assert res.price_paid == round(1500 * 0.9)
    assert (await database.get_user_config(1001)).coins == alice_before - 1350

    # Carol (base affection=320) gets 20% discount.
    carol_before = (await database.get_user_config(3003)).coins
    res_carol = await gift_service.buy_gift(
        3003, gift.GiftID.LUCKY_CLOVER, rng=random.Random(1)
    )
    assert res_carol.price_paid == round(1500 * 0.8)
    assert (await database.get_user_config(3003)).coins == carol_before - 1200


async def test_craft_upgrade_and_hybrid_breeding(gift_db) -> None:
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

    await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=3)
    await database.add_gift_to_user(1001, gift.GiftID.FROST_FLOWER_WHISPER, rarity=4)
    _, hybrids = await gift_service.list_craft_options(1001)
    starlight = next(h for h in hybrids if h.recipe.id == "starlight_blossom")
    assert starlight.craftable is True

    minted = await gift_service.craft_hybrid(
        1001, "starlight_blossom", rng=random.Random(0)
    )
    assert minted.gift_id == str(gift.GiftID.STARDUST_TUBEROSE)
    assert minted.source == "hybrid"
    assert minted.rarity >= int(gift.GiftRarity.EPIC)


async def test_amber_time_dew_weekly_cap_and_config_switch(gift_db, monkeypatch) -> None:
    g1 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=3)
    g2 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=5)
    g3 = await database.add_gift_to_user(1001, gift.GiftID.AMBER_TIME_DEW, rarity=1)

    # Disabled via config -> rejected without consuming gift.
    monkeypatch.setattr(app_config, "gift_credit_exchange_enabled", False)
    with pytest.raises(ValueError, match="currently disabled"):
        await gift_service.send_gift_to_bot(1001, g1.id)
    assert (await database.get_gift_by_db_id(g1.id)).sent_to_bot is False  # type: ignore[union-attr]

    monkeypatch.setattr(app_config, "gift_credit_exchange_enabled", True)
    # First use: rarity 3 -> 28 credits.
    r1 = await gift_service.send_gift_to_bot(1001, g1.id)
    assert r1.detail is not None and "+28 credits" in r1.detail
    assert await database.get_credit(database.SCOPE_USER, 1001) == 28

    # Second use: rarity 5 requests 60, capped to remaining 52 (total 80/week).
    r2 = await gift_service.send_gift_to_bot(1001, g2.id)
    assert r2.detail is not None and "+52 credits" in r2.detail
    assert await database.get_credit(database.SCOPE_USER, 1001) == 80

    # Third use same week hits weekly cap without consuming g3.
    with pytest.raises(ValueError, match="Weekly credit"):
        await gift_service.send_gift_to_bot(1001, g3.id)
    g3_after = await database.get_gift_by_db_id(g3.id)
    assert g3_after is not None and g3_after.sent_to_bot is False


async def test_transfer_mirror_butterfly_pays_only_once(gift_db) -> None:
    g = await database.add_gift_to_user(1001, gift.GiftID.MIRROR_BUTTERFLY, rarity=3)
    alice_before = (await database.get_user_config(1001)).coins
    bob_before = (await database.get_user_config(2002)).coins

    # First transfer pays 150 * 3 = 450 each.
    res1 = await gift_service.transfer_gift(1001, 2002, g.id)
    assert res1.bonus_coins_each == 450
    assert res1.already_transferred is False
    assert (await database.get_user_config(1001)).coins == alice_before + 450
    assert (await database.get_user_config(2002)).coins == bob_before + 450

    # Re-transferring the same flower back grants 0 bonus (blocks infinite coin farming).
    res2 = await gift_service.transfer_gift(2002, 1001, g.id)
    assert res2.bonus_coins_each == 0
    assert res2.already_transferred is True
    assert (await database.get_user_config(1001)).coins == alice_before + 450
    assert (await database.get_user_config(2002)).coins == bob_before + 450


async def test_lucky_clover_charges_and_activity_and_bot_return_gifts(gift_db) -> None:
    clover = await database.add_gift_to_user(1001, gift.GiftID.LUCKY_CLOVER, rarity=2)
    res = await gift_service.send_gift_to_bot(1001, clover.id)
    assert res.detail is not None and "2 次漂流瓶免硬币" in res.detail
    assert await gift_effects.consume_lucky_clover_charge(1001) == 1
    assert await gift_effects.consume_lucky_clover_charge(1001) == 0
    assert await gift_effects.consume_lucky_clover_charge(1001) is None

    # Activity drop: at most 1 per day.
    d1 = await gift_service.maybe_grant_activity_gift(
        1001, "waifu", chance=1.0, rng=random.Random(3)
    )
    assert d1 is not None and d1.source == "waifu"
    d2 = await gift_service.maybe_grant_activity_gift(
        1001, "bottle", chance=1.0, rng=random.Random(4)
    )
    assert d2 is None

    # Bot return gift: Bob (affection=0) is blocked; Alice (affection>=20) succeeds once then hits 7d cooldown.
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


def test_alembic_gift_migration_upgrade_and_downgrade() -> None:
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
                "CREATE TABLE affection_histogram (bucket INTEGER PRIMARY KEY, cnt BIGINT NOT NULL)"
            )
        )
        conn.execute(sa.text("INSERT INTO affection_histogram VALUES (0, 100)"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        cols = {c["name"] for c in sa.inspect(conn).get_columns("gifts")}
        assert {"source", "from_user_id", "sent_at"}.issubset(cols)
        hist_cnt = conn.execute(sa.text("SELECT COUNT(*) FROM affection_histogram")).scalar()
        assert hist_cnt == 0

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        cols_after = {c["name"] for c in sa.inspect(conn).get_columns("gifts")}
        assert "source" not in cols_after
        assert "from_user_id" not in cols_after
        assert "sent_at" not in cols_after
