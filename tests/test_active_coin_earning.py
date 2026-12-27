from __future__ import annotations

import asyncio
import random
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import common, database, gift
from kmua.common import coin_guard
from kmua.config import app_config
from kmua.database.models import Base, ChatData, Quote, UserChatAssociation, UserData
from kmua.economy import service as economy_service
from kmua.gift import service as gift_service
from kmua.plugins.gift import store as gift_store
from kmua.plugins.quote import quiz as qquiz_plugin


@pytest.fixture
async def earn_db(tmp_path, monkeypatch):
    db_path = tmp_path / "earn.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    for mod in (
        "kmua.database.db.AsyncSessionFactory",
        "kmua.database.user.AsyncSessionFactory",
        "kmua.database.chat.AsyncSessionFactory",
        "kmua.database.association.AsyncSessionFactory",
    ):
        monkeypatch.setattr(mod, factory)
    await common.memttlcache.cache.clear()
    coin_guard.clear_group_member_cache()

    async with factory() as s:
        async with s.begin():
            users = [
                UserData(
                    id=1001 + i,
                    username=f"user{i}",
                    full_name=f"User {i}",
                    is_bot=False,
                    is_real_user=True,
                    config={"coins": 0, "affection": 0},
                )
                for i in range(6)
            ]
            s.add_all(users)
            s.add_all(
                [
                    ChatData(id=-100500, title="Active Group", config={}),
                    ChatData(id=-100501, title="Tiny Private Group", config={}),
                ]
            )
        async with s.begin():
            # Active group has 6 real human members; tiny group has only 4.
            for i in range(6):
                s.add(UserChatAssociation(user_id=1001 + i, chat_id=-100500))
            for i in range(4):
                s.add(UserChatAssociation(user_id=1001 + i, chat_id=-100501))
            # Seed quotes from 4 distinct authors in both groups.
            for i in range(4):
                s.add(
                    Quote(
                        chat_id=-100500,
                        user_id=1001 + i,
                        qer_id=1001 + ((i + 1) % 4),
                        message_id=10 + i,
                        link=f"https://t.me/c/500/{10 + i}",
                        text=f"这是一条群友 {i} 的经典名言语录",
                    )
                )
                s.add(
                    Quote(
                        chat_id=-100501,
                        user_id=1001 + i,
                        qer_id=1001 + ((i + 1) % 4),
                        message_id=20 + i,
                        link=f"https://t.me/c/501/{20 + i}",
                        text=f"小群里的语录句子编号 {i}",
                    )
                )

    try:
        yield factory
    finally:
        await common.memttlcache.cache.clear()
        coin_guard.clear_group_member_cache()
        await engine.dispose()


async def test_daily_checkin_7_day_ladder_wrap_reset_and_concurrency(earn_db) -> None:
    d0 = date(2026, 12, 1)

    # Concurrent calls on Day 1 only grant once.
    results = await asyncio.gather(
        *[economy_service.daily_checkin(1001, today=d0) for _ in range(5)]
    )
    fresh = [r for r in results if not r.already_checked_in]
    assert len(fresh) == 1
    assert fresh[0].streak == 1
    assert fresh[0].coins_granted == economy_service.CHECKIN_REWARDS[0]
    assert fresh[0].bonus_gift is None

    # Days 2..7 climb the ladder; Day 7 awards 500 coins + free small gift.
    expected_total = economy_service.CHECKIN_REWARDS[0]
    for offset in range(1, 7):
        res = await economy_service.daily_checkin(
            1001, today=d0 + timedelta(days=offset), rng=random.Random(42)
        )
        assert res.already_checked_in is False
        assert res.streak == offset + 1
        assert res.coins_granted == economy_service.CHECKIN_REWARDS[offset]
        expected_total += res.coins_granted
        if offset == 6:
            assert res.bonus_gift is not None
            assert res.bonus_gift.source == "checkin"
        else:
            assert res.bonus_gift is None

    assert (await database.get_user_config(1001)).coins == expected_total

    # Day 8 wraps cleanly back to Day 1; skipping a day also resets to Day 1 without penalty.
    res8 = await economy_service.daily_checkin(1001, today=d0 + timedelta(days=7))
    assert res8.streak == 1 and res8.coins_granted == economy_service.CHECKIN_REWARDS[0]

    res_gap = await economy_service.daily_checkin(1001, today=d0 + timedelta(days=10))
    assert res_gap.streak == 1


async def test_daily_quests_progress_throttle_claim_and_full_clear(earn_db) -> None:
    d = date(2026, 12, 26)
    todays = economy_service.get_daily_quests_for_user(1001, d.isoformat())
    assert len(todays) == 3

    # Completing first 2 of today's quests unlocks both quest rewards + FULL_CLEAR_BONUS.
    q0, q1, q2 = todays
    for q in (q0, q1):
        for _ in range(q.target):
            ok = await economy_service.record_quest_progress(1001, q.key, today=d)
            assert ok is True
        # Extra progress past target is a no-op.
        assert await economy_service.record_quest_progress(1001, q.key, today=d) is False

    claim1 = await economy_service.claim_all_completed_quests(1001, today=d)
    assert claim1.full_clear_claimed is True
    assert claim1.coins_granted == q0.reward + q1.reward + economy_service.FULL_CLEAR_BONUS
    assert len(claim1.claimed_titles) == 2

    # Re-claiming yields 0.
    claim_dup = await economy_service.claim_all_completed_quests(1001, today=d)
    assert claim_dup.coins_granted == 0

    # Completing the 3rd quest later pays only q2.reward (no double full-clear bonus).
    for _ in range(q2.target):
        await economy_service.record_quest_progress(1001, q2.key, today=d)
    claim2 = await economy_service.claim_all_completed_quests(1001, today=d)
    assert claim2.full_clear_claimed is False
    assert claim2.coins_granted == q2.reward


async def test_milestones_retroactive_and_one_time_claim_persists(earn_db) -> None:
    # Seed 3 distinct gift species (one crafted) -> retroactively unlocks book_3 + first_craft.
    await database.add_gift_to_user(1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=1, source="shop")
    await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=2, source="craft")
    await database.add_gift_to_user(1001, gift.GiftID.LUCKY_CLOVER, rarity=1, source="waifu")
    await economy_service.unlock_milestone(1001, "first_qquiz")

    res1 = await economy_service.claim_all_milestones(1001)
    assert res1.coins_granted == 500 + 500 + 300  # book_3 + first_craft + first_qquiz
    assert (await database.get_user_config(1001)).coins == 1300

    # Even after cache clear, milestones stay permanently claimed in DB UserConfig.
    await common.memttlcache.cache.clear()
    res2 = await economy_service.claim_all_milestones(1001)
    assert res2.coins_granted == 0


async def test_gift_recycle_is_non_arbitrageable_and_atomic(earn_db) -> None:
    # Verify mathematically that no purchasable gift can be bought at max discount and recycled for profit.
    for item in gift.list_shop_gifts():
        min_buy = gift.compute_gift_price(item, base_affection=9999)
        fake_row = SimpleNamespace(gift_id=str(item.id), rarity=5, source="shop")
        refund = gift_service.compute_recycle_value(fake_row)  # type: ignore[arg-type]
        assert refund < min_buy, f"Arbitrage risk on {item.id}: buy={min_buy}, refund={refund}"

    # Free-dropped gift recycles by rarity; shop gift recycles at 30%.
    free_gift = await database.add_gift_to_user(
        1002, gift.GiftID.LUCKY_CLOVER, rarity=3, source="waifu"
    )
    shop_gift = await database.add_gift_to_user(
        1002, gift.GiftID.AMARANTH_HEART_LAMP, rarity=1, source="shop"
    )

    r1 = await gift_service.recycle_gift(1002, free_gift.id)
    assert r1.coins_refunded == 320
    r2 = await gift_service.recycle_gift(1002, shop_gift.id)
    assert r2.coins_refunded == round(983 * 0.30)
    assert (await database.get_user_config(1002)).coins == 320 + round(983 * 0.30)

    # Double recycle is rejected.
    with pytest.raises(ValueError, match="Gift not found"):
        await gift_service.recycle_gift(1002, free_gift.id)


async def test_qquiz_group_flow_concurrency_daily_cap_and_small_group_guard(
    earn_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_group_min_members", 5)
    monkeypatch.setattr(app_config, "coin_qquiz_reward", 70)
    monkeypatch.setattr(app_config, "coin_qquiz_daily_limit", 1)

    # 1. Start quiz in eligible 6-member group (-100500).
    start_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=1001, is_bot=False, first_name="User 0"),
        chat=SimpleNamespace(id=-100500, type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await qquiz_plugin.start_quote_quiz(None, start_msg)  # type: ignore[arg-type]
    start_msg.reply_text.assert_awaited_once()
    markup = start_msg.reply_text.await_args.kwargs["reply_markup"]
    cb_data_list = [
        btn.callback_data for row in markup.inline_keyboard for btn in row
    ]
    assert len(cb_data_list) == 4
    token = cb_data_list[0].split(":")[1]
    round_data = await common.memttlcache.get(f"{qquiz_plugin._QUIZ_ROUND_PREFIX}{token}")
    assert isinstance(round_data, dict)
    correct_idx = int(round_data["correct_idx"])
    wrong_idx = (correct_idx + 1) % 4

    def _make_cq(uid: int, idx: int, chat_id: int = -100500):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=uid, is_bot=False, first_name=f"U{uid}"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP)
            ),
            data=f"qquiz:{token}:{idx}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )

    # Wrong guess by 1002 -> toast only, round stays open, 1002 locked out from retrying.
    cq_wrong = _make_cq(1002, wrong_idx)
    await qquiz_plugin.handle_quote_quiz_answer(None, cq_wrong)  # type: ignore[arg-type]
    assert "猜错" in cq_wrong.answer.await_args.args[0]
    cq_wrong.edit_message_text.assert_not_awaited()

    cq_retry = _make_cq(1002, correct_idx)
    await qquiz_plugin.handle_quote_quiz_answer(None, cq_retry)  # type: ignore[arg-type]
    assert "猜过" in cq_retry.answer.await_args.args[0]

    # Concurrent right guesses by 1001 and 1003 -> exactly ONE wins and gets +70 coins!
    cq_win_a = _make_cq(1001, correct_idx)
    cq_win_b = _make_cq(1003, correct_idx)
    await asyncio.gather(
        qquiz_plugin.handle_quote_quiz_answer(None, cq_win_a),  # type: ignore[arg-type]
        qquiz_plugin.handle_quote_quiz_answer(None, cq_win_b),  # type: ignore[arg-type]
    )
    c1 = (await database.get_user_config(1001)).coins
    c3 = (await database.get_user_config(1003)).coins
    assert sorted([c1, c3]) == [0, 70]
    winner_id = 1001 if c1 == 70 else 1003

    # Winner unlocked first_qquiz milestone!
    ms_list = await economy_service.get_milestones_status(winner_id)
    first_qquiz = next(m for m in ms_list if m.milestone.id == "first_qquiz")
    assert first_qquiz.unlocked is True

    # 2. Daily limit (1) reached for winner -> second win gets 0 coins (fun-only).
    await common.memttlcache.delete(f"{qquiz_plugin._QUIZ_CHAT_CD_PREFIX}-100500")
    start_msg2 = SimpleNamespace(
        from_user=SimpleNamespace(id=winner_id, is_bot=False, first_name="Winner"),
        chat=SimpleNamespace(id=-100500, type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await qquiz_plugin.start_quote_quiz(None, start_msg2)  # type: ignore[arg-type]
    m2 = start_msg2.reply_text.await_args.kwargs["reply_markup"]
    token2 = m2.inline_keyboard[0][0].callback_data.split(":")[1]
    rd2 = await common.memttlcache.get(f"{qquiz_plugin._QUIZ_ROUND_PREFIX}{token2}")
    cq_cap = SimpleNamespace(
        from_user=SimpleNamespace(id=winner_id, is_bot=False, first_name="Winner"),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=-100500, type=ChatType.SUPERGROUP)
        ),
        data=f"qquiz:{token2}:{rd2['correct_idx']}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await qquiz_plugin.handle_quote_quiz_answer(None, cq_cap)  # type: ignore[arg-type]
    assert (await database.get_user_config(winner_id)).coins == 70

    # 3. Small 4-member private group (-100501) lets you play for fun, but awards 0 coins.
    start_tiny = SimpleNamespace(
        from_user=SimpleNamespace(id=1004, is_bot=False, first_name="User 3"),
        chat=SimpleNamespace(id=-100501, type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await qquiz_plugin.start_quote_quiz(None, start_tiny)  # type: ignore[arg-type]
    m3 = start_tiny.reply_text.await_args.kwargs["reply_markup"]
    token3 = m3.inline_keyboard[0][0].callback_data.split(":")[1]
    rd3 = await common.memttlcache.get(f"{qquiz_plugin._QUIZ_ROUND_PREFIX}{token3}")
    cq_tiny = SimpleNamespace(
        from_user=SimpleNamespace(id=1004, is_bot=False, first_name="User 3"),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=-100501, type=ChatType.SUPERGROUP)
        ),
        data=f"qquiz:{token3}:{rd3['correct_idx']}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await qquiz_plugin.handle_quote_quiz_answer(None, cq_tiny)  # type: ignore[arg-type]
    assert (await database.get_user_config(1004)).coins == 0


async def test_greenhouse_earn_milestones_and_recycle_ui_render(earn_db) -> None:
    g = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=2, source="waifu")

    earn_text, earn_markup = await gift_store._render_earn(1001)
    assert "每日日常" in earn_text and "今日委托" in earn_text
    assert earn_markup.inline_keyboard

    miles_text, miles_markup = await gift_store._render_milestones(1001)
    assert "<b>成就</b>" in miles_text
    assert miles_markup.inline_keyboard

    bag_text, bag_markup = await gift_store._render_bag(1001, offset=0)
    assert "回收 +160 币" in bag_text
    assert any(
        btn.callback_data == f"gh:1001:rc:{g.id}:0"
        for row in bag_markup.inline_keyboard
        for btn in row
    )

    rc_text, rc_markup = await gift_store._render_recycle_confirm(1001, g.id, 0)
    assert "+160" in rc_text
    assert any(
        btn.callback_data == f"gh:1001:rcok:{g.id}:0"
        for row in rc_markup.inline_keyboard
        for btn in row
    )


async def test_recycle_blocks_mirror_butterfly_arbitrage_free_drop_laundering_and_keeps_herbarium(
    earn_db,
) -> None:
    # 1. Buy MIRROR_BUTTERFLY at max discount (80% = 1599) -> transfer Legendary (1500 total)
    #    -> receiver recycles (80) = 1580 < 1599 (strictly negative, no positive arbitrage!).
    mb_price_min = gift.compute_gift_price(
        gift.get_gift_by_id(gift.GiftID.MIRROR_BUTTERFLY), base_affection=9999
    )
    assert mb_price_min == 1599
    mb_bought = await database.add_gift_to_user(
        1001, gift.GiftID.MIRROR_BUTTERFLY, rarity=5, source="shop"
    )
    xfer = await gift_service.transfer_gift(1001, 1002, mb_bought.id)
    assert xfer.bonus_coins_each == 750  # 1500 total across both users
    rec_mb = await gift_service.recycle_gift(1002, mb_bought.id)
    assert rec_mb.coins_refunded == gift_service.TRANSFER_RECYCLE_COINS == 80
    assert (xfer.bonus_coins_each * 2 + rec_mb.coins_refunded) < mb_price_min

    # 2. Free Common drop (80 recycle) transferred to another user STILL recycles for 80 (no laundering).
    free_common = await database.add_gift_to_user(
        1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=1, source="waifu"
    )
    await gift_service.transfer_gift(1001, 1003, free_common.id)
    rec_xfer = await gift_service.recycle_gift(1003, free_common.id)
    assert rec_xfer.coins_refunded == 80

    # 3. 3 free Common drops (3*80=240) crafted into 1 Enchanted recycles for 160 < 240 (no laundering).
    for _ in range(3):
        await database.add_gift_to_user(
            1004, gift.GiftID.FIREFLY_WIND_CHIME, rarity=1, source="bottle"
        )
    crafted = await gift_service.craft_upgrade(1004, gift.GiftID.FIREFLY_WIND_CHIME, 1)
    assert gift_service.compute_recycle_value(crafted) == 160

    # 4. Recycling a user's ONLY copy of a crafted gift preserves Herbarium & first_craft / book_3 milestones!
    g_a = await database.add_gift_to_user(
        1005, gift.GiftID.AMARANTH_HEART_LAMP, rarity=3, source="shop"
    )
    g_b = await database.add_gift_to_user(
        1005, gift.GiftID.LUCKY_CLOVER, rarity=2, source="craft"
    )
    g_c = await database.add_gift_to_user(
        1005, gift.GiftID.VOW_LOTUS_SEAL, rarity=1, source="shop"
    )
    for g_row in (g_a, g_b, g_c):
        await gift_service.recycle_gift(1005, g_row.id)
    assert await database.count_user_gifts(1005, sent=False) == 0

    herb = {e.gift_id: e for e in await gift_service.get_herbarium(1005)}
    assert herb[gift.GiftID.AMARANTH_HEART_LAMP].unlocked is True
    assert herb[gift.GiftID.AMARANTH_HEART_LAMP].max_rarity == 3
    assert herb[gift.GiftID.LUCKY_CLOVER].unlocked is True
    assert herb[gift.GiftID.VOW_LOTUS_SEAL].unlocked is True

    m_claim = await economy_service.claim_all_milestones(1005)
    assert "花房新手" in m_claim.claimed_titles  # book_3 preserved!
    assert "花艺进阶" in m_claim.claimed_titles  # first_craft preserved!


async def test_concurrent_user_config_writers_do_not_clobber_each_other(earn_db) -> None:
    await database.add_user_coins(1001, 5000)
    d = date(2026, 12, 26)
    await asyncio.gather(
        economy_service.daily_checkin(1001, today=d),
        database.patch_user_config(1001, lang="en"),
        database.update_user_affection(1001, 42),
        database.buy_gift_for_user(
            1001, gift.GiftID.AMARANTH_HEART_LAMP, rarity=1, price_override=500
        ),
    )
    cfg = await database.get_user_config(1001)
    assert cfg.lang == "en"
    assert cfg.affection == 42
    assert cfg.checkin_last_day == d.isoformat()
    assert cfg.checkin_streak == 1
    assert cfg.coins == 5000 + economy_service.CHECKIN_REWARDS[0] - 500


async def test_quest_throttle_qquiz_zero_limit_small_group_and_dm_flow(
    earn_db, monkeypatch
) -> None:
    # 1. Quest min_interval_seconds throttles rapid chat_msg updates.
    # Find a date where chat_msg is in 1001's 3 daily quests.
    target_day = None
    for offset in range(30):
        cand = date(2026, 12, 1) + timedelta(days=offset)
        if any(
            q.key == "chat_msg"
            for q in economy_service.get_daily_quests_for_user(1001, cand.isoformat())
        ):
            target_day = cand
            break
    assert target_day is not None
    assert (
        await economy_service.record_quest_progress(
            1001, "chat_msg", min_interval_seconds=30, today=target_day
        )
        is True
    )
    assert (
        await economy_service.record_quest_progress(
            1001, "chat_msg", min_interval_seconds=30, today=target_day
        )
        is False
    )

    # 2. coin_qquiz_daily_limit = 0 disables coin rewards (NOT unlimited!).
    monkeypatch.setattr(app_config, "coin_qquiz_reward", 70)
    monkeypatch.setattr(app_config, "coin_qquiz_daily_limit", 0)
    assert await qquiz_plugin._grant_qquiz_reward(1001, -100500) == 0

    # 3. Small group (-100501) advertises fun-only and does NOT unlock first_qquiz milestone.
    monkeypatch.setattr(app_config, "coin_group_min_members", 5)
    monkeypatch.setattr(app_config, "coin_qquiz_daily_limit", 5)
    start_tiny = SimpleNamespace(
        from_user=SimpleNamespace(id=1005, is_bot=False, first_name="U5"),
        chat=SimpleNamespace(id=-100501, type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await qquiz_plugin.start_quote_quiz(None, start_tiny)  # type: ignore[arg-type]
    prompt_text = start_tiny.reply_text.await_args.args[0]
    assert "纯娱乐模式" in prompt_text
    tok = start_tiny.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1]
    rd = await common.memttlcache.get(f"{qquiz_plugin._QUIZ_ROUND_PREFIX}{tok}")
    cq = SimpleNamespace(
        from_user=SimpleNamespace(id=1005, is_bot=False, first_name="U5"),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=-100501, type=ChatType.SUPERGROUP)
        ),
        data=f"qquiz:{tok}:{rd['correct_idx']}",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await qquiz_plugin.handle_quote_quiz_answer(None, cq)  # type: ignore[arg-type]
    ms = next(
        m for m in await economy_service.get_milestones_status(1005)
        if m.milestone.id == "first_qquiz"
    )
    assert ms.unlocked is False

    # 4. DM /qquiz is ignored (group-only).
    dm_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=1001, is_bot=False, first_name="U1"),
        chat=SimpleNamespace(id=1001, type=ChatType.PRIVATE),
        reply_text=AsyncMock(),
    )
    await qquiz_plugin.start_quote_quiz(None, dm_msg)  # type: ignore[arg-type]
    dm_msg.reply_text.assert_not_awaited()

    # 5. Bot caller and group /checkin or /tasks are ignored (DM-only); DM /tasks does not auto-checkin.
    bot_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=9999, is_bot=True, first_name="Bot"),
        chat=SimpleNamespace(id=9999, type=ChatType.PRIVATE),
        command=["checkin"],
        reply_text=AsyncMock(),
    )
    await gift_store.checkin_command(SimpleNamespace(me=SimpleNamespace(username="kmua")), bot_msg)  # type: ignore[arg-type]
    bot_msg.reply_text.assert_not_awaited()

    grp_checkin_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=1006, is_bot=False, first_name="U6"),
        chat=SimpleNamespace(id=-100500, type=ChatType.SUPERGROUP),
        command=["checkin"],
        reply_text=AsyncMock(),
    )
    await gift_store.checkin_command(SimpleNamespace(me=SimpleNamespace(username="kmua")), grp_checkin_msg)  # type: ignore[arg-type]
    grp_checkin_msg.reply_text.assert_not_awaited()
    assert (await database.get_user_config(1006)).checkin_last_day is None

    dm_tasks_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=1006, is_bot=False, first_name="U6"),
        chat=SimpleNamespace(id=1006, type=ChatType.PRIVATE),
        command=["tasks"],
        reply_text=AsyncMock(),
    )
    await gift_store.checkin_command(SimpleNamespace(me=SimpleNamespace(username="kmua")), dm_tasks_msg)  # type: ignore[arg-type]
    assert "每日日常" in dm_tasks_msg.reply_text.await_args.args[0]
    assert (await database.get_user_config(1006)).checkin_last_day is None

