from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pyrogram
import pytest
import sqlalchemy as sa
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import common, database, gift
from kmua.common import coin_guard
from kmua.config import app_config
from kmua.database.models import Base, Bottle, ChatData, UserChatAssociation, UserData
from kmua.gift import service as gift_service
from kmua.plugins import bottle as bottle_plugin
from kmua.plugins import slash as slash_plugin
from kmua.plugins.middlewares import before as before_mod
from kmua.plugins.waifu import waifu as waifu_plugin


@pytest.fixture
async def economy_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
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
    before_mod._daily_coins_l1.clear()
    coin_guard.clear_group_member_cache()

    async with factory() as session:
        async with session.begin():
            session.add_all(
                [
                    UserData(
                        id=1001,
                        username="alice",
                        full_name="Alice",
                        is_bot=False,
                        is_real_user=True,
                        config={"coins": 19_900, "affection": 0},
                    ),
                    UserData(
                        id=2002,
                        username="bob",
                        full_name="Bob",
                        is_bot=False,
                        is_real_user=True,
                        config={"coins": 0, "affection": 0},
                    ),
                    UserData(
                        id=3003,
                        username="whale",
                        full_name="Whale",
                        is_bot=False,
                        is_real_user=True,
                        config={"coins": 300_000, "affection": 0},
                    ),
                    UserData(
                        id=4004,
                        username="helper_bot",
                        full_name="Helper Bot",
                        is_bot=True,
                        is_real_user=False,
                        config={"coins": 2304, "affection": 0},
                    ),
                    UserData(
                        id=-1001234567,
                        username="chan",
                        full_name="Channel",
                        is_bot=False,
                        is_real_user=False,
                        config={"coins": 2304, "affection": 0},
                    ),
                    ChatData(
                        id=-100999,
                        title="Test Group",
                        config={},
                    ),
                ]
            )
        async with session.begin():
            session.add_all(
                [
                    UserChatAssociation(user_id=1001, chat_id=-100999, waifu_id=2002),
                    UserChatAssociation(user_id=2002, chat_id=-100999, waifu_id=1001),
                    UserChatAssociation(user_id=3003, chat_id=-100999, waifu_id=None),
                ]
            )

    try:
        yield factory
    finally:
        await common.memttlcache.cache.clear()
        before_mod._daily_coins_l1.clear()
        coin_guard.clear_group_member_cache()
        await engine.dispose()


async def test_add_user_coins_soft_cap_and_non_human_filtering(economy_db) -> None:
    # Passive grant clamps at soft_cap (19_900 + 384 -> 20_000)
    cfg = await database.add_user_coins(1001, 384, soft_cap=20_000)
    assert cfg.coins == 20_000

    # Existing whale above soft_cap is preserved untouched by passive grant
    whale_cfg = await database.add_user_coins(3003, 384, soft_cap=20_000)
    assert whale_cfg.coins == 300_000

    # Active grant (soft_cap=None) still works above soft_cap
    whale_after = await database.add_user_coins(3003, 48)
    assert whale_after.coins == 300_048

    # Bots and channels never receive coins
    bot_cfg = await database.add_user_coins(4004, 500)
    assert bot_cfg.coins == 2304
    chan_cfg = await database.add_user_coins(-1001234567, 500)
    assert chan_cfg.coins == 2304


async def test_spend_bottle_and_waifu_enforce_exact_cost_without_debt(economy_db) -> None:
    # Casual free throw (cost=0) works even with 0 coins
    await database.add_bottle(
        sender_id=2002, text="free bottle", file_id=None, media_type=None, cost=0
    )
    assert (await database.get_user_config(2002)).coins == 0

    # Rapid paid throw requires coins >= cost (no negative debt)
    with pytest.raises(ValueError, match="Not enough coins"):
        await database.add_bottle(
            sender_id=2002, text="paid bottle", file_id=None, media_type=None, cost=9
        )
    assert (await database.get_user_config(2002)).coins == 0

    # Paid waifu change rejects when coins < cost
    chat = await database.get_chat_by_id(-100999)
    assert chat is not None
    with pytest.raises(ValueError, match="Not enough coins"):
        await database.change_user_waifu_in_chat(2002, chat, cost=16)

    # Give Bob 20 coins: enough for cost=16, not enough for cost=50
    await database.add_user_coins(2002, 20)
    with pytest.raises(ValueError, match="Not enough coins"):
        await database.change_user_waifu_in_chat(2002, chat, cost=50)
    assert (await database.get_user_config(2002)).coins == 20

    # Successful change deducts exact cost
    new_waifu = await database.change_user_waifu_in_chat(2002, chat, cost=16)
    assert new_waifu is not None
    assert (await database.get_user_config(2002)).coins == 4


async def test_before_middleware_grants_daily_in_dm_and_blocks_bots_channels(
    economy_db, monkeypatch
) -> None:
    monkeypatch.setattr(
        before_mod.database,
        "ensure_user_synced",
        AsyncMock(side_effect=lambda u: (u.id, False)),
    )
    monkeypatch.setattr(
        before_mod.database,
        "ensure_chat_synced",
        AsyncMock(return_value=SimpleNamespace(ai_reply=False)),
    )
    monkeypatch.setattr(
        before_mod.database,
        "ensure_association_in_chat",
        AsyncMock(),
    )

    # Private chat real user gets daily allowance once
    dm_user = pyrogram.types.User(id=2002, is_bot=False, first_name="Bob")
    dm_msg = SimpleNamespace(
        sender_chat=None,
        from_user=dm_user,
        chat=SimpleNamespace(id=2002, type=ChatType.PRIVATE),
        text="hello",
        caption=None,
        stop_propagation=lambda: None,
    )
    await before_mod.on_m(None, dm_msg)  # type: ignore[arg-type]
    assert (await database.get_user_config(2002)).coins == app_config.coin_daily_add_count

    # Second DM message within interval does not grant again
    await before_mod.on_m(None, dm_msg)  # type: ignore[arg-type]
    assert (await database.get_user_config(2002)).coins == app_config.coin_daily_add_count

    # Bot in supergroup gets nothing
    bot_user = pyrogram.types.User(id=4004, is_bot=True, first_name="Helper")
    bot_msg = SimpleNamespace(
        sender_chat=None,
        from_user=bot_user,
        chat=SimpleNamespace(id=-100999, type=ChatType.SUPERGROUP),
        text="beep",
        caption=None,
        stop_propagation=lambda: None,
    )
    await before_mod.on_m(None, bot_msg)  # type: ignore[arg-type]
    assert (await database.get_user_config(4004)).coins == 2304

    # Channel sender_chat in supergroup gets nothing
    chan_chat = pyrogram.types.Chat(id=-1001234567, type=ChatType.CHANNEL, title="Chan")
    chan_msg = SimpleNamespace(
        sender_chat=chan_chat,
        from_user=None,
        chat=SimpleNamespace(id=-100999, type=ChatType.SUPERGROUP),
        text="broadcast",
        caption=None,
        stop_propagation=lambda: None,
    )
    await before_mod.on_m(None, chan_msg)  # type: ignore[arg-type]
    assert (await database.get_user_config(-1001234567)).coins == 2304


async def test_pick_bottle_free_first_pick_and_rate_limit_on_burst(
    economy_db, monkeypatch
) -> None:
    # Seed a bottle in DB
    await database.add_bottle(
        sender_id=1001, text="bottle in sea", file_id=None, media_type=None, cost=0
    )

    monkeypatch.setattr(
        bottle_plugin.database,
        "get_chat_config",
        AsyncMock(return_value=SimpleNamespace(lang="zh-CN", pick_bottle_enabled=True)),
    )

    def _make_pick_msg(user_id: int):
        return SimpleNamespace(
            chat=SimpleNamespace(id=-100999, type=ChatType.SUPERGROUP),
            from_user=SimpleNamespace(id=user_id, is_bot=False),
            sender_chat=None,
            reply_text=AsyncMock(
                return_value=SimpleNamespace(id=777, chat=SimpleNamespace(id=-100999))
            ),
        )

    client = SimpleNamespace(me=SimpleNamespace(username="kmua_bot"))

    # Bob has 0 coins: first pick in 60s has cost=0 -> succeeds!
    msg1 = _make_pick_msg(2002)
    await bottle_plugin.pick_bottle(client, msg1)  # type: ignore[arg-type]
    msg1.reply_text.assert_awaited()
    first_reply_text = msg1.reply_text.await_args_list[0].args[0]
    assert "bottle in sea" in first_reply_text

    # Second immediate pick has cost=3, Bob has 0 coins -> blocked with gentle hint!
    msg2 = _make_pick_msg(2002)
    await bottle_plugin.pick_bottle(client, msg2)  # type: ignore[arg-type]
    msg2.reply_text.assert_awaited_once()
    blocked_text = msg2.reply_text.await_args.args[0]
    assert "3 币" in blocked_text and "/gift" in blocked_text

    # Give Bob a Lucky Clover charge -> rapid burst pick succeeds even at 0 coins!
    clover = await database.add_gift_to_user(2002, gift.GiftID.LUCKY_CLOVER, rarity=1)
    await gift_service.send_gift_to_bot(2002, clover.id)
    msg3 = _make_pick_msg(2002)
    await bottle_plugin.pick_bottle(client, msg3)  # type: ignore[arg-type]
    assert "bottle in sea" in msg3.reply_text.await_args_list[0].args[0]
    assert (await database.get_user_config(2002)).coins == 0


async def test_bottle_reply_awards_coins_with_daily_cap_and_per_bottle_dedup(
    economy_db, monkeypatch
) -> None:
    for idx in range(3):
        await database.add_bottle(
            sender_id=1001,
            text=f"hello from alice #{idx}",
            file_id=None,
            media_type=None,
            cost=0,
        )
    async with economy_db() as s:
        bottles = list(
            (await s.execute(sa.select(Bottle).order_by(Bottle.id.asc())))
            .scalars()
            .all()
        )
    assert len(bottles) == 3

    monkeypatch.setattr(app_config, "coin_add_on_bottle_reply", 32)
    monkeypatch.setattr(app_config, "coin_bottle_reply_daily_limit", 2)
    monkeypatch.setattr(app_config, "coin_bottle_reply_min_text_length", 4)

    client = SimpleNamespace(
        me=SimpleNamespace(id=9999, username="kmua_test_bot"),
        send_message=AsyncMock(),
    )

    async def _send_reply(bottle_obj, msg_id: int, text: str) -> None:
        await common.memttlcache.set(
            f"{bottle_plugin._BOTTLE_MSG_PREFIX}-100999:{msg_id}",
            {
                "bottle_id": bottle_obj.id,
                "text": bottle_obj.text,
                "file_id": None,
                "media_type": None,
                "user_id": 2002,
                "is_owner": False,
                "lang": "zh-CN",
            },
            ttl=60,
        )
        await common.memttlcache.set(
            f"{bottle_plugin._REPLY_INTENT_PREFIX}2002",
            {"bottle_id": bottle_obj.id, "is_anonymous": True},
            ttl=60,
        )
        await common.memttlcache.delete(f"{bottle_plugin._REPLY_COOLDOWN_PREFIX}2002")

        reply_to = SimpleNamespace(
            id=msg_id,
            chat=SimpleNamespace(id=-100999),
            edit_text=AsyncMock(),
            edit_media=AsyncMock(),
        )
        msg = SimpleNamespace(
            from_user=SimpleNamespace(id=2002, first_name="Bob"),
            reply_to_message=reply_to,
            text=text,
            caption=None,
            photo=None,
            video=None,
            audio=None,
            document=None,
            animation=None,
            reply_text=AsyncMock(),
        )
        await bottle_plugin.handle_bottle_reply_message(client, msg)  # type: ignore[arg-type]

    # 1. Short garbage reply ("1") sends reply but awards 0 coins.
    await _send_reply(bottles[0], 500, "1")
    assert (await database.get_user_config(2002)).coins == 0

    # 2. First valid reply to bottle #0 awards 32 coins; second reply to SAME bottle #0 awards 0.
    await _send_reply(bottles[0], 501, "nice bottle reply zero")
    await _send_reply(bottles[0], 502, "repeat reply same bottle")
    assert (await database.get_user_config(2002)).coins == 32

    # 3. Valid reply to bottle #1 awards 32 (total 64 = daily cap 2); bottle #2 awards 0.
    await _send_reply(bottles[1], 503, "nice bottle reply one")
    await _send_reply(bottles[2], 504, "nice bottle reply two")
    assert (await database.get_user_config(2002)).coins == 64


async def test_daily_coins_concurrent_burst_only_grants_once(economy_db) -> None:
    await asyncio.gather(*[before_mod._maybe_grant_daily_coins(2002) for _ in range(10)])
    assert (await database.get_user_config(2002)).coins == app_config.coin_daily_add_count


async def test_group_min_members_and_message_slash_anti_farming(
    economy_db, monkeypatch
) -> None:
    # -100999 currently has only 3 real human members (1001, 2002, 3003) < default 5.
    monkeypatch.setattr(app_config, "coin_group_min_members", 5)
    monkeypatch.setattr(app_config, "coin_add_chance_on_message", 1.0)
    monkeypatch.setattr(app_config, "coin_add_chance_on_slash", 1.0)
    monkeypatch.setattr(app_config, "coin_add_chance_on_be_slash", 1.0)
    monkeypatch.setattr(app_config, "coin_message_min_text_length", 4)
    monkeypatch.setattr(app_config, "coin_message_cooldown", 60)
    monkeypatch.setattr(app_config, "coin_message_daily_limit", 2)

    assert await coin_guard.is_group_eligible_for_coins(-100999) is False

    bob = pyrogram.types.User(id=2002, is_bot=False, first_name="Bob")
    alice = pyrogram.types.User(id=1001, is_bot=False, first_name="Alice")

    # Small private group (<5 humans) blocks both message drops and /slash drops.
    msg_normal = SimpleNamespace(
        outgoing=False, service=False, automatic_forward=False, forward_origin=None
    )
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, msg_normal, -100999, text="这是一句正常聊天", is_command=False  # type: ignore[arg-type]
        )
        is False
    )
    assert await slash_plugin._maybe_reward_slash_coins(bob, alice, -100999) == (
        False,
        False,
    )

    # Add 2 more real humans -> group now has 5 humans and becomes eligible.
    async with economy_db() as s:
        async with s.begin():
            s.add_all(
                [
                    UserData(id=5005, username="u5", full_name="U5", is_bot=False, is_real_user=True, config={"coins": 0, "affection": 0}),
                    UserData(id=6006, username="u6", full_name="U6", is_bot=False, is_real_user=True, config={"coins": 0, "affection": 0}),
                ]
            )
            s.add_all(
                [
                    UserChatAssociation(user_id=5005, chat_id=-100999, waifu_id=None),
                    UserChatAssociation(user_id=6006, chat_id=-100999, waifu_id=None),
                ]
            )
    coin_guard.clear_group_member_cache(-100999)
    assert await coin_guard.is_group_eligible_for_coins(-100999) is True

    # Commands, short garbage, and forwarded messages never drop message coins.
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, msg_normal, -100999, text="/status", is_command=True  # type: ignore[arg-type]
        )
        is False
    )
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, msg_normal, -100999, text="12345", is_command=False  # type: ignore[arg-type]
        )
        is False
    )
    fwd_msg = SimpleNamespace(
        outgoing=False, service=False, automatic_forward=False, forward_origin=object()
    )
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, fwd_msg, -100999, text="转发别人的长消息", is_command=False  # type: ignore[arg-type]
        )
        is False
    )

    # First eligible message rewards; immediate burst is blocked by 60s cooldown.
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, msg_normal, -100999, text="这是一句正常聊天", is_command=False  # type: ignore[arg-type]
        )
        is True
    )
    assert (
        await before_mod._maybe_reward_message_coins(
            2002, msg_normal, -100999, text="紧接着发的第二句", is_command=False  # type: ignore[arg-type]
        )
        is False
    )

    # Solo /slash or self-reply /slash never mints coins.
    assert await slash_plugin._maybe_reward_slash_coins(bob, None, -100999) == (
        False,
        False,
    )
    assert await slash_plugin._maybe_reward_slash_coins(bob, bob, -100999) == (
        False,
        False,
    )

    # Valid /slash replying to another real user rewards once, then pair cooldown blocks mutual farming.
    r1 = await slash_plugin._maybe_reward_slash_coins(bob, alice, -100999)
    assert r1 == (True, True)
    r2 = await slash_plugin._maybe_reward_slash_coins(alice, bob, -100999)
    assert r2 == (False, False)


async def test_global_activity_daily_cap_clamps_total_minting(
    economy_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_activity_daily_cap", 100)
    g1 = await coin_guard.grant_activity_coins(2002, 60)
    g2 = await coin_guard.grant_activity_coins(2002, 60)
    g3 = await coin_guard.grant_activity_coins(2002, 60)
    assert (g1, g2, g3) == (60, 40, 0)
    assert (await database.get_user_config(2002)).coins == 100


async def test_daily_waifu_coin_bonus_works_and_is_concurrency_safe(
    economy_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "coin_add_on_daily_waifu", 48)
    monkeypatch.setattr(
        waifu_plugin.database,
        "get_chat_config",
        AsyncMock(return_value=SimpleNamespace(lang="zh-CN", waifu_enabled=True)),
    )
    bob_db = await database.get_user_by_id(2002)
    alice_db = await database.get_user_by_id(1001)
    assert bob_db is not None and alice_db is not None
    monkeypatch.setattr(
        waifu_plugin.utils,
        "get_waifu_for_user",
        AsyncMock(return_value=(alice_db, False)),
    )
    monkeypatch.setattr(
        waifu_plugin.database, "set_user_waifu_in_chat", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        waifu_plugin.utils, "waifu_text", AsyncMock(return_value="waifu text")
    )
    monkeypatch.setattr(waifu_plugin.utils, "waifu_markup", lambda *a, **kw: None)
    monkeypatch.setattr(
        waifu_plugin.common.ChatAvatar,
        "get_big_photo",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        waifu_plugin.common.ChatAvatar,
        "save_if_not_exists",
        AsyncMock(),
    )
    monkeypatch.setattr(
        gift_service, "maybe_grant_activity_gift", AsyncMock(return_value=None)
    )

    monkeypatch.setattr(
        waifu_plugin.database,
        "upsert_user",
        AsyncMock(return_value=bob_db),
    )
    monkeypatch.setattr(
        waifu_plugin.database,
        "upsert_chat",
        AsyncMock(
            side_effect=lambda c: SimpleNamespace(id=c.id, title=c.title)
        ),
    )

    def _waifu_msg(chat_id: int):
        return SimpleNamespace(
            sender_chat=None,
            from_user=pyrogram.types.User(id=2002, is_bot=False, first_name="Bob"),
            chat=SimpleNamespace(id=chat_id, title=f"Group {chat_id}", username=None),
            reply_chat_action=AsyncMock(),
            reply_text=AsyncMock(),
            reply=AsyncMock(),
        )

    # Run concurrently in two chats -> Bob gets 48 coins exactly once (fixing dead isinstance bug + race).
    await asyncio.gather(
        waifu_plugin.today_waifu(None, _waifu_msg(-100999)),  # type: ignore[arg-type]
        waifu_plugin.today_waifu(None, _waifu_msg(-100888)),  # type: ignore[arg-type]
    )
    assert (await database.get_user_config(2002)).coins == 48


async def test_gift_transfer_daily_and_bonus_caps(economy_db, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "gift_transfer_daily_limit", 2)
    monkeypatch.setattr(app_config, "gift_transfer_bonus_daily_limit", 1)

    g1 = await database.add_gift_to_user(1001, gift.GiftID.MIRROR_BUTTERFLY, rarity=2)
    g2 = await database.add_gift_to_user(1001, gift.GiftID.MIRROR_BUTTERFLY, rarity=2)
    g3 = await database.add_gift_to_user(1001, gift.GiftID.FIREFLY_WIND_CHIME, rarity=1)

    # 1st Mirror Butterfly pays bonus (300 each).
    r1 = await gift_service.transfer_gift(1001, 2002, g1.id)
    assert r1.bonus_coins_each == 300

    # 2nd Mirror Butterfly still transfers, but bonus is capped at 0 (bonus limit = 1/day).
    r2 = await gift_service.transfer_gift(1001, 2002, g2.id)
    assert r2.bonus_coins_each == 0

    # 3rd transfer on same UTC day is rejected by daily transfer limit (2/day).
    with pytest.raises(ValueError, match="Daily gift transfer limit reached"):
        await gift_service.transfer_gift(1001, 2002, g3.id)
