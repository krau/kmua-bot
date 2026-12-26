import random
import time
from collections import OrderedDict

import pyrogram
from pyrogram.client import Client
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery, InlineQuery, Message

from kmua import common, database, enums
from kmua.common import coin_guard
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger

_MSG_COIN_CD_PREFIX = "msg_coin:cd:"
_MSG_COIN_DAILY_FMT = "user:{user_id}:msg_coins:{day}"

# Local L1 cache for daily coin reset markers so ordinary group messages do
# not perform a Redis roundtrip on every message.
_DAILY_COINS_L1_MAX = 20_000
_daily_coins_l1: OrderedDict[int, float] = OrderedDict()


def _daily_coins_l1_active(user_id: int, now: float) -> bool:
    expires_at = _daily_coins_l1.get(user_id)
    if expires_at is None:
        return False
    if now >= expires_at:
        _daily_coins_l1.pop(user_id, None)
        return False
    _daily_coins_l1.move_to_end(user_id)
    return True


def _daily_coins_l1_mark(user_id: int, now: float, ttl: int) -> None:
    if user_id in _daily_coins_l1:
        _daily_coins_l1.move_to_end(user_id)
    elif len(_daily_coins_l1) >= _DAILY_COINS_L1_MAX:
        _daily_coins_l1.popitem(last=False)
    _daily_coins_l1[user_id] = now + ttl


def _is_eligible_coin_user(
    user: pyrogram.types.User | pyrogram.types.Chat,
) -> bool:
    if not isinstance(user, pyrogram.types.User):
        return False
    if user.is_bot or user.id is None or user.id <= 0:
        return False
    return user.id not in (
        enums.ChatID.ANONYMOUS_ADMIN,
        enums.ChatID.SERVICE_CHAT,
        enums.ChatID.FAKE_CHANNEL,
    )


async def _maybe_grant_daily_coins(user_id: int) -> None:
    now = time.monotonic()
    if _daily_coins_l1_active(user_id, now):
        return
    # Atomically claim the daily reset slot BEFORE awaiting DB so burst messages
    # arriving simultaneously after TTL expiry cannot double-grant daily coins.
    claimed = await coin_guard.reserve_once_key(
        f"user:{user_id}:daily_coins_reset",
        app_config.coin_daily_add_interval,
    )
    _daily_coins_l1_mark(user_id, now, app_config.coin_daily_add_interval)
    if claimed:
        await database.add_user_coins(
            user_id,
            app_config.coin_daily_add_count,
            soft_cap=app_config.coin_passive_soft_cap,
        )


async def _maybe_reward_message_coins(
    user_id: int,
    message: Message,
    chat_id: int | None,
    *,
    text: str,
    is_command: bool,
) -> bool:
    """Grant random group chat message coins subject to anti-farming guards."""
    if (
        is_command
        or getattr(message, "outgoing", False)
        or getattr(message, "service", False)
        or getattr(message, "automatic_forward", False)
        or getattr(message, "forward_origin", None) is not None
    ):
        return False
    if not coin_guard.has_eligible_coin_text(
        text, app_config.coin_message_min_text_length
    ):
        return False
    if not await coin_guard.is_group_eligible_for_coins(chat_id):
        return False

    from kmua.economy import service as economy_service

    await economy_service.record_quest_progress(
        user_id, "chat_msg", min_interval_seconds=30
    )

    cd = app_config.coin_message_cooldown
    cd_key = f"{_MSG_COIN_CD_PREFIX}{user_id}"
    daily_limit = app_config.coin_message_daily_limit
    daily_key = _MSG_COIN_DAILY_FMT.format(
        user_id=user_id, day=coin_guard.utc_day_str()
    )

    # Gate roll rate by cooldown before RNG so spamming messages cannot force drops.
    async with coin_guard._guard_lock():
        if cd > 0 and await common.memttlcache.get(cd_key):
            return False
        if daily_limit > 0:
            if int(await common.memttlcache.get(daily_key) or 0) >= daily_limit:
                return False
        if cd > 0:
            await common.memttlcache.set(cd_key, True, ttl=cd)

    if random.uniform(0, 1) >= app_config.coin_add_chance_on_message:
        return False
    if not await coin_guard.reserve_daily_quota(
        daily_key=daily_key, daily_limit=daily_limit
    ):
        return False
    coins = 16 * random.randint(1, 5)
    granted = await coin_guard.grant_activity_coins(
        user_id, coins, soft_cap=app_config.coin_passive_soft_cap
    )
    return granted > 0


@Client.on_message(group=-100)
async def on_m(client: Client, message: Message):
    if app_config.debug:
        logger.debug(message)
    user = message.sender_chat or message.from_user
    chat = message.chat
    if user is None or chat is None:
        return
    text = message.text or message.caption or ""
    is_command = text.startswith(("/", "\\"))
    if is_command:
        logger.trace(
            f"[Command][{chat.id}]({user.id}): {message.text or message.caption}"
        )
    if chat.type == ChatType.CHANNEL:
        message.stop_propagation()
    user_id, is_blocked = await database.ensure_user_synced(user)
    if is_blocked:
        logger.debug(f"Dropping update from blocked user {user.id}")
        message.stop_propagation()
        return
    if chat.type == ChatType.GROUP:
        message.stop_propagation()
    if chat.type == ChatType.PRIVATE:
        # Non-conversation utility commands (e.g. /gift, /status) should not
        # kill an armed proactive idle timer; conversation commands (/chat,
        # /forget, /clear_sessions) cancel it in their own handlers.
        if app_config.agent and chat.id is not None and not is_command:
            from kmua.plugins.agent import proactive

            proactive.cancel_proactive(chat.id, user_id, reset_count=True)
        if _is_eligible_coin_user(user):
            await _maybe_grant_daily_coins(user_id)
        return
    if chat.type in (ChatType.SUPERGROUP, ChatType.FORUM):
        chat_config = await database.ensure_chat_synced(chat)
        if chat.id is not None:
            await database.ensure_association_in_chat(chat.id, user_id)
            if (
                app_config.agent
                and app_config.agent_proactive_allow_groups
                and not is_command
            ):
                from kmua.plugins.agent import proactive

                proactive.cancel_proactive(chat.id, user_id, reset_count=True)
            msg_id = getattr(message, "id", None)
            if not getattr(message, "empty", False) and isinstance(msg_id, int) and msg_id > 0:
                await common.tgmethod.record_chat_latest_message_id(chat.id, msg_id)
        if _is_eligible_coin_user(user):
            await _maybe_reward_message_coins(
                user_id,
                message,
                chat.id,
                text=text,
                is_command=is_command,
            )
            await _maybe_grant_daily_coins(user_id)
        if app_config.agent and chat_config.ai_reply:
            if (
                message.outgoing
                or message.service
                or message.automatic_forward
                or message.sticker
                or message.game
                or (
                    user.id
                    in (
                        enums.ChatID.ANONYMOUS_ADMIN,
                        enums.ChatID.SERVICE_CHAT,
                        enums.ChatID.FAKE_CHANNEL,
                    )
                )
            ):
                return
            await common.tgmethod.cache_message_object(message)


@Client.on_deleted_messages(group=-100)
async def on_deleted_messages(client: Client, messages: list[Message]):
    """Drop cached history objects as soon as Telegram reports deletion."""
    await common.invalidate_cached_message_objects(messages)


@Client.on_chat_member_updated()
async def on_chat_member(client: Client, update: pyrogram.types.ChatMemberUpdated):
    """Leave a blocked chat whenever the bot is added to it again.

    Covers invites, join links and any other way of being added: the chat's
    is_blocked flag is checked and the bot leaves right away.
    """
    member = update.new_chat_member
    if member is None or not member.user or not member.user.is_self:
        return
    if member.status not in (
        pyrogram.enums.ChatMemberStatus.MEMBER,
        pyrogram.enums.ChatMemberStatus.ADMINISTRATOR,
    ):
        return
    chat_id = update.chat.id
    if chat_id is None:
        return
    chat_db = await database.get_chat_by_id(chat_id)
    if chat_db is None or not chat_db.is_blocked:
        return
    logger.info(f"Leaving blocked chat {chat_id} after being re-added")
    try:
        await client.leave_chat(chat_id)
    except Exception as e:
        logger.warning(
            f"Failed to leave blocked chat {update.chat.id}: "
            f"{e.__class__.__name__}: {e}"
        )


@Client.on_callback_query(group=-100)
async def on_cb(client: Client, callback_query: CallbackQuery):
    if app_config.debug:
        logger.debug(callback_query)
    user = callback_query.from_user
    if not callback_query.message:
        return
    chat = callback_query.message.chat
    if user is None or chat is None:
        return
    logger.trace(f"[CallBackButton][{chat.id}]({user.id}): {callback_query.data}")
    if chat.type in (ChatType.CHANNEL, ChatType.GROUP):
        callback_query.stop_propagation()
    user_id, is_blocked = await database.ensure_user_synced(user)
    if is_blocked:
        logger.debug(f"Dropping callback from blocked user {user.id}")
        callback_query.stop_propagation()
        return
    if chat.type == ChatType.GROUP:
        callback_query.stop_propagation()
    if chat.type in GROUP_CHAT_TYPES:
        await database.ensure_chat_synced(chat)
        if chat.id is not None:
            await database.ensure_association_in_chat(chat.id, user_id)


@Client.on_inline_query(group=-1)
async def on_iq(client: Client, inline_query: InlineQuery):
    if app_config.debug:
        logger.debug(inline_query)
    user = inline_query.from_user
    if user is None:
        return
    logger.trace(f"[InlineQuery]({user.id}): {inline_query.query}")
    _, is_blocked = await database.ensure_user_synced(user)
    if is_blocked:
        logger.debug(f"Dropping inline query from blocked user {user.id}")
        inline_query.stop_propagation()
