from typing import Any

from pyrogram import enums, errors, filters, types
from pyrogram.client import Client

from kmua import common, database, i18n
from kmua.common import coin_guard
from kmua.common.memory_store import memttlcache
from kmua.common.utils import is_explicit_reply
from kmua.config import app_config
from kmua.logger import logger

_BOTTLE_MSG_PREFIX = "bottle_msg:"
_REPLY_INTENT_PREFIX = "bottle_reply_intent:"
_REPLY_COOLDOWN_PREFIX = "bottle_reply_cooldown:"
_BOTTLE_BAN_PREFIX = "bottle_ban:"
_UNREACHABLE_SENDER_PREFIX = "bottle_sender_unreachable:"
_REACHABLE_SENDER_PREFIX = "bottle_sender_reachable:"

_UNREACHABLE_TTL_BY_REASON = {
    "deactivated": 30 * 86400,
    "unreachable": 7 * 86400,
    "blocked": 3 * 86400,
}
_REACHABLE_CACHE_TTL = 3600
_PICK_ALIVE_MAX_ATTEMPTS = 3

_UNREACHABLE_RECIPIENT_ERRORS = (
    errors.InputUserDeactivated,
    errors.UserDeactivated,
    errors.UserIsBlocked,
    errors.PeerIdInvalid,
    errors.UserIdInvalid,
    errors.ChatWriteForbidden,
)


def _classify_unreachable_error(exc: Exception) -> str:
    if isinstance(exc, (errors.InputUserDeactivated, errors.UserDeactivated)):
        return "deactivated"
    if isinstance(exc, (errors.UserIsBlocked, errors.ChatWriteForbidden)):
        return "blocked"
    return "unreachable"


async def mark_sender_unreachable(sender_id: int, reason: str) -> None:
    ttl = _UNREACHABLE_TTL_BY_REASON.get(reason, 7 * 86400)
    await memttlcache.delete(f"{_REACHABLE_SENDER_PREFIX}{sender_id}")
    await memttlcache.set(f"{_UNREACHABLE_SENDER_PREFIX}{sender_id}", reason, ttl=ttl)


async def clear_sender_unreachable(sender_id: int) -> None:
    await memttlcache.delete(f"{_UNREACHABLE_SENDER_PREFIX}{sender_id}")


async def _check_sender_reachable(
    client: Client, sender_id: int
) -> tuple[bool, str | None]:
    """Best-effort pre-check before showing or starting a bottle reply.

    Detects cached failures, deleted accounts (`is_deleted`), and unresolvable
    peers (`PeerIdInvalid`/`UserIdInvalid`) before the replier types a message.
    """
    cached_reason = await memttlcache.get(f"{_UNREACHABLE_SENDER_PREFIX}{sender_id}")
    if isinstance(cached_reason, str) and cached_reason:
        return False, cached_reason
    if await memttlcache.get(f"{_REACHABLE_SENDER_PREFIX}{sender_id}"):
        return True, None
    try:
        fetched = await client.get_users(sender_id)
    except (errors.InputUserDeactivated, errors.UserDeactivated):
        await mark_sender_unreachable(sender_id, "deactivated")
        return False, "deactivated"
    except (errors.PeerIdInvalid, errors.UserIdInvalid):
        await mark_sender_unreachable(sender_id, "unreachable")
        return False, "unreachable"
    except Exception:
        # Fail-open on transient network/RPC errors.
        return True, None
    target = fetched[0] if isinstance(fetched, list) and fetched else fetched
    if getattr(target, "is_deleted", False):
        await mark_sender_unreachable(sender_id, "deactivated")
        return False, "deactivated"
    await memttlcache.set(
        f"{_REACHABLE_SENDER_PREFIX}{sender_id}", True, ttl=_REACHABLE_CACHE_TTL
    )
    return True, None


def _build_bottle_buttons(
    *,
    bottle_id: int,
    user_id: int,
    is_owner: bool,
    can_reply: bool,
    lang: str,
    bot_username: str | None,
) -> list[list[types.InlineKeyboardButton]]:
    row1 = [
        types.InlineKeyboardButton(
            i18n.t("bot.button.bottle.throw_back", locale=lang),
            callback_data=f"throw_back {user_id}",
        ),
    ]
    if is_owner:
        row1.append(
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.destroy", locale=lang),
                callback_data=f"destroy_bottle {bottle_id} {user_id}",
            )
        )
    elif can_reply:
        row1.append(
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.reply", locale=lang),
                callback_data=f"reply_bottle_menu {bottle_id} {user_id}",
            )
        )
    row2 = [
        types.InlineKeyboardButton(
            i18n.t("bot.button.bottle.report", locale=lang),
            callback_data=f"report_bottle {bottle_id}",
        ),
        types.InlineKeyboardButton(
            i18n.t("bot.button.bottle.seek", locale=lang),
            url=f"https://t.me/{bot_username}?start=seek_bottle_{bottle_id}",
        )
        if bot_username
        else types.InlineKeyboardButton(
            i18n.t("bot.button.bottle.seek", locale=lang),
            callback_data="seek_bottle_disabled",
        ),
    ]
    return [row1, row2]


async def _bottle_reply_filter(_, client: Client, message: types.Message) -> bool:
    if not message.from_user or not message.from_user.id:
        return False
    if not is_explicit_reply(message):
        return False
    reply_to = message.reply_to_message
    if not reply_to or not reply_to.from_user:
        return False
    if client.me is None or reply_to.from_user.id != client.me.id:
        return False
    if not reply_to.chat:
        return False
    bottle_data = await memttlcache.get(
        f"{_BOTTLE_MSG_PREFIX}{reply_to.chat.id}:{reply_to.id}"
    )
    if not bottle_data:
        return False
    user_id = message.from_user.id
    intent_data = await memttlcache.get(f"{_REPLY_INTENT_PREFIX}{user_id}")
    if not intent_data:
        return False
    if intent_data.get("bottle_id") != bottle_data.get("bottle_id"):
        return False
    return True


bottle_reply_filter = filters.create(_bottle_reply_filter)


@Client.on_message(filters.command(["bottle", "throwbottle"]), group=0)
async def throw_bottle(client: Client, message: types.Message):
    # 在命令后直接跟文本内容作为瓶中信
    # 或者用命令回复一条消息, 将该消息内容作为瓶中信
    if message.chat is None:
        return
    if message.chat.id is None:
        return
    lang = "zh-CN"
    chat_type = message.chat.type
    if chat_type == enums.ChatType.PRIVATE:
        if message.from_user is None:
            return
        config = await database.get_user_config(message.from_user.id)
        lang = config.lang
    else:
        config = await database.get_chat_config(message.chat.id)
        lang = config.lang

    reply_target = common.get_reply_target(message)
    bottle_message = reply_target or message
    sender = message.sender_chat or message.from_user
    if not sender or not sender.id:
        return
    if await memttlcache.get(f"{_BOTTLE_BAN_PREFIX}{sender.id}"):
        return
    file_id = None
    media_type = None
    if bottle_message.media:
        match bottle_message.media:
            case enums.MessageMediaType.PHOTO:
                file_id = bottle_message.photo.file_id if bottle_message.photo else None
                media_type = enums.MessageMediaType.PHOTO.name
            case enums.MessageMediaType.VIDEO:
                file_id = bottle_message.video.file_id if bottle_message.video else None
                media_type = enums.MessageMediaType.VIDEO.name
            case enums.MessageMediaType.AUDIO:
                file_id = bottle_message.audio.file_id if bottle_message.audio else None
                media_type = enums.MessageMediaType.AUDIO.name
            case enums.MessageMediaType.DOCUMENT:
                file_id = (
                    bottle_message.document.file_id if bottle_message.document else None
                )
                media_type = enums.MessageMediaType.DOCUMENT.name
            case enums.MessageMediaType.ANIMATION:
                file_id = (
                    bottle_message.animation.file_id
                    if bottle_message.animation
                    else None
                )
                media_type = enums.MessageMediaType.ANIMATION.name
            case _:
                await message.reply_text(
                    i18n.t("bot.msg.bottle.unsupported_media_throw", locale=lang)
                )
                return
    # 异或非
    if (file_id is None) != (media_type is None):
        file_id = None
        media_type = None
    text = None
    if bottle_message.command:
        if len(bottle_message.command) > 1:
            text = " ".join(bottle_message.command[1:])
        else:
            text = ""
    elif bottle_message.caption or bottle_message.text:
        text = bottle_message.caption or bottle_message.text
    if not text and not file_id:
        await message.reply_text(i18n.t("bot.msg.bottle.no_content", locale=lang))
        return
    if text is not None and len(text) >= 4096:
        await message.reply_text(i18n.t("bot.msg.bottle.text_too_long", locale=lang))
        return
    db_user = await database.get_user_by_id(sender.id)
    if db_user is None:
        return
    count: int = 0
    clover_remaining: int | None = None
    try:
        from kmua.gift import effects as gift_effects

        count = (
            await common.memttlcache.get(f"user:{sender.id}:throw_bottle_count") or 0
        )
        cost = app_config.cost_throw_bottle_base * (
            count**app_config.cost_throw_bottle_pow
        )
        use_clover = cost > 0 and await gift_effects.has_lucky_clover_charge(sender.id)
        effective_cost = 0 if use_clover else cost
        coins = db_user.user_config.coins
        if effective_cost > 0 and coins < effective_cost:
            base_msg = i18n.t("bot.msg.bottle.not_enough_coins", locale=lang)
            hint = i18n.t("bot.msg.bottle.coin_rate_limit_hint", locale=lang).format(
                cost=effective_cost, coins=coins
            )
            await message.reply_text(f"{base_msg}\n{hint}")
            return
        await database.add_bottle(
            sender_id=sender.id,
            text=text,
            file_id=file_id,
            media_type=media_type,
            cost=effective_cost,
        )
        if use_clover:
            clover_remaining = await gift_effects.consume_lucky_clover_charge(sender.id)
    except Exception as e:
        await message.reply_text(i18n.t("bot.msg.bottle.throw_failed", locale=lang))
        logger.exception(f"Failed to add bottle: {e}")
        return
    if chat_type == enums.ChatType.PRIVATE:
        await clear_sender_unreachable(sender.id)
    reply_text = i18n.t("bot.msg.bottle.throw_success", locale=lang)
    if clover_remaining is not None:
        reply_text += f"\n🍀 幸运草生效：本次免硬币（剩余 {clover_remaining} 次）"
    if chat_type != enums.ChatType.PRIVATE:
        prior_unreachable = await memttlcache.get(
            f"{_UNREACHABLE_SENDER_PREFIX}{sender.id}"
        )
        bot_username = client.me.username if client.me else None
        if prior_unreachable in ("unreachable", "blocked") and bot_username:
            reply_text += "\n" + i18n.t(
                "bot.msg.bottle.throw_dm_hint", locale=lang
            ).format(bot_username=bot_username)
    await message.reply_text(reply_text)
    await common.memttlcache.set(
        f"user:{sender.id}:throw_bottle_count", count + 1, ttl=600
    )


@Client.on_message(filters.command("pickbottle"), group=0)
async def pick_bottle(client: Client, message: types.Message):
    if message.chat is None:
        return
    if message.chat.id is None:
        return
    lang = "zh-CN"
    chat_type = message.chat.type
    if chat_type == enums.ChatType.PRIVATE:
        if message.from_user is None:
            return
        config = await database.get_user_config(message.from_user.id)
        lang = config.lang
    else:
        config = await database.get_chat_config(message.chat.id)
        lang = config.lang
        if not config.pick_bottle_enabled:
            await message.reply_text(
                i18n.t("bot.msg.bottle.pick_disabled_in_chat", locale=lang)
            )
            return

    user = message.sender_chat or message.from_user
    if not user or not user.id:
        return
    if await memttlcache.get(f"{_BOTTLE_BAN_PREFIX}{user.id}"):
        await message.reply_text(i18n.t("bot.msg.bottle.banned", locale=lang))
        return
    bot_username = client.me.username if client.me else None
    if bot_username is None:
        return
    db_user = await database.get_user_by_id(user.id)
    if db_user is None:
        return
    clover_remaining: int | None = None
    try:
        from kmua.gift import effects as gift_effects

        count = await common.memttlcache.get(f"user:{user.id}:pick_bottle_count") or 0
        cost = app_config.cost_pick_bottle_base * (
            count**app_config.cost_pick_bottle_pow
        )
        if cost > 0:
            has_clover = await gift_effects.has_lucky_clover_charge(user.id)
            coins = db_user.user_config.coins
            if not has_clover and coins < cost:
                base_msg = i18n.t(
                    "bot.msg.bottle.not_enough_coins_to_pick", locale=lang
                )
                hint = i18n.t(
                    "bot.msg.bottle.coin_rate_limit_hint", locale=lang
                ).format(cost=cost, coins=coins)
                await message.reply_text(f"{base_msg}\n{hint}")
                return
        bottle = None
        sender_reachable = True
        for _ in range(_PICK_ALIVE_MAX_ATTEMPTS):
            candidate = await database.pick_random_bottle()
            if candidate is None:
                break
            bottle = candidate
            if db_user.id == candidate.sender_id or candidate.sender_id is None:
                sender_reachable = True
                break
            reachable, reason = await _check_sender_reachable(
                client, candidate.sender_id
            )
            sender_reachable = reachable
            if reason != "deactivated":
                break
        if bottle is None:
            await message.reply_text(i18n.t("bot.msg.bottle.no_bottles", locale=lang))
            return
        if cost > 0:
            clover_remaining = await gift_effects.consume_lucky_clover_charge(user.id)
            if clover_remaining is None:
                try:
                    await database.spend_user_coins(user.id, cost)
                except ValueError:
                    base_msg = i18n.t(
                        "bot.msg.bottle.not_enough_coins_to_pick", locale=lang
                    )
                    hint = i18n.t(
                        "bot.msg.bottle.coin_rate_limit_hint", locale=lang
                    ).format(cost=cost, coins=db_user.user_config.coins)
                    await message.reply_text(f"{base_msg}\n{hint}")
                    return
        await common.memttlcache.set(
            f"user:{user.id}:pick_bottle_count", count + 1, ttl=60
        )
    except Exception as e:
        await message.reply_text(i18n.t("bot.msg.bottle.pick_failed", locale=lang))
        logger.exception(f"Failed to pick bottle: {e}")
        return

    can_reply = db_user.id != bottle.sender_id and sender_reachable
    buttons = _build_bottle_buttons(
        bottle_id=bottle.id,
        user_id=user.id,
        is_owner=db_user.id == bottle.sender_id,
        can_reply=can_reply,
        lang=lang,
        bot_username=bot_username,
    )
    reply_markup = types.InlineKeyboardMarkup(buttons)

    content_kwargs: dict[str, Any] = {}
    content_kwargs["has_spoiler"] = True
    if bottle.text:
        content_kwargs["caption"] = bottle.text
    if bottle.media_type and bottle.file_id:
        match bottle.media_type:
            case enums.MessageMediaType.PHOTO.name:
                bot_msg = await message.reply_photo(
                    bottle.file_id, reply_markup=reply_markup, **content_kwargs
                )
            case enums.MessageMediaType.VIDEO.name:
                bot_msg = await message.reply_video(
                    bottle.file_id, reply_markup=reply_markup, **content_kwargs
                )
            case enums.MessageMediaType.AUDIO.name:
                bot_msg = await message.reply_audio(
                    bottle.file_id, reply_markup=reply_markup, **content_kwargs
                )
            case enums.MessageMediaType.DOCUMENT.name:
                bot_msg = await message.reply_document(
                    bottle.file_id, reply_markup=reply_markup, **content_kwargs
                )
            case enums.MessageMediaType.ANIMATION.name:
                bot_msg = await message.reply_animation(
                    bottle.file_id, reply_markup=reply_markup, **content_kwargs
                )
            case _:
                bot_msg = None
                await message.reply_text(
                    i18n.t("bot.msg.bottle.unsupported_media", locale=lang)
                )
    elif bottle.text:
        bot_msg = await message.reply_text(
            bottle.text,
            reply_markup=reply_markup,
        )
    else:
        bot_msg = None

    if bot_msg and bot_msg.chat:
        original_data = {
            "bottle_id": bottle.id,
            "text": bottle.text,
            "file_id": bottle.file_id,
            "media_type": bottle.media_type,
            "user_id": user.id,
            "is_owner": db_user.id == bottle.sender_id,
            "lang": lang,
        }
        await memttlcache.set(
            f"{_BOTTLE_MSG_PREFIX}{bot_msg.chat.id}:{bot_msg.id}",
            original_data,
            ttl=86400,
        )

    # Opt-in easter egg: tiny chance (5%, max 1/day) to find a small gift alongside a bottle.
    try:
        from kmua.gift import service as gift_service

        dropped = await gift_service.maybe_grant_activity_gift(
            user.id, "bottle", chance=0.05
        )
        notices: list[str] = []
        if clover_remaining is not None:
            notices.append(f"🍀 幸运草生效：本次免硬币（剩余 {clover_remaining} 次）")
        if dropped is not None:
            label = gift_service.format_gift_label(dropped.gift_id, dropped.rarity)
            notices.append(f"🎁 捞瓶子时顺手捡到一件 {label}，已放入背包（私聊 /gift 查看）")
        if notices:
            await message.reply_text("\n".join(notices))
    except Exception as e:
        logger.debug(f"bottle gift hook skipped: {e}")


@Client.on_callback_query(filters.regex(r"^throw_back"), group=0)
async def handle_throw_back_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 2:
        return
    user_id = int(data[1])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    if callback_query.message is None:
        if callback_query.inline_message_id is not None:
            await callback_query.edit_message_text(
                i18n.t("bot.msg.bottle.throw_back_success", locale=lang)
            )
            return
        await callback_query.answer(
            i18n.t("bot.msg.bottle.throw_back_success", locale=lang)
        )
        return
    if callback_query.message.media:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.throw_back_success", locale=lang)
        )
        await callback_query.message.delete()
        return
    await callback_query.edit_message_text(
        i18n.t("bot.msg.bottle.throw_back_success", locale=lang)
    )


# 举报
@Client.on_callback_query(filters.regex(r"^report_bottle"), group=0)
async def handle_report_bottle_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 2:
        return
    bottle_id = int(data[1])
    try:
        await database.report_bottle(bottle_id)
    except Exception as e:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.report_failed", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        logger.exception(f"Failed to report bottle: {e}")
        return
    if callback_query.message is None:
        return
    await callback_query.answer(
        i18n.t("bot.msg.bottle.report_success", locale=lang), cache_time=3000
    )


# 销毁
@Client.on_callback_query(filters.regex(r"^destroy_bottle"), group=0)
async def handle_destroy_bottle_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 3:
        return
    bottle_id = int(data[1])
    user_id = int(data[2])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    try:
        await database.delete_bottle(bottle_id)
    except Exception as e:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.destroy_failed", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        logger.exception(f"Failed to delete bottle: {e}")
        return
    if callback_query.message is None:
        await callback_query.edit_message_text(
            i18n.t("bot.msg.bottle.destroy_success", locale=lang)
        )
        return
    await callback_query.answer(i18n.t("bot.msg.bottle.destroy_success", locale=lang))
    await callback_query.message.delete()


@Client.on_callback_query(filters.regex(r"^reply_bottle_menu"), group=0)
async def handle_reply_bottle_menu_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 3:
        return
    bottle_id = int(data[1])
    user_id = int(data[2])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    bottle = await database.get_bottle_by_id(bottle_id)
    if bottle is None:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.reply_bottle_not_found", locale=lang),
            show_alert=True,
        )
        return
    if bottle.sender_id == user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
        )
        return
    if bottle.sender_id is not None:
        reachable, reason = await _check_sender_reachable(client, bottle.sender_id)
        if not reachable:
            alert_key = (
                "bot.msg.bottle.reply_sender_deactivated"
                if reason == "deactivated"
                else "bot.msg.bottle.reply_sender_unreachable"
            )
            await callback_query.answer(
                i18n.t(alert_key, locale=lang),
                show_alert=True,
            )
            if callback_query.message:
                bot_username = client.me.username if client.me else None
                try:
                    await callback_query.message.edit_reply_markup(
                        types.InlineKeyboardMarkup(
                            _build_bottle_buttons(
                                bottle_id=bottle_id,
                                user_id=user_id,
                                is_owner=False,
                                can_reply=False,
                                lang=lang,
                                bot_username=bot_username,
                            )
                        )
                    )
                except Exception:
                    pass
            return
    buttons = [
        [
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.reply_anonymous", locale=lang),
                callback_data=f"reply_bottle_start {bottle_id} {user_id} 1",
            ),
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.reply_public", locale=lang),
                callback_data=f"reply_bottle_start {bottle_id} {user_id} 0",
            ),
        ],
    ]
    await callback_query.edit_message_text(
        i18n.t("bot.msg.bottle.reply_prompt", locale=lang),
        reply_markup=types.InlineKeyboardMarkup(buttons),
    )


@Client.on_callback_query(filters.regex(r"^reply_bottle_start"), group=0)
async def handle_reply_bottle_start_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 4:
        return
    bottle_id = int(data[1])
    user_id = int(data[2])
    is_anonymous = data[3] == "1"
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    cooldown_key = f"{_REPLY_COOLDOWN_PREFIX}{user_id}"
    if await memttlcache.get(cooldown_key):
        await callback_query.answer(
            i18n.t("bot.msg.bottle.reply_too_fast", locale=lang),
            show_alert=True,
        )
        return
    bottle = await database.get_bottle_by_id(bottle_id)
    if bottle is None:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.reply_bottle_not_found", locale=lang),
            show_alert=True,
        )
        return
    await memttlcache.set(
        f"{_REPLY_INTENT_PREFIX}{user_id}",
        {"bottle_id": bottle_id, "is_anonymous": is_anonymous},
        ttl=300,
    )
    cancel_button = [
        [
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.cancel_reply", locale=lang),
                callback_data=f"reply_bottle_cancel {user_id}",
            ),
        ]
    ]
    await callback_query.edit_message_text(
        i18n.t("bot.msg.bottle.reply_waiting", locale=lang),
        reply_markup=types.InlineKeyboardMarkup(cancel_button),
    )


@Client.on_callback_query(filters.regex(r"^reply_bottle_cancel"), group=0)
async def handle_reply_bottle_cancel_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 2:
        return
    user_id = int(data[1])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    await memttlcache.delete(f"{_REPLY_INTENT_PREFIX}{user_id}")
    if callback_query.message:
        await callback_query.edit_message_text(
            i18n.t("bot.msg.bottle.reply_cancelled", locale=lang)
        )
    else:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.reply_cancelled", locale=lang)
        )


@Client.on_message(bottle_reply_filter, group=0)
async def handle_bottle_reply_message(client: Client, message: types.Message):
    if not message.from_user or not message.from_user.id:
        return
    user_id = message.from_user.id
    reply_to = message.reply_to_message
    if not reply_to or not reply_to.chat:
        return
    bottle_data = await memttlcache.get(
        f"{_BOTTLE_MSG_PREFIX}{reply_to.chat.id}:{reply_to.id}"
    )
    intent_data = await memttlcache.get(f"{_REPLY_INTENT_PREFIX}{user_id}")

    await memttlcache.delete(f"{_REPLY_INTENT_PREFIX}{user_id}")
    is_anonymous = intent_data.get("is_anonymous", False)
    lang = (await database.get_user_config(user_id)).lang
    bottle_id = bottle_data.get("bottle_id")

    text = message.text or message.caption or ""
    file_id = None
    media_type = None
    if message.photo:
        file_id = message.photo.file_id
        media_type = enums.MessageMediaType.PHOTO.name
    elif message.video:
        file_id = message.video.file_id
        media_type = enums.MessageMediaType.VIDEO.name
    elif message.audio:
        file_id = message.audio.file_id
        media_type = enums.MessageMediaType.AUDIO.name
    elif message.document:
        file_id = message.document.file_id
        media_type = enums.MessageMediaType.DOCUMENT.name
    elif message.animation:
        file_id = message.animation.file_id
        media_type = enums.MessageMediaType.ANIMATION.name

    if not text.strip() and not file_id:
        await message.reply_text(i18n.t("bot.msg.bottle.no_reply_content", locale=lang))
        return
    if len(text) >= 4096:
        await message.reply_text(
            i18n.t("bot.msg.bottle.reply_text_too_long", locale=lang)
        )
        return
    bottle = await database.get_bottle_by_id(bottle_id)
    if bottle is None:
        await message.reply_text(
            i18n.t("bot.msg.bottle.reply_bottle_not_found", locale=lang)
        )
        return
    sender_id = bottle.sender_id
    if sender_id is None:
        await message.reply_text(
            i18n.t("bot.msg.bottle.reply_sender_not_found", locale=lang)
        )
        return
    try:
        await database.add_bottle_reply(
            bottle_id=bottle_id,
            replier_id=user_id,
            text=text,
            is_anonymous=is_anonymous,
            file_id=file_id,
            media_type=media_type,
        )
    except Exception as e:
        logger.exception(f"Failed to add bottle reply: {e}")
        await message.reply_text(i18n.t("bot.msg.bottle.reply_failed", locale=lang))
        return
    await memttlcache.set(f"{_REPLY_COOLDOWN_PREFIX}{user_id}", True, ttl=3)
    sender = await database.get_user_by_id(sender_id)
    if sender is None:
        await message.reply_text(
            i18n.t("bot.msg.bottle.reply_sender_not_found", locale=lang)
        )
        return
    sender_lang = sender.user_config.lang
    bot_username = client.me.username if client.me else None

    bottle_preview = (
        bottle.text[:100]
        if bottle.text
        else i18n.t("bot.msg.bottle.bottle_preview_media", locale=sender_lang)
    )
    if bottle.text and len(bottle.text) > 100:
        bottle_preview += "..."
    bottle_preview_text = i18n.t(
        "bot.msg.bottle.reply_bottle_preview",
        locale=sender_lang,
    ).format(preview=bottle_preview)

    if is_anonymous:
        reply_header = i18n.t(
            "bot.msg.bottle.reply_received_anonymous_header",
            locale=sender_lang,
        )
    else:
        replier = await database.get_user_by_id(user_id)
        replier_name = (
            replier.full_name if replier else message.from_user.first_name or "神秘人"
        )
        if replier and replier.username:
            replier_display = (
                f'<a href="https://t.me/{replier.username}">{replier_name}</a>'
            )
        else:
            replier_display = replier_name
        reply_header = i18n.t(
            "bot.msg.bottle.reply_received_header",
            locale=sender_lang,
        ).format(sender=replier_display)

    reply_content = f"{reply_header}\n\n{bottle_preview_text}"
    if text:
        reply_content += f"\n\n{text}"

    buttons = [
        [
            types.InlineKeyboardButton(
                i18n.t(
                    "bot.button.bottle.destroy_bottle_after_reply", locale=sender_lang
                ),
                callback_data=f"reply_destroy_bottle {bottle_id} {sender_id}",
            ),
            types.InlineKeyboardButton(
                i18n.t("bot.button.bottle.keep_bottle_after_reply", locale=sender_lang),
                callback_data=f"reply_keep_bottle {sender_id}",
            ),
        ]
    ]
    if bot_username:
        buttons.append(
            [
                types.InlineKeyboardButton(
                    i18n.t("bot.button.bottle.seek", locale=sender_lang),
                    url=f"https://t.me/{bot_username}?start=view_bottle_{bottle_id}",
                )
            ]
        )
    sender_became_unreachable = False
    try:
        if file_id and media_type:
            match media_type:
                case enums.MessageMediaType.PHOTO.name:
                    await client.send_photo(
                        chat_id=sender_id,
                        photo=file_id,
                        caption=reply_content[:1024],
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
                case enums.MessageMediaType.VIDEO.name:
                    await client.send_video(
                        chat_id=sender_id,
                        video=file_id,
                        caption=reply_content[:1024],
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
                case enums.MessageMediaType.AUDIO.name:
                    await client.send_audio(
                        chat_id=sender_id,
                        audio=file_id,
                        caption=reply_content[:1024],
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
                case enums.MessageMediaType.DOCUMENT.name:
                    await client.send_document(
                        chat_id=sender_id,
                        document=file_id,
                        caption=reply_content[:1024],
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
                case enums.MessageMediaType.ANIMATION.name:
                    await client.send_animation(
                        chat_id=sender_id,
                        animation=file_id,
                        caption=reply_content[:1024],
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
                case _:
                    await client.send_message(
                        chat_id=sender_id,
                        text=reply_content,
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=types.InlineKeyboardMarkup(buttons),
                    )
        else:
            await client.send_message(
                chat_id=sender_id,
                text=reply_content,
                parse_mode=enums.ParseMode.HTML,
                reply_markup=types.InlineKeyboardMarkup(buttons),
            )
    except _UNREACHABLE_RECIPIENT_ERRORS as e:
        sender_became_unreachable = True
        reason = _classify_unreachable_error(e)
        await mark_sender_unreachable(sender_id, reason)
        logger.warning(
            f"Bottle reply notification skipped for unreachable sender {sender_id}: "
            f"{e.__class__.__name__} (cached as {reason})"
        )
        notice_key = (
            "bot.msg.bottle.reply_sender_deactivated_saved"
            if reason == "deactivated"
            else "bot.msg.bottle.reply_sender_unreachable_saved"
        )
        await message.reply_text(i18n.t(notice_key, locale=lang))
    except Exception as e:
        logger.exception(f"Failed to send reply notification: {e}")
        await message.reply_text(i18n.t("bot.msg.bottle.reply_failed", locale=lang))
    else:
        if (
            user_id != sender_id
            and user_id > 0
            and (
                file_id is not None
                or coin_guard.has_eligible_coin_text(
                    text, app_config.coin_bottle_reply_min_text_length
                )
            )
        ):
            from kmua.economy import service as economy_service

            await economy_service.record_quest_progress(user_id, "bottle_reply")
            await economy_service.unlock_milestone(user_id, "first_bottle_reply")
            if (
                app_config.coin_add_on_bottle_reply > 0
                and app_config.coin_bottle_reply_daily_limit > 0
            ):
                try:
                    day = coin_guard.utc_day_str()
                    reply_coin_key = f"user:{user_id}:bottle_reply_coins:{day}"
                    per_bottle_key = f"user:{user_id}:bottle_reply_rewarded:{bottle_id}"
                    if await coin_guard.reserve_daily_quota(
                        daily_key=reply_coin_key,
                        daily_limit=app_config.coin_bottle_reply_daily_limit,
                        extra_once_keys=((per_bottle_key, 86400),),
                    ):
                        await coin_guard.grant_activity_coins(
                            user_id, app_config.coin_add_on_bottle_reply
                        )
                except Exception as e:
                    logger.debug(f"bottle reply coin reward skipped: {e}")
        await message.reply_text(i18n.t("bot.msg.bottle.reply_sent", locale=lang))

    original_user_id = bottle_data.get("user_id")
    original_is_owner = bottle_data.get("is_owner")
    original_lang = bottle_data.get("lang")
    original_text = bottle_data.get("text")
    original_file_id = bottle_data.get("file_id")
    original_media_type = bottle_data.get("media_type")

    restored_buttons = _build_bottle_buttons(
        bottle_id=bottle_id,
        user_id=original_user_id,
        is_owner=bool(original_is_owner),
        can_reply=not original_is_owner and not sender_became_unreachable,
        lang=original_lang,
        bot_username=bot_username,
    )
    try:
        if original_media_type and original_file_id:
            if original_text:
                caption = original_text[:1024]
            else:
                caption = None
            match original_media_type:
                case enums.MessageMediaType.PHOTO.name:
                    await reply_to.edit_media(
                        media=types.InputMediaPhoto(
                            original_file_id,
                            caption=caption,  # type: ignore
                            has_spoiler=True,
                        ),
                        reply_markup=types.InlineKeyboardMarkup(restored_buttons),
                    )
                case enums.MessageMediaType.VIDEO.name:
                    await reply_to.edit_media(
                        media=types.InputMediaVideo(
                            original_file_id,
                            caption=caption,  # type: ignore
                            has_spoiler=True,
                        ),
                        reply_markup=types.InlineKeyboardMarkup(restored_buttons),
                    )
                case enums.MessageMediaType.AUDIO.name:
                    await reply_to.edit_media(
                        media=types.InputMediaAudio(original_file_id, caption=caption),  # type: ignore
                        reply_markup=types.InlineKeyboardMarkup(restored_buttons),
                    )
                case enums.MessageMediaType.DOCUMENT.name:
                    await reply_to.edit_media(
                        media=types.InputMediaDocument(
                            original_file_id,
                            caption=caption,  # type: ignore
                        ),
                        reply_markup=types.InlineKeyboardMarkup(restored_buttons),
                    )
                case enums.MessageMediaType.ANIMATION.name:
                    await reply_to.edit_media(
                        media=types.InputMediaAnimation(
                            original_file_id,
                            caption=caption,  # type: ignore
                            has_spoiler=True,
                        ),
                        reply_markup=types.InlineKeyboardMarkup(restored_buttons),
                    )
        elif original_text:
            await reply_to.edit_text(
                original_text,
                reply_markup=types.InlineKeyboardMarkup(restored_buttons),
            )
    except Exception as e:
        logger.error(f"Failed to restore bottle message: {e.__class__.__name__} - {e}")


@Client.on_callback_query(filters.regex(r"^reply_destroy_bottle"), group=0)
async def handle_reply_destroy_bottle_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 3:
        return
    bottle_id = int(data[1])
    user_id = int(data[2])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    try:
        await database.delete_bottle(bottle_id)
    except Exception as e:
        logger.exception(f"Failed to delete bottle: {e}")
        await callback_query.answer(
            i18n.t("bot.msg.bottle.destroy_failed", locale=lang),
            show_alert=True,
        )
        return
    if callback_query.message:
        await callback_query.edit_message_text(
            i18n.t("bot.msg.bottle.bottle_destroyed", locale=lang)
        )
    else:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.bottle_destroyed", locale=lang)
        )


@Client.on_callback_query(filters.regex(r"^reply_keep_bottle"), group=0)
async def handle_reply_keep_bottle_callback(
    client: Client, callback_query: types.CallbackQuery
):
    user = callback_query.from_user
    if not user or not user.id:
        return
    lang = (await database.get_user_config(user.id)).lang
    data = str(callback_query.data).split(" ")
    if len(data) != 2:
        return
    user_id = int(data[1])
    if callback_query.from_user.id != user_id:
        await callback_query.answer(
            i18n.t("bot.msg.bottle.not_your_bottle", locale=lang),
            show_alert=True,
            cache_time=10,
        )
        return
    if callback_query.message:
        await callback_query.edit_message_text(
            i18n.t("bot.msg.bottle.bottle_kept", locale=lang)
        )
    else:
        await callback_query.answer(i18n.t("bot.msg.bottle.bottle_kept", locale=lang))


@Client.on_message(filters.command("banseapest"), group=0)
async def ban_sea_pest(client: Client, message: types.Message):
    user = message.from_user
    if not user or not user.id:
        return
    db_user = await database.get_user_by_id(user.id)
    if not db_user or not db_user.is_bot_global_admin:
        await message.reply_text(
            i18n.t("bot.msg.bottle.ban_no_permission", locale="zh-CN")
        )
        return
    if not message.command or len(message.command) < 2:
        await message.reply_text("用法: /banseapest <user_id> [天数]")
        return
    try:
        target_user_id = int(message.command[1])
        days = int(message.command[2]) if len(message.command) > 2 else 97
    except ValueError:
        await message.reply_text("用户ID和天数必须是数字")
        return
    count = await database.delete_bottles_by_sender(target_user_id)
    await memttlcache.set(
        f"{_BOTTLE_BAN_PREFIX}{target_user_id}", True, ttl=days * 86400
    )
    await message.reply_text(
        i18n.t("bot.msg.bottle.ban_success", locale="zh-CN").format(
            user_id=target_user_id, count=count
        )
    )
