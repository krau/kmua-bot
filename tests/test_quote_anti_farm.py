from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kmua import common
from kmua.config import app_config
from kmua.plugins.quote import quote as quote_mod


def _make_db_user(
    user_id: int, *, is_real_user: bool = True, is_bot: bool = False
) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, is_real_user=is_real_user, is_bot=is_bot)


def _make_quote_message(
    msg_id: int,
    *,
    text: str | None = None,
    photo: object | None = None,
    sticker: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=msg_id,
        text=text,
        photo=photo,
        sticker=sticker,
        animation=None,
        video=None,
        voice=None,
        audio=None,
        video_note=None,
        document=None,
        poll=None,
        reply_text=AsyncMock(),
        pin=AsyncMock(),
    )


@pytest.fixture
async def quote_env(monkeypatch):
    await common.memttlcache.cache.clear()
    monkeypatch.setattr(app_config, "coin_add_chance_for_user_make_quote", 1.0)
    monkeypatch.setattr(app_config, "coin_add_chance_for_quote_user", 1.0)
    monkeypatch.setattr(app_config, "coin_quote_min_text_length", 4)
    monkeypatch.setattr(app_config, "coin_quote_msg_cooldown", 86400)
    monkeypatch.setattr(app_config, "coin_quote_user_cooldown", 180)
    monkeypatch.setattr(app_config, "coin_quote_author_cooldown", 180)
    monkeypatch.setattr(app_config, "coin_quote_pair_cooldown", 600)
    monkeypatch.setattr(app_config, "coin_quote_daily_limit", 10)
    monkeypatch.setattr(quote_mod.common, "random_chance", lambda _p: True)
    add_coins = AsyncMock()
    monkeypatch.setattr(quote_mod.database, "add_user_coins", add_coins)
    try:
        yield add_coins
    finally:
        await common.memttlcache.cache.clear()


async def test_valid_quote_rewards_both_users(quote_env) -> None:
    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(101, text="这是一句很正常的语录")

    rewarded_quoter, rewarded_author = await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg, "https://t.me/testgroup/101"
    )
    assert (rewarded_quoter, rewarded_author) == (True, True)
    assert [call.args[0] for call in quote_env.await_args_list] == [1001, 2002]


async def test_short_garbage_text_skips_coins(quote_env) -> None:
    alice = _make_db_user(1001)
    bob = _make_db_user(2002)

    for idx, garbage in enumerate(["1", "2", "a", "...", "12345", "   草  "]):
        msg = _make_quote_message(200 + idx, text=garbage)
        result = await quote_mod._maybe_reward_quote_coins(
            alice, bob, msg, f"https://t.me/testgroup/{200 + idx}"
        )
        assert result == (False, False), f"Expected no reward for {garbage!r}"

    quote_env.assert_not_awaited()


async def test_media_quote_without_text_is_eligible(quote_env) -> None:
    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(301, text=None, sticker=object())

    result = await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg, "https://t.me/testgroup/301"
    )
    assert result == (True, True)
    assert quote_env.await_count == 2


async def test_self_quote_skips_coins(quote_env) -> None:
    alice = _make_db_user(1001)
    msg = _make_quote_message(401, text="自己引用自己的长消息")

    result = await quote_mod._maybe_reward_quote_coins(
        alice, alice, msg, "https://t.me/testgroup/401"
    )
    assert result == (False, False)
    quote_env.assert_not_awaited()


async def test_duplicate_message_link_only_rewards_once(quote_env, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "coin_quote_user_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_author_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_pair_cooldown", 0)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(501, text="同一条消息删除后重引")
    link = "https://t.me/testgroup/501"

    assert await quote_mod._maybe_reward_quote_coins(alice, bob, msg, link) == (
        True,
        True,
    )
    assert await quote_mod._maybe_reward_quote_coins(alice, bob, msg, link) == (
        False,
        False,
    )
    assert quote_env.await_count == 2


async def test_pair_cooldown_blocks_mutual_back_and_forth(
    quote_env, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_quote_user_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_author_cooldown", 0)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg1 = _make_quote_message(601, text="互刷第一条消息内容")
    msg2 = _make_quote_message(602, text="互刷第二条消息内容")

    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg1, "https://t.me/testgroup/601"
    ) == (True, True)
    # Reverse direction (Bob -> Alice) is also blocked by symmetric pair cooldown
    assert await quote_mod._maybe_reward_quote_coins(
        bob, alice, msg2, "https://t.me/testgroup/602"
    ) == (False, False)
    assert quote_env.await_count == 2


async def test_quoter_and_author_cooldowns_apply_independently(
    quote_env, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_quote_pair_cooldown", 0)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    carol = _make_db_user(3003)
    dave = _make_db_user(4004)

    # First quote: Alice quotes Bob -> both rewarded and placed on cooldown
    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, _make_quote_message(701, text="第一条正常的语录"), "https://t.me/g/701"
    ) == (True, True)
    # Alice quotes Carol right away -> Alice on quoter cooldown, Carol rewarded
    assert await quote_mod._maybe_reward_quote_coins(
        alice, carol, _make_quote_message(702, text="第二条正常的语录"), "https://t.me/g/702"
    ) == (False, True)
    # Dave quotes Bob right away -> Dave rewarded, Bob on author cooldown
    assert await quote_mod._maybe_reward_quote_coins(
        dave, bob, _make_quote_message(703, text="第三条正常的语录"), "https://t.me/g/703"
    ) == (True, False)


async def test_daily_cap_limits_rewarded_quotes(quote_env, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "coin_quote_user_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_author_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_pair_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_daily_limit", 2)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)

    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, _make_quote_message(801, text="每日上限第一条语录"), "https://t.me/g/801"
    ) == (True, True)
    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, _make_quote_message(802, text="每日上限第二条语录"), "https://t.me/g/802"
    ) == (True, True)
    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, _make_quote_message(803, text="每日上限第三条语录"), "https://t.me/g/803"
    ) == (False, False)
    assert quote_env.await_count == 4


async def test_make_quote_still_generates_quote_for_short_text(
    quote_env, monkeypatch
) -> None:
    alice = SimpleNamespace(id=1001, is_bot=False, first_name="Alice")
    bob = SimpleNamespace(id=2002, is_bot=False, first_name="Bob")
    quoted = _make_quote_message(901, text="1")
    cmd_msg = SimpleNamespace(
        sender_chat=None,
        from_user=alice,
        chat=SimpleNamespace(id=-100999, type="supergroup"),
        command=["q"],
        reply_to_message=quoted,
        reply_text=AsyncMock(),
    )

    monkeypatch.setattr(
        quote_mod.database,
        "upsert_user",
        AsyncMock(side_effect=lambda u: _make_db_user(u.id)),
    )
    monkeypatch.setattr(
        quote_mod.database,
        "upsert_chat",
        AsyncMock(return_value=SimpleNamespace(id=-100999)),
    )
    monkeypatch.setattr(
        quote_mod.database,
        "get_chat_config",
        AsyncMock(return_value=SimpleNamespace(lang="zh-CN", quote_pin_message=False)),
    )
    monkeypatch.setattr(quote_mod, "is_explicit_reply", lambda _m: True)
    monkeypatch.setattr(quote_mod.common, "get_message_origin", lambda _m: bob)
    monkeypatch.setattr(
        quote_mod.common, "get_msg_link", lambda m: f"https://t.me/g/{m.id}"
    )
    monkeypatch.setattr(
        quote_mod.database, "get_quote_by_link", AsyncMock(return_value=None)
    )
    send_quote_mock = AsyncMock(return_value="file_id_123")
    monkeypatch.setattr(quote_mod.utils, "send_quote", send_quote_mock)
    add_quote_mock = AsyncMock()
    monkeypatch.setattr(quote_mod.database, "add_quote", add_quote_mock)

    await quote_mod.make_quote(SimpleNamespace(), cmd_msg)  # type: ignore[arg-type]

    # Quote sticker generation and DB save still succeed normally...
    send_quote_mock.assert_awaited_once()
    add_quote_mock.assert_awaited_once()
    # ...while coin rewards are skipped for single-digit garbage text.
    quote_env.assert_not_awaited()

def _make_quote_record(user, link: str, *, text: str | None = "一条正常的随机语录"):
    return SimpleNamespace(
        user=user,
        user_id=user.id,
        link=link,
        text=text,
    )


async def test_zero_thresholds_disable_guards(quote_env, monkeypatch) -> None:
    for field in (
        "coin_quote_min_text_length",
        "coin_quote_msg_cooldown",
        "coin_quote_user_cooldown",
        "coin_quote_author_cooldown",
        "coin_quote_pair_cooldown",
        "coin_quote_daily_limit",
    ):
        monkeypatch.setattr(app_config, field, 0)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(1001, text="1")
    link = "https://t.me/testgroup/1001"

    assert await quote_mod._maybe_reward_quote_coins(alice, bob, msg, link) == (
        True,
        True,
    )
    assert await quote_mod._maybe_reward_quote_coins(alice, bob, msg, link) == (
        True,
        True,
    )
    assert quote_env.await_count == 4


async def test_random_quote_reward_respects_author_guards(quote_env) -> None:
    bob = _make_db_user(2002)
    quote = _make_quote_record(bob, "https://t.me/testgroup/1101")

    assert await quote_mod._maybe_reward_random_quote_coins(quote) is True
    assert quote_env.await_count == 1
    # Same author/message is blocked by the shared message + author cooldowns.
    assert await quote_mod._maybe_reward_random_quote_coins(quote) is False
    assert quote_env.await_count == 1


async def test_random_quote_shares_author_daily_limit_with_q(
    quote_env, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_quote_daily_limit", 1)
    monkeypatch.setattr(app_config, "coin_quote_user_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_author_cooldown", 0)
    monkeypatch.setattr(app_config, "coin_quote_pair_cooldown", 0)

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(1201, text="先被正常引用一次")
    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg, "https://t.me/testgroup/1201"
    ) == (True, True)
    assert quote_env.await_count == 2

    quote = _make_quote_record(bob, "https://t.me/testgroup/1202")
    assert await quote_mod._maybe_reward_random_quote_coins(quote) is False
    assert quote_env.await_count == 2


async def test_random_quote_skips_short_text(quote_env) -> None:
    bob = _make_db_user(2002)
    quote = _make_quote_record(bob, "https://t.me/testgroup/1301", text="1")
    assert await quote_mod._maybe_reward_random_quote_coins(quote) is False
    quote_env.assert_not_awaited()


async def test_concurrent_quote_coin_rolls_only_reward_once(quote_env) -> None:
    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(1401, text="并发引用只应奖励一次")
    link = "https://t.me/testgroup/1401"

    async def roll():
        return await quote_mod._maybe_reward_quote_coins(alice, bob, msg, link)

    results = await asyncio.gather(roll(), roll(), roll())
    assert results.count((True, True)) == 1
    assert quote_env.await_count == 2


async def test_forwarded_quote_skips_coins(quote_env) -> None:
    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(1501, text="这是一条被转发进私群的他人语录")
    msg.forward_origin = SimpleNamespace(type="user", sender_user=bob)

    result = await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg, "https://t.me/privategroup/1501"
    )
    assert result == (False, False)
    quote_env.assert_not_awaited()


async def test_small_private_group_skips_quote_and_random_quote_coins(
    quote_env, monkeypatch
) -> None:
    from kmua.common import coin_guard

    coin_guard.clear_group_member_cache()
    monkeypatch.setattr(app_config, "coin_group_min_members", 5)
    monkeypatch.setattr(
        coin_guard.database, "count_chat_human_members", AsyncMock(return_value=2)
    )

    alice = _make_db_user(1001)
    bob = _make_db_user(2002)
    msg = _make_quote_message(1601, text="二人私群里的正常长度语录")
    assert await quote_mod._maybe_reward_quote_coins(
        alice, bob, msg, "https://t.me/smallgrp/1601", chat_id=-100777
    ) == (False, False)

    quote = _make_quote_record(bob, "https://t.me/smallgrp/1602")
    assert (
        await quote_mod._maybe_reward_random_quote_coins(quote, chat_id=-100777)
        is False
    )
    quote_env.assert_not_awaited()
    coin_guard.clear_group_member_cache()
