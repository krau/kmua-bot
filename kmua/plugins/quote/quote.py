import asyncio
import html
import math
import random
import re
import weakref
from datetime import UTC, datetime

import pyrogram
from pyrogram.client import Client as PyrogramClient

from kmua import common, database, i18n
from kmua.common import coin_guard
from kmua.common.utils import is_explicit_reply
from kmua.config import app_config

from . import utils

_QUOTE_COIN_MSG_PREFIX = "quote_coin:msg:"
_QUOTE_COIN_QUOTER_CD_PREFIX = "quote_coin:quoter:"
_QUOTE_COIN_AUTHOR_CD_PREFIX = "quote_coin:author:"
_QUOTE_COIN_PAIR_CD_PREFIX = "quote_coin:pair:"
_QUOTE_COIN_DAILY_MAKE_FMT = "user:{user_id}:quote_make_coins:{day}"
_QUOTE_COIN_DAILY_BE_FMT = "user:{user_id}:quote_be_coins:{day}"
_QUOTE_MEDIA_ATTRS = (
    "photo",
    "sticker",
    "animation",
    "video",
    "voice",
    "audio",
    "video_note",
    "document",
    "poll",
)

# The reward guards do a read-then-write against memttlcache. Serialize that
# critical section per event loop so concurrent /q (or random quote) updates
# cannot both pass the same cooldown/daily cap before either writes.
_QUOTE_COIN_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _quote_coin_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _QUOTE_COIN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _QUOTE_COIN_LOCKS[loop] = lock
    return lock


def _is_eligible_quote_coin_user(db_user) -> bool:
    return bool(
        db_user
        and db_user.is_real_user
        and not db_user.is_bot
        and db_user.id > 0
    )


def _is_quote_text_eligible_for_coins(text: str) -> bool:
    min_len = app_config.coin_quote_min_text_length
    if min_len <= 0:
        return True
    cleaned = "".join(ch for ch in text if not utils._is_invisible_char(ch))
    if len(cleaned) < min_len:
        return False
    return any(ch.isalpha() for ch in cleaned)


def _is_quote_content_eligible_for_coins(
    quote_message: pyrogram.types.Message,
) -> bool:
    text = getattr(quote_message, "text", None)
    if text:
        return _is_quote_text_eligible_for_coins(text)
    return any(
        getattr(quote_message, attr, None) is not None for attr in _QUOTE_MEDIA_ATTRS
    )


async def _reserve_quote_coin_roll(
    db_user,
    db_quote_user,
    quote_msg_link: str,
) -> tuple[bool, bool]:
    """Atomically check and reserve cooldowns/daily counters for a /q reward roll.

    Returns ``(quoter_eligible, author_eligible)`` after marking the guards for
    every eligible side, even if the subsequent RNG roll misses.
    """
    msg_cd = app_config.coin_quote_msg_cooldown
    msg_key = f"{_QUOTE_COIN_MSG_PREFIX}{quote_msg_link}"
    pair_cd = app_config.coin_quote_pair_cooldown
    pair_low, pair_high = sorted((db_user.id, db_quote_user.id))
    pair_key = f"{_QUOTE_COIN_PAIR_CD_PREFIX}{pair_low}:{pair_high}"
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    daily_limit = app_config.coin_quote_daily_limit
    quoter_cd = app_config.coin_quote_user_cooldown
    author_cd = app_config.coin_quote_author_cooldown
    quoter_cd_key = f"{_QUOTE_COIN_QUOTER_CD_PREFIX}{db_user.id}"
    author_cd_key = f"{_QUOTE_COIN_AUTHOR_CD_PREFIX}{db_quote_user.id}"
    quoter_daily_key = _QUOTE_COIN_DAILY_MAKE_FMT.format(user_id=db_user.id, day=day)
    author_daily_key = _QUOTE_COIN_DAILY_BE_FMT.format(user_id=db_quote_user.id, day=day)

    async with _quote_coin_lock():
        if msg_cd > 0 and await common.memttlcache.get(msg_key):
            return False, False
        if pair_cd > 0 and await common.memttlcache.get(pair_key):
            return False, False

        quoter_eligible = _is_eligible_quote_coin_user(db_user)
        quoter_daily_count = 0
        if quoter_eligible:
            if quoter_cd > 0 and await common.memttlcache.get(quoter_cd_key):
                quoter_eligible = False
            elif daily_limit > 0:
                quoter_daily_count = int(
                    await common.memttlcache.get(quoter_daily_key) or 0
                )
                if quoter_daily_count >= daily_limit:
                    quoter_eligible = False

        author_eligible = _is_eligible_quote_coin_user(db_quote_user)
        author_daily_count = 0
        if author_eligible:
            if author_cd > 0 and await common.memttlcache.get(author_cd_key):
                author_eligible = False
            elif daily_limit > 0:
                author_daily_count = int(
                    await common.memttlcache.get(author_daily_key) or 0
                )
                if author_daily_count >= daily_limit:
                    author_eligible = False

        if not quoter_eligible and not author_eligible:
            return False, False

        # Mark message/pair/user cooldowns and daily counters once an eligible
        # quote enters the reward roll so missed RNG rolls cannot be bypassed.
        if msg_cd > 0:
            await common.memttlcache.set(msg_key, True, ttl=msg_cd)
        if pair_cd > 0:
            await common.memttlcache.set(pair_key, True, ttl=pair_cd)
        if quoter_eligible:
            if quoter_cd > 0:
                await common.memttlcache.set(quoter_cd_key, True, ttl=quoter_cd)
            if daily_limit > 0:
                await common.memttlcache.set(
                    quoter_daily_key, quoter_daily_count + 1, ttl=86400
                )
        if author_eligible:
            if author_cd > 0:
                await common.memttlcache.set(author_cd_key, True, ttl=author_cd)
            if daily_limit > 0:
                await common.memttlcache.set(
                    author_daily_key, author_daily_count + 1, ttl=86400
                )
        return quoter_eligible, author_eligible


async def _maybe_reward_quote_coins(
    db_user,
    db_quote_user,
    quote_message: pyrogram.types.Message,
    quote_msg_link: str,
    *,
    chat_id: int | None = None,
) -> tuple[bool, bool]:
    """Grant /q coin rewards subject to anti-farming guards.

    Returns ``(rewarded_quoter, rewarded_author)``.
    """
    if not db_user or not db_quote_user:
        return False, False
    if db_user.id == db_quote_user.id:
        return False, False
    # Forwarded messages carry the original sender as quote_user while creating
    # a brand-new message_id/link, which would let a solo user bypass both the
    # self-quote ban and message-link deduplication.
    if getattr(quote_message, "forward_origin", None) is not None:
        return False, False
    if not _is_quote_content_eligible_for_coins(quote_message):
        return False, False
    if not await coin_guard.is_group_eligible_for_coins(chat_id):
        return False, False

    quoter_eligible, author_eligible = await _reserve_quote_coin_roll(
        db_user, db_quote_user, quote_msg_link
    )
    if not quoter_eligible and not author_eligible:
        return False, False

    rewarded_quoter = False
    if quoter_eligible and common.random_chance(
        app_config.coin_add_chance_for_user_make_quote
    ):
        granted = await coin_guard.grant_activity_coins(
            db_user.id, 16 * random.randint(1, 9)
        )
        rewarded_quoter = granted > 0

    rewarded_author = False
    if author_eligible and common.random_chance(
        app_config.coin_add_chance_for_quote_user
    ):
        granted = await coin_guard.grant_activity_coins(
            db_quote_user.id, 16 * random.randint(1, 9)
        )
        rewarded_author = granted > 0

    return rewarded_quoter, rewarded_author


async def _reserve_random_quote_coin_roll(
    db_quote_user,
    quote_msg_link: str,
) -> bool:
    """Atomically reserve the shared author/message guards for random-quote rewards."""
    msg_cd = app_config.coin_quote_msg_cooldown
    msg_key = f"{_QUOTE_COIN_MSG_PREFIX}{quote_msg_link}"
    author_cd = app_config.coin_quote_author_cooldown
    author_cd_key = f"{_QUOTE_COIN_AUTHOR_CD_PREFIX}{db_quote_user.id}"
    daily_limit = app_config.coin_quote_daily_limit
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    author_daily_key = _QUOTE_COIN_DAILY_BE_FMT.format(user_id=db_quote_user.id, day=day)

    async with _quote_coin_lock():
        if msg_cd > 0 and await common.memttlcache.get(msg_key):
            return False
        if not _is_eligible_quote_coin_user(db_quote_user):
            return False
        author_daily_count = 0
        if author_cd > 0 and await common.memttlcache.get(author_cd_key):
            return False
        if daily_limit > 0:
            author_daily_count = int(
                await common.memttlcache.get(author_daily_key) or 0
            )
            if author_daily_count >= daily_limit:
                return False

        if msg_cd > 0:
            await common.memttlcache.set(msg_key, True, ttl=msg_cd)
        if author_cd > 0:
            await common.memttlcache.set(author_cd_key, True, ttl=author_cd)
        if daily_limit > 0:
            await common.memttlcache.set(
                author_daily_key, author_daily_count + 1, ttl=86400
            )
        return True


async def _maybe_reward_random_quote_coins(
    quote, *, chat_id: int | None = None
) -> bool:
    """Grant a random-quote coin reward under the same author guards as /q."""
    db_quote_user = getattr(quote, "user", None)
    if not _is_eligible_quote_coin_user(db_quote_user):
        return False
    text = getattr(quote, "text", None)
    if text is not None and not _is_quote_text_eligible_for_coins(text):
        return False
    if not await coin_guard.is_group_eligible_for_coins(chat_id):
        return False
    quote_msg_link = getattr(quote, "link", "") or ""
    if not await _reserve_random_quote_coin_roll(db_quote_user, quote_msg_link):
        return False
    if common.random_chance(app_config.coin_add_chance_on_randquote):
        granted = await coin_guard.grant_activity_coins(
            db_quote_user.id, 16 * random.randint(1, 9)
        )
        return granted > 0
    return False


@PyrogramClient.on_message(
    pyrogram.filters.command("q") & pyrogram.filters.group, group=0
)
async def make_quote(client: PyrogramClient, message: pyrogram.types.Message):
    user = message.sender_chat or message.from_user
    chat = message.chat
    if not chat or not chat.id or not user:
        return
    db_user = await database.upsert_user(user)
    db_chat = await database.upsert_chat(chat)
    if not db_user or not db_chat:
        return
    chat_config = await database.get_chat_config(chat)
    lang = chat_config.lang
    cmd = message.command
    if not cmd:
        return
    if len(cmd) > 1 and cmd[1] != "nopin":
        return
    if not is_explicit_reply(message):
        await message.reply_text(i18n.t("bot.msg.quote.reply_to_required", locale=lang))
        return
    quote_message = message.reply_to_message
    if not quote_message:
        return
    quote_user = common.get_message_origin(quote_message)
    if not quote_user:
        await message.reply_text(i18n.t("bot.msg.quote.origin_not_found", locale=lang))
        return
    db_quote_user = await database.upsert_user(quote_user)
    quote_msg_link = common.get_msg_link(quote_message)
    if not quote_msg_link:
        await message.reply_text(i18n.t("bot.msg.quote.get_link_failed", locale=lang))
        return
    if (await database.get_quote_by_link(quote_msg_link)) is not None:
        await message.reply_text(i18n.t("bot.msg.quote.already_exists", locale=lang))
        return
    text = i18n.trl("bot.msg.quote.created", locale=lang)
    if not quote_message.text or len(quote_message.text) > 200:
        text += f"\n {i18n.t('bot.msg.quote.text_not_available', locale=lang)}"
    await quote_message.reply_text(text, parse_mode=pyrogram.enums.ParseMode.HTML)
    quote_img = await utils.send_quote(client, chat.id, quote_message, quote_user)
    if not (len(cmd) > 1 and cmd[1] == "nopin") and chat_config.quote_pin_message:
        try:
            await quote_message.pin(disable_notification=True)
        except:
            pass
    await database.add_quote(
        chat=db_chat,
        user=db_quote_user,
        qer=db_user,
        link=quote_msg_link,
        message_id=quote_message.id,
        text=quote_message.text,
        img=quote_img,
    )
    await _maybe_reward_quote_coins(
        db_user=db_user,
        db_quote_user=db_quote_user,
        quote_message=quote_message,
        quote_msg_link=quote_msg_link,
        chat_id=chat.id,
    )


@PyrogramClient.on_message(
    pyrogram.filters.command("qrand") & pyrogram.filters.group, group=0
)
async def random_quote_cmd(client: PyrogramClient, message: pyrogram.types.Message):
    chat = message.chat
    if not chat or not chat.id:
        return
    chat_config = await database.get_chat_config(chat.id)
    if chat_config.quote_probability <= 0:
        return
    quote = await database.get_chat_random_quote(chat.id)
    if not quote:
        await message.reply_text(
            i18n.t("bot.msg.quote.chat_no_quote", locale=chat_config.lang)
        )
        return
    await client.copy_message(
        chat_id=chat.id,
        from_chat_id=quote.chat_id,
        message_id=quote.message_id,
        message_thread_id=message.message_thread_id,
        reply_markup=utils.build_quote_reply_markup(quote),
    )


@PyrogramClient.on_message(
    pyrogram.filters.command("qp") & pyrogram.filters.group, group=0
)
async def set_quote_probability(
    client: PyrogramClient, message: pyrogram.types.Message
):
    chat = message.chat
    user = message.sender_chat or message.from_user
    if not user or not chat or not chat.id:
        return
    chat_config = await database.get_chat_config(chat.id)
    if not chat_config:
        return
    if not await common.can_user_manage_bot_in_chat(user, chat):
        await message.reply_text(
            i18n.t("bot.msg.no_permission_group", locale=chat_config.lang)
        )
        return
    if not message.command or len(message.command) < 2:
        await message.reply_text(
            i18n.t("bot.msg.quote.probability_usage", locale=chat_config.lang)
        )
        return
    if not re.compile(
        r"""
^
[+-]?                # optional sign
(                    # group:
  \d+(\.\d*)?        # e.g., 123 or 123. or 123.45
  |\.\d+             # or .456
)
([eE][+-]?\d+)?      # optional exponent
$
""",
        re.VERBOSE,
    ).match(message.command[1]):
        await message.reply_text(
            i18n.t("bot.msg.quote.probability_invalid", locale=chat_config.lang)
        )
        return
    try:
        qp = float(message.command[1])
        if math.isnan(qp) or math.isinf(qp):
            raise ValueError("Invalid probability value")
    except ValueError:
        await message.reply_text(
            i18n.t("bot.msg.quote.probability_invalid", locale=chat_config.lang)
        )
        return
    if qp > 1:
        qp = 1.0
    elif qp < 0:
        qp = -1.0
    chat_config.quote_probability = qp
    await database.update_chat_config(chat=chat, config=chat_config)
    await message.reply_text(
        i18n.t(
            "bot.msg.group_config_saved",
            locale=chat_config.lang,
        )
    )


@PyrogramClient.on_message(
    pyrogram.filters.command("d") & pyrogram.filters.group, group=0
)
async def delete_quote_in_chat(client: PyrogramClient, message: pyrogram.types.Message):
    chat = message.chat
    user = message.sender_chat or message.from_user
    if not chat or not chat.id or not user:
        return
    chat_config = await database.get_chat_config(chat.id)
    is_admin = await common.can_user_manage_bot_in_chat(user, chat)

    quote_link = None
    reply_target = None

    if is_explicit_reply(message) and message.reply_to_message:
        quote_message = message.reply_to_message
        quote_link = common.get_msg_link(quote_message)
        reply_target = quote_message
    elif message.command and len(message.command) > 1:
        quote_link = message.command[1]
        reply_target = message
        if not re.match(r"^https?://t.me/.+/\d+$", quote_link, re.IGNORECASE):
            await message.reply_text(
                i18n.t("bot.msg.quote.invalid_link", locale=chat_config.lang)
            )
            return
    else:
        await message.reply_text(
            i18n.t("bot.msg.quote.reply_to_required", locale=chat_config.lang)
        )
        return

    if not quote_link:
        await message.reply_text(
            i18n.t("bot.msg.quote.get_link_failed", locale=chat_config.lang)
        )
        return

    quote = await database.get_quote_by_link(quote_link)
    if not quote:
        await message.reply_text(
            i18n.t("bot.msg.quote.not_found", locale=chat_config.lang)
        )
        return
    if user.id not in (quote.user_id, quote.qer_id):
        if not is_admin:
            await message.reply_text(
                i18n.t("bot.msg.quote.only_delete_self", locale=chat_config.lang)
            )
            return
        result = common.parse_msg_link(quote.link)
        if not result:
            await message.reply_text(
                i18n.t("bot.msg.quote.invalid_link", locale=chat_config.lang)
            )
            return
        quote_chat_id, _ = result
        if quote_chat_id != chat.id:
            await message.reply_text(
                i18n.t("bot.msg.quote.only_delete_or_group", locale=chat_config.lang)
            )
            return

    await database.delete_quote(quote.link)
    await reply_target.reply_text(
        i18n.t("bot.msg.quote.deleted", locale=chat_config.lang)
    )


@PyrogramClient.on_message(
    pyrogram.filters.command("d") & pyrogram.filters.private, group=0
)
async def delete_quote_in_private(
    client: PyrogramClient, message: pyrogram.types.Message
):
    user = message.from_user
    if not user:
        return
    user_config = await database.get_user_config(user.id)
    if not message.command or len(message.command) < 2:
        await message.reply_text(
            i18n.t("bot.msg.quote.invalid_link", locale=user_config.lang)
        )
        return
    quote_link = message.command[1]
    if not re.match(r"^https?://t.me/.+/\d+$", quote_link, re.IGNORECASE):
        await message.reply_text(
            i18n.t("bot.msg.quote.invalid_link", locale=user_config.lang)
        )
        return
    quote = await database.get_quote_by_link(quote_link)
    if not quote:
        await message.reply_text(
            i18n.t("bot.msg.quote.not_found", locale=user_config.lang)
        )
        return
    result = common.parse_msg_link(quote.link)
    if not result:
        await message.reply_text(
            i18n.t("bot.msg.quote.invalid_link", locale=user_config.lang)
        )
        return
    quote_chat_id, _ = result
    if user.id not in (quote.user_id, quote.qer_id) and not (
        await common.can_user_manage_bot_in_chat(user, quote_chat_id)
    ):
        await message.reply_text(
            i18n.t(
                "bot.msg.quote.only_delete_self_or_admin_in_group",
                locale=user_config.lang,
            )
        )
        return
    await database.delete_quote(quote.link)
    await message.reply_text(i18n.t("bot.msg.quote.deleted", locale=user_config.lang))


@PyrogramClient.on_message(
    ~pyrogram.filters.command("") & pyrogram.filters.group, group=1
)
async def random_quote(client: PyrogramClient, message: pyrogram.types.Message):
    """尝试主动发送引用消息"""
    chat = message.chat
    if not chat or not chat.id:
        return
    chat_config = await database.get_chat_config(chat.id)
    pb = chat_config.quote_probability
    if pb <= 0:
        return
    if not common.random_chance(pb):
        return
    quote = await database.get_chat_random_quote(chat.id)
    if not quote:
        return
    await client.copy_message(
        chat_id=chat.id,
        from_chat_id=quote.chat_id,
        message_id=quote.message_id,
        message_thread_id=message.message_thread_id,
        reply_markup=utils.build_quote_reply_markup(quote),
    )
    if quote.user_id > 0 and pb <= app_config.coin_add_on_randquote_max_pb:
        await _maybe_reward_random_quote_coins(quote, chat_id=chat.id)


@PyrogramClient.on_callback_query(pyrogram.filters.regex(r"^user_quote_manage"))
async def user_quote_manage(
    client: PyrogramClient, query: pyrogram.types.CallbackQuery
):
    user = query.from_user
    data = str(query.data)
    user_config = await database.get_user_config(user)
    lang = user_config.lang
    page = int(data.split(" ")[-1]) if len(data.split(" ")) > 1 else 1
    page_size = 5
    count = await database.get_user_quote_count(user.id)
    max_page = math.ceil(count / page_size)
    if count == 0:
        text = (
            i18n.t("bot.msg.quote.user_all_deleted", locale=lang)
            if "delete_user_quote" in data
            else i18n.t("bot.msg.quote.user_no_quote", locale=lang)
        )
        await query.edit_message_text(
            text,
            reply_markup=pyrogram.types.InlineKeyboardMarkup(
                [
                    [
                        pyrogram.types.InlineKeyboardButton(
                            i18n.t("bot.button.back", locale=lang),
                            callback_data="back_home",
                        )
                    ]
                ]
            ),
        )
        return
    if page > max_page or page < 1:
        await query.answer(
            i18n.t("bot.msg.quote.page_invalid", locale=lang),
            show_alert=True,
        )
        return
    text = (
        i18n.t("bot.msg.quote.user_quote_list_head", locale=lang).format(
            count=count,
            page=page,
            max_page=max_page,
        )
        + "\n"
    )
    quotes = await database.get_user_quotes_page(user.id, page, page_size)
    keyboard, line = [], []
    for index, quote in enumerate(quotes):
        quote_content = (
            html.escape(quote.text[:100])
            if quote.text
            else i18n.t("bot.msg.quote.no_text", locale=lang)
        )
        text += f"{index + 1}. <a href={quote.link}>{quote_content}</a>\n\n"

        line.append(
            pyrogram.types.InlineKeyboardButton(
                text=f"{index + 1}",
                callback_data=f"delete_user_quote {quote.link} {str(page)}",
            )
        )
    keyboard.append(line)
    # keyboard.append(qer_quote_manage_button) TODO
    keyboard.append(
        [
            pyrogram.types.InlineKeyboardButton(
                i18n.t("bot.button.page_prev", locale=lang),
                callback_data=f"user_quote_manage {page - 1}",
            ),
            pyrogram.types.InlineKeyboardButton(
                i18n.t("bot.button.back", locale=lang),
                callback_data="back_home",
            ),
            pyrogram.types.InlineKeyboardButton(
                i18n.t("bot.button.page_next", locale=lang),
                callback_data=f"user_quote_manage {page + 1}",
            ),
        ]
    )
    await query.edit_message_text(
        text,
        parse_mode=pyrogram.enums.ParseMode.HTML,
        reply_markup=pyrogram.types.InlineKeyboardMarkup(keyboard),
    )


@PyrogramClient.on_callback_query(pyrogram.filters.regex(r"^delete_user_quote"))
async def delete_user_quote(
    client: PyrogramClient, query: pyrogram.types.CallbackQuery
):
    user = query.from_user
    data = str(query.data)
    user_config = await database.get_user_config(user)
    lang = user_config.lang
    parts = data.split(" ")
    quote_link = parts[1]
    await database.delete_quote(quote_link)
    await query.answer(
        i18n.t("bot.msg.quote.deleted", locale=lang),
    )
    await user_quote_manage(
        client,
        query,
    )
