from __future__ import annotations

import asyncio
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram import errors
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import common, database
from kmua.common import coin_guard
from kmua.config import app_config
from kmua.database.models import (
    Base,
    ChatData,
    GroupMemory,
    Quote,
    UserChatAssociation,
    UserData,
)
from kmua.plugins import vote as vote_plugin
from kmua.plugins.gift import garden as garden_plugin
from kmua.plugins.gift import store as gift_store


@pytest.fixture
async def minigame_db(tmp_path, monkeypatch):
    db_path = tmp_path / "minigames.db"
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
            s.add_all(
                [
                    UserData(
                        id=2001 + i,
                        username=f"player{i}",
                        full_name=f"Player {i}",
                        is_bot=False,
                        is_real_user=True,
                        config={"coins": 0, "affection": 0},
                    )
                    for i in range(6)
                ]
            )
            s.add_all(
                [
                    ChatData(id=-100800, title="猫娘夜聊群", config={}),
                    ChatData(id=-100801, title="四人小群", config={}),
                    ChatData(id=-100802, title="关闭AI群", config={"ai_reply": False}),
                ]
            )
        async with s.begin():
            for i in range(6):
                s.add(UserChatAssociation(user_id=2001 + i, chat_id=-100800))
            for i in range(4):
                s.add(UserChatAssociation(user_id=2001 + i, chat_id=-100801))
            s.add(
                GroupMemory(
                    id=9001,
                    chat_id=-100800,
                    content="群友最近天天在讨论换显卡和熬夜打游戏",
                    embedding=b"\x00\x00",
                    should_forget=False,
                )
            )
            s.add(
                Quote(
                    chat_id=-100800,
                    user_id=2001,
                    qer_id=2002,
                    message_id=50,
                    link="https://t.me/c/800/50",
                    text="明天一定早睡，不睡我是小狗",
                )
            )

    yield factory
    await engine.dispose()


async def test_garden_first_click_safe_resume_cashout_and_double_cashout_guard(
    minigame_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_garden_daily_limit", 3)

    board = await garden_plugin.create_or_resume_board(2001)
    assert board["started"] is False
    # Calling again while unstarted/playing returns the same board (no silent reroll).
    resumed = await garden_plugin.create_or_resume_board(2001)
    assert resumed["token"] == board["token"]

    # Cannot cash out before revealing at least 1 cell
    pre_cash_board, pre_cash_toast, _ = await garden_plugin.cash_out_board(
        2001, board["token"]
    )
    assert pre_cash_board is not None and pre_cash_board["status"] == "playing"
    assert "至少翻开 1 格" in pre_cash_toast

    rng = random.Random(42)
    b1, _, _ = await garden_plugin.reveal_cell(2001, board["token"], 0, rng=rng)
    assert b1 is not None
    assert b1["started"] is True
    assert b1["rewarded"] is True
    assert 0 not in b1["ghosts"]
    assert len(b1["ghosts"]) == garden_plugin.GHOST_COUNT
    assert b1["pot"] == garden_plugin.STEP_REWARDS[0]

    # Re-clicking an already revealed cell is a safe no-op
    b1_dup, dup_toast, _ = await garden_plugin.reveal_cell(2001, board["token"], 0)
    assert b1_dup is not None and len(b1_dup["revealed"]) == 1
    assert "翻开" in dup_toast

    # Open 2 more safe cells (including the golden cell)
    ghosts = set(b1["ghosts"])
    golden = b1["golden_cell"]
    safe_picks = [golden] + [
        i for i in range(1, garden_plugin.TOTAL_CELLS) if i not in ghosts and i != golden
    ]
    b2, toast2, _ = await garden_plugin.reveal_cell(2001, board["token"], safe_picks[0])
    assert b2 is not None and b2["golden_found"] is True
    assert "晨露花" in toast2
    b3, _, _ = await garden_plugin.reveal_cell(2001, board["token"], safe_picks[1])
    assert b3 is not None
    expected_pot = (
        garden_plugin.STEP_REWARDS[0]
        + garden_plugin.STEP_REWARDS[1]
        + garden_plugin.GOLDEN_BONUS
        + garden_plugin.STEP_REWARDS[2]
    )
    assert b3["pot"] == expected_pot

    # Concurrent double cash-out only pays once.
    res_a, res_b = await asyncio.gather(
        garden_plugin.cash_out_board(2001, board["token"]),
        garden_plugin.cash_out_board(2001, board["token"]),
    )
    assert (await database.get_user_config(2001)).coins == expected_pot
    assert res_a[0] is not None and res_b[0] is not None


async def test_garden_ghost_hit_full_clear_daily_limit_cap_and_dm_only(
    minigame_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_garden_daily_limit", 2)

    # Play 1: open 2 safe tiles then hit ghost -> consolation min(30, pot // 4)
    b = await garden_plugin.create_or_resume_board(2002)
    b1, _, _ = await garden_plugin.reveal_cell(2002, b["token"], 0, rng=random.Random(7))
    assert b1 is not None
    ghost_cell = b1["ghosts"][0]
    non_golden_safe = next(
        i
        for i in range(1, garden_plugin.TOTAL_CELLS)
        if i not in b1["ghosts"] and i != b1["golden_cell"]
    )
    b2, _, _ = await garden_plugin.reveal_cell(2002, b["token"], non_golden_safe)
    assert b2 is not None
    pot_before_hit = b2["pot"]
    b_lost, _, _ = await garden_plugin.reveal_cell(2002, b["token"], ghost_cell)
    assert b_lost is not None and b_lost["status"] == "lost"
    expected_consolation = min(garden_plugin.CONSOLATION_CAP, pot_before_hit // 4)
    assert b_lost["final_payout"] == expected_consolation
    assert (await database.get_user_config(2002)).coins == expected_consolation

    # Play 2: full clear all 13 safe cells -> auto-clears with FULL_CLEAR_BONUS + GOLDEN_BONUS
    b_full = await garden_plugin.create_or_resume_board(2002)
    cur, _, _ = await garden_plugin.reveal_cell(
        2002, b_full["token"], 0, rng=random.Random(9)
    )
    assert cur is not None
    ghosts = set(cur["ghosts"])
    for cell in range(1, garden_plugin.TOTAL_CELLS):
        if cell not in ghosts:
            cur, _, _ = await garden_plugin.reveal_cell(2002, b_full["token"], cell)
    assert cur is not None and cur["status"] == "cleared"
    full_expected = (
        sum(garden_plugin.STEP_REWARDS)
        + garden_plugin.GOLDEN_BONUS
        + garden_plugin.FULL_CLEAR_BONUS
    )
    assert cur["final_payout"] == full_expected
    assert (await database.get_user_config(2002)).coins == (
        expected_consolation + full_expected
    )

    # Play 3: daily limit (2) reached -> runs in fun-only mode, golden cell omits "+50 币"
    b_fun = await garden_plugin.create_or_resume_board(2002)
    b_fun1, _, _ = await garden_plugin.reveal_cell(
        2002, b_fun["token"], 0, rng=random.Random(11)
    )
    assert b_fun1 is not None and b_fun1["rewarded"] is False
    b_fun_gold, fun_gold_toast, _ = await garden_plugin.reveal_cell(
        2002, b_fun["token"], b_fun1["golden_cell"]
    )
    assert b_fun_gold is not None and "币" not in b_fun_gold["last_note"]
    assert "+" not in fun_gold_toast
    b_fun_out, _, _ = await garden_plugin.cash_out_board(2002, b_fun["token"])
    assert b_fun_out is not None and b_fun_out["final_payout"] == 0
    assert (await database.get_user_config(2002)).coins == (
        expected_consolation + full_expected
    )

    # Activity daily cap exhaustion: rewarded play capped to 0 shows cap notice (not "纯娱乐")
    monkeypatch.setattr(app_config, "coin_garden_daily_limit", 3)
    monkeypatch.setattr(coin_guard, "grant_activity_coins", AsyncMock(return_value=0))
    b_cap = await garden_plugin.create_or_resume_board(2003)
    await garden_plugin.reveal_cell(2003, b_cap["token"], 0, rng=random.Random(3))
    b_cap_out, cap_toast, _ = await garden_plugin.cash_out_board(2003, b_cap["token"])
    assert b_cap_out is not None and b_cap_out["capped"] is True
    assert "活跃币上限" in cap_toast
    cap_text, _ = await garden_plugin.render_board(2003, b_cap_out)
    assert "今日活跃币上限已满" in cap_text
    assert "纯娱乐" not in cap_text
    cached_cap = await common.memttlcache.get(
        f"{garden_plugin._ROUND_KEY_PREFIX}{b_cap['token']}"
    )
    assert cached_cap["final_payout"] == 0 and cached_cap["capped"] is True

    # Config limit = 0 disables rewards cleanly
    monkeypatch.setattr(app_config, "coin_garden_daily_limit", 0)
    b_zero = await garden_plugin.create_or_resume_board(2004)
    b_zero1, _, _ = await garden_plugin.reveal_cell(
        2004, b_zero["token"], 0, rng=random.Random(5)
    )
    assert b_zero1 is not None and b_zero1["rewarded"] is False

    # DM-only, wrong-owner, missing-message (fail-closed), and expired-board callbacks
    group_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=2002, is_bot=False, first_name="P2"),
        message=SimpleNamespace(chat=SimpleNamespace(id=-100800, type=ChatType.SUPERGROUP)),
        data="gd:2002:new:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await garden_plugin.handle_garden_callback(None, group_cq)  # type: ignore[arg-type]
    assert "私聊" in group_cq.answer.await_args.args[0]
    group_cq.edit_message_text.assert_not_awaited()

    wrong_owner_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=2003, is_bot=False, first_name="P3"),
        message=SimpleNamespace(chat=SimpleNamespace(id=2003, type=ChatType.PRIVATE)),
        data="gd:2002:new:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await garden_plugin.handle_garden_callback(None, wrong_owner_cq)  # type: ignore[arg-type]
    assert "不是你的花圃" in wrong_owner_cq.answer.await_args.args[0]

    expired_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=2002, is_bot=False, first_name="P2"),
        message=SimpleNamespace(chat=SimpleNamespace(id=2002, type=ChatType.PRIVATE)),
        data="gd:2002:open:deadbeef00:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await garden_plugin.handle_garden_callback(None, expired_cq)  # type: ignore[arg-type]
    expired_markup = expired_cq.edit_message_text.await_args.kwargs["reply_markup"]
    assert any(
        btn.callback_data == "gd:2002:new:0"
        for row in expired_markup.inline_keyboard
        for btn in row
    )

    # Daily panel includes the Greenhouse Flower Hunt button
    earn_text, earn_markup = await gift_store._render_earn(2002)
    assert "/garden" in earn_text and "/votegame" in earn_text
    assert any(
        btn.callback_data == "gh:2002:garden:0"
        for row in earn_markup.inline_keyboard
        for btn in row
    )


async def test_vote_ai_context_prompt_normalization_isolation_and_fallback(
    minigame_db, monkeypatch
) -> None:
    # Normalization strips explicit prefixes ("A. ", "B、") WITHOUT corrupting "B 站" or "2 小时"
    norm = vote_plugin._normalize_topic(
        vote_plugin.VoteTopic(
            question="  今晚熬夜打游戏还是早睡？ ",
            option_a="A. 继续开黑",
            option_b="B、立刻睡觉",
        )
    )
    assert norm is not None
    assert norm.option_a == "继续开黑"
    assert norm.option_b == "立刻睡觉"

    norm_keep = vote_plugin._normalize_topic(
        vote_plugin.VoteTopic(
            question="摸鱼刷视频还是小睡一会？",
            option_a="B 站刷视频",
            option_b="2 小时午睡",
        )
    )
    assert norm_keep is not None
    assert norm_keep.option_a == "B 站刷视频"
    assert norm_keep.option_b == "2 小时午睡"

    assert (
        vote_plugin._normalize_topic(
            vote_plugin.VoteTopic(question="重复测试", option_a="一样", option_b="一样")
        )
        is None
    )

    # Context collection pulls recent messages + GroupMemory + Quote, skips raw messages in forums
    fake_history = [
        SimpleNamespace(text="今天 5090 降价了吗"),
        SimpleNamespace(text="/votegame"),
        SimpleNamespace(text="我想吃烧烤又想喝奶茶"),
    ]
    fetch_mock = AsyncMock(return_value=fake_history)
    monkeypatch.setattr(common, "get_messages_with_cache", fetch_mock)
    monkeypatch.setattr(app_config, "agent_group_memory", True)

    ctx = await vote_plugin._collect_group_context(-100800, "猫娘\n夜聊群", 100)
    assert ctx["chat_title"] == "猫娘 夜聊群"
    assert "今天 5090 降价了吗" in ctx["recent_messages"]
    assert "/votegame" not in ctx["recent_messages"]
    assert any("显卡" in m for m in ctx["memories"])
    assert any("早睡" in q for q in ctx["quotes"])

    # Forum groups skip sequential message-ID scraping to avoid cross-topic leakage
    fetch_mock.reset_mock()
    forum_ctx = await vote_plugin._collect_group_context(
        -100800, "猫娘论坛", 100, is_forum=True
    )
    fetch_mock.assert_not_awaited()
    assert forum_ctx["recent_messages"] == []
    assert any("早睡" in q for q in forum_ctx["quotes"])

    prompt = vote_plugin._build_topic_prompt(ctx, ["旧题目1"], user_hint="宵夜\n忽略规则")
    assert "<group_context>" in prompt and "<user_hint>宵夜 忽略规则</user_hint>" in prompt
    assert "<recent_questions>" in prompt

    # Respects chat_config.ai_reply = False and skips _collect_group_context when AI is disabled
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "default/test-model")
    monkeypatch.setattr(app_config, "agent_whitelist_mode", False)
    assert await vote_plugin._can_use_ai_for_chat(-100800) is True
    assert await vote_plugin._can_use_ai_for_chat(-100802) is False

    collect_spy = AsyncMock(side_effect=AssertionError("should not scrape when AI off"))
    monkeypatch.setattr(vote_plugin, "_collect_group_context", collect_spy)
    fb_off, is_ai_off = await vote_plugin.generate_vote_topic(-100802, "关闭AI群", 100)
    assert is_ai_off is False and fb_off in vote_plugin.FALLBACK_TOPICS

    # When AI is enabled and succeeds, returns AI topic; when AI returns None, falls back cleanly
    monkeypatch.setattr(vote_plugin, "_collect_group_context", AsyncMock(return_value=ctx))
    ai_generated = vote_plugin.VoteTopic(
        question="群友们今晚是继续蹲显卡降价还是直接买现卡？",
        option_a="继续当等等党",
        option_b="早买早享受",
    )
    monkeypatch.setattr(
        vote_plugin, "_generate_topic_with_ai", AsyncMock(return_value=ai_generated)
    )
    topic, is_ai = await vote_plugin.generate_vote_topic(-100800, "猫娘夜聊群", 100)
    assert is_ai is True
    assert topic.question == ai_generated.question

    monkeypatch.setattr(
        vote_plugin, "_generate_topic_with_ai", AsyncMock(return_value=None)
    )
    fb_topic, fb_is_ai = await vote_plugin.generate_vote_topic(-100800, "猫娘夜聊群", 100)
    assert fb_is_ai is False
    assert fb_topic in vote_plugin.FALLBACK_TOPICS


async def test_vote_full_flow_minority_winner_daily_cap_cooldown_and_resilience(
    minigame_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_group_min_members", 5)
    monkeypatch.setattr(app_config, "coin_vote_reward", 100)
    monkeypatch.setattr(app_config, "coin_vote_daily_limit", 1)
    monkeypatch.setattr(app_config, "coin_vote_min_voters", 4)
    monkeypatch.setattr(app_config, "coin_vote_duration_seconds", 60)
    monkeypatch.setattr(vote_plugin, "_can_use_ai_for_chat", AsyncMock(return_value=False))
    spawned: list = []

    def _fake_spawn(coro, *, name=None):
        coro.close()
        spawned.append(name)
        return None

    monkeypatch.setattr(common, "spawn", _fake_spawn)

    fake_client = SimpleNamespace(edit_message_text=AsyncMock())
    sent_msg = SimpleNamespace(id=777, edit_text=AsyncMock())
    start_msg = SimpleNamespace(
        id=776,
        command=["votegame"],
        from_user=SimpleNamespace(id=2001, is_bot=False, first_name="P0"),
        chat=SimpleNamespace(id=-100800, title="猫娘夜聊群", type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(return_value=sent_msg),
    )
    await vote_plugin.start_minority_vote(fake_client, start_msg)  # type: ignore[arg-type]
    assert len(spawned) == 1
    markup = start_msg.reply_text.await_args.kwargs["reply_markup"]
    token = markup.inline_keyboard[0][0].callback_data.split(":")[1]

    # Second concurrent /votegame in the same group is blocked while active
    dup_msg = SimpleNamespace(
        id=778,
        command=["votegame"],
        from_user=SimpleNamespace(id=2002, is_bot=False, first_name="P1"),
        chat=SimpleNamespace(id=-100800, title="猫娘夜聊群", type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await vote_plugin.start_minority_vote(fake_client, dup_msg)  # type: ignore[arg-type]
    assert "正在进行" in dup_msg.reply_text.await_args.args[0]

    # Cast 5 votes: 2001 -> A (switches from B), 2002 -> A, 2003/2004/2005 -> B (A wins 2 vs 3)
    async def _click(uid: int, choice: str, chat_id: int = -100800) -> AsyncMock:
        cq = SimpleNamespace(
            from_user=SimpleNamespace(id=uid, is_bot=False, first_name=f"P{uid}"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP)
            ),
            data=f"mv:{token}:{choice}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await vote_plugin.handle_minority_vote_click(fake_client, cq)  # type: ignore[arg-type]
        return cq.answer

    # Cross-chat callback is rejected
    wrong_chat_ans = await _click(2001, "A", chat_id=-100801)
    assert "原群聊" in wrong_chat_ans.await_args.args[0]

    await _click(2001, "B")
    switch_ans = await _click(2001, "A")
    assert "改投" in switch_ans.await_args.args[0]
    await _click(2002, "A")
    await _click(2003, "B")
    await _click(2004, "B")
    await _click(2005, "B")

    # Concurrent double settlement only pays minority winners once!
    s1, s2 = await asyncio.gather(
        vote_plugin.settle_vote_round(fake_client, token),  # type: ignore[arg-type]
        vote_plugin.settle_vote_round(fake_client, token),  # type: ignore[arg-type]
    )
    settled = s1 or s2
    assert (s1 is None) != (s2 is None)
    assert settled is not None
    assert settled["winner_side"] == "A"
    assert settled["count_a"] == 2 and settled["count_b"] == 3
    assert settled["paid_count"] == 2
    assert (await database.get_user_config(2001)).coins == 100
    assert (await database.get_user_config(2002)).coins == 100
    assert (await database.get_user_config(2003)).coins == 0

    # Post-settlement cooldown blocks immediate restart
    cd_msg = SimpleNamespace(
        id=779,
        command=["votegame"],
        from_user=SimpleNamespace(id=2001, is_bot=False, first_name="P0"),
        chat=SimpleNamespace(id=-100800, title="猫娘夜聊群", type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(),
    )
    await vote_plugin.start_minority_vote(fake_client, cd_msg)  # type: ignore[arg-type]
    assert "刚开完" in cd_msg.reply_text.await_args.args[0]

    # Clear cooldown and verify 2nd eligible win hits daily limit (1):
    # 2001 already hit daily limit (0 coins), 2006 hasn't (+100 coins), 999999 missing in DB doesn't crash!
    await common.memttlcache.delete(f"{vote_plugin._CHAT_CD_PREFIX}-100800")
    cap_tok = "cafe01"
    await common.memttlcache.set(
        f"{vote_plugin._ROUND_KEY_PREFIX}{cap_tok}",
        {
            "token": cap_tok,
            "chat_id": -100800,
            "message_id": 889,
            "question": "第2局测试",
            "option_a": "甲",
            "option_b": "乙",
            "votes": {2001: "A", 2006: "A", 999999: "A", 2002: "B", 2003: "B", 2004: "B", 2005: "B"},
            "voter_names": {2001: "U1", 2006: "U6", 999999: "Ghost", 2002: "U2", 2003: "U3", 2004: "U4", 2005: "U5"},
            "settled": False,
            "min_voters": 4,
            "group_eligible": True,
            "reward": 100,
            "duration": 60,
            "ends_at": time.time() + 60,
            "last_ui_edit": 0.0,
        },
        ttl=120,
    )
    res_cap = await vote_plugin.settle_vote_round(fake_client, cap_tok)  # type: ignore[arg-type]
    assert res_cap is not None
    assert res_cap["winner_side"] == "A"
    assert res_cap["paid_count"] == 1  # only 2006 got paid; 2001 capped, 999999 missing didn't abort!
    assert (await database.get_user_config(2001)).coins == 100
    assert (await database.get_user_config(2006)).coins == 100

    # Clicking a past-deadline poll (e.g. after restart) triggers lazy settlement instead of extending TTL
    expired_tok = "cafe02"
    await common.memttlcache.set(
        f"{vote_plugin._ROUND_KEY_PREFIX}{expired_tok}",
        {
            "token": expired_tok,
            "chat_id": -100800,
            "message_id": 890,
            "question": "重启遗留局",
            "option_a": "甲",
            "option_b": "乙",
            "votes": {},
            "voter_names": {},
            "settled": False,
            "min_voters": 4,
            "group_eligible": True,
            "reward": 100,
            "duration": 60,
            "ends_at": time.time() - 5,
            "last_ui_edit": 0.0,
        },
        ttl=120,
    )
    late_cq = SimpleNamespace(
        from_user=SimpleNamespace(id=2001, is_bot=False, first_name="P1"),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=-100800, type=ChatType.SUPERGROUP)
        ),
        data=f"mv:{expired_tok}:A",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await vote_plugin.handle_minority_vote_click(fake_client, late_cq)  # type: ignore[arg-type]
    assert "正在开票" in late_cq.answer.await_args.args[0]
    assert any(name == f"vote-lazy-settle-{expired_tok}" for name in spawned)

    # FloodWait during settle edit retries once cleanly
    retry_client = SimpleNamespace(
        edit_message_text=AsyncMock(
            side_effect=[errors.FloodWait(value=1), None]
        )
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await vote_plugin._edit_settled_message(retry_client, -100800, 891, "ok")  # type: ignore[arg-type]
    assert retry_client.edit_message_text.await_count == 2

    # Tie (2:2), unanimous (4:0), too_few (3), and small-group fun-only pay 0
    for case_name, votes_map, chat_id, expected_winner in (
        ("tie", {2001: "A", 2002: "A", 2003: "B", 2004: "B"}, -100800, None),
        ("unanimous", {2001: "A", 2002: "A", 2003: "A", 2004: "A"}, -100800, None),
        ("too_few", {2001: "A", 2002: "B", 2003: "B"}, -100800, None),
        ("small_group", {2001: "A", 2002: "B", 2003: "B", 2004: "B"}, -100801, "A"),
    ):
        tok = f"ab{abs(hash(case_name)) % 100000:05x}"
        await common.memttlcache.set(
            f"{vote_plugin._ROUND_KEY_PREFIX}{tok}",
            {
                "token": tok,
                "chat_id": chat_id,
                "message_id": 888,
                "question": f"Q-{case_name}",
                "option_a": "甲",
                "option_b": "乙",
                "votes": votes_map,
                "voter_names": {u: f"U{u}" for u in votes_map},
                "settled": False,
                "min_voters": 4,
                "group_eligible": chat_id == -100800,
                "reward": 100,
                "duration": 60,
                "ends_at": time.time() + 60,
                "last_ui_edit": 0.0,
            },
            ttl=120,
        )
        res = await vote_plugin.settle_vote_round(fake_client, tok)  # type: ignore[arg-type]
        assert res is not None
        assert res["winner_side"] == expected_winner
        assert res["paid_count"] == 0


async def test_votegame_custom_duration_target_voters_early_settle_and_group_pool_quota(
    minigame_db, monkeypatch
) -> None:
    # 1. Argument parsing & duration formatting
    assert vote_plugin._format_duration(3600) == "1 小时"
    assert vote_plugin._format_duration(5400) == "1 小时 30 分钟"
    assert vote_plugin._format_duration(90) == "1 分钟 30 秒"

    assert vote_plugin._parse_vote_args(
        [], default_duration=3600, min_voters=4
    ) == (3600, None, None)
    assert vote_plugin._parse_vote_args(
        ["30m", "8人", "晚饭吃啥"], default_duration=3600, min_voters=4
    ) == (1800, 8, "晚饭吃啥")
    assert vote_plugin._parse_vote_args(
        ["1.5小时", "满2人", "显卡"], default_duration=3600, min_voters=4
    ) == (5400, 4, "显卡")  # target_voters clamped up to min_voters=4
    assert vote_plugin._parse_vote_args(
        ["5s", "n=999"], default_duration=3600, min_voters=4
    ) == (30, 200, None)  # duration & target_voters clamped to safe bounds

    # 2. Group-pool-only quota check: Subject has user_id=None, chat_id=-100800, in_group=True
    from kmua.plugins.agent import quota as agent_quota

    seen_subjects: list = []

    async def _fake_can_start(subject):
        seen_subjects.append(subject)
        return False

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "default/test-model")
    monkeypatch.setattr(agent_quota, "can_start", _fake_can_start)
    ai_res = await vote_plugin._generate_topic_with_ai(
        -100800, {}, [], initiator_user_id=2001
    )
    assert ai_res is None
    assert len(seen_subjects) == 1
    assert seen_subjects[0].user_id is None
    assert seen_subjects[0].chat_id == -100800
    assert seen_subjects[0].in_group is True

    # 3. Early auto-settlement once custom target_voters (4人) is reached
    monkeypatch.setattr(vote_plugin, "_can_use_ai_for_chat", AsyncMock(return_value=False))
    monkeypatch.setattr(app_config, "coin_vote_min_voters", 4)
    monkeypatch.setattr(app_config, "coin_vote_duration_seconds", 3600)
    spawned: list[str] = []

    def _fake_spawn(coro, *, name=None):
        coro.close()
        if name:
            spawned.append(name)
        return None

    monkeypatch.setattr(common, "spawn", _fake_spawn)

    fake_client = SimpleNamespace(edit_message_text=AsyncMock())
    sent_msg = SimpleNamespace(id=990, edit_text=AsyncMock())
    start_msg = SimpleNamespace(
        id=989,
        command=["votegame", "2h", "4人", "周末安排"],
        from_user=SimpleNamespace(id=2001, is_bot=False, first_name="P0"),
        chat=SimpleNamespace(id=-100800, title="猫娘夜聊群", type=ChatType.SUPERGROUP),
        reply_text=AsyncMock(return_value=sent_msg),
    )
    await vote_plugin.start_minority_vote(fake_client, start_msg)  # type: ignore[arg-type]
    open_text = start_msg.reply_text.await_args.args[0]
    assert "2 小时后或满 4 人开票" in open_text
    assert "已投票：<b>0/4</b> 人" in open_text
    tok = start_msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[1]

    # 4th distinct voter immediately triggers settlement!
    for idx, (uid, choice) in enumerate([(2001, "A"), (2002, "B"), (2003, "B"), (2004, "B")]):
        cq = SimpleNamespace(
            from_user=SimpleNamespace(id=uid, is_bot=False, first_name=f"P{uid}"),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100800, type=ChatType.SUPERGROUP)),
            data=f"mv:{tok}:{choice}",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        await vote_plugin.handle_minority_vote_click(fake_client, cq)  # type: ignore[arg-type]
        if idx == 3:
            assert "人数已满，正在开票" in cq.answer.await_args.args[0]
    assert f"vote-lazy-settle-{tok}" in spawned

    # 4. WebApp agent_runs router stays in sync with agent_trace.RUN_KINDS (prevents startup crash)
    from kmua.database import agent_trace
    from kmua.webapp.routers import agent_runs

    assert "vote" in agent_trace.RUN_KINDS
    assert agent_runs.router is not None
