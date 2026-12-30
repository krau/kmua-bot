from collections.abc import Iterable
from string import Template

import pyrogram
import pyrogram.errors
from pyrogram.client import Client

from kmua import common, database, i18n
from kmua.common.chat_member import joined_chat_member
from kmua.common.coin_guard import reserve_once_key
from kmua.common.utils import forum_thread_id
from kmua.logger import logger

_JOIN_GREETING_DEDUP_TTL = 60
_GREETING_FORBIDDEN_PREFIX = "greeting:send_forbidden:"
_GREETING_TOPIC_CLOSED_PREFIX = "greeting:topic_closed:"
_GREETING_FORBIDDEN_TTL = 6 * 3600

_GREETING_FORBIDDEN_ERRORS = (
    pyrogram.errors.ChatSendPlainForbidden,
    pyrogram.errors.ChatWriteForbidden,
)


async def clear_greeting_forbidden(chat_id: int) -> None:
    await common.memttlcache.delete(f"{_GREETING_FORBIDDEN_PREFIX}{chat_id}")


@Client.on_message(pyrogram.filters.command("greet") & pyrogram.filters.group, group=0)
async def set_greeting_command(client: Client, message: pyrogram.types.Message):
    chat = message.chat
    user = message.sender_chat or message.from_user
    if not chat or chat.id is None or not user:
        return
    chat_config = await database.get_chat_config(chat)
    if not await common.can_user_manage_bot_in_chat(user, chat):
        await message.reply(
            i18n.t("bot.msg.no_permission_group", locale=chat_config.lang)
        )
        return
    if not message.command:
        return
    if len(message.command) < 2:
        await message.reply(i18n.t("bot.msg.greeting.usage", locale=chat_config.lang))
        return
    action = message.command[1].lower()
    match action:
        case "set":
            if len(message.command) < 3:
                await message.reply(
                    i18n.t("bot.msg.greeting.set_usage", locale=chat_config.lang)
                )
                return
            greeting_text = " ".join(message.command[2:])
            if len(greeting_text) > 1024:
                await message.reply(
                    i18n.t("bot.msg.greeting.too_long", locale=chat_config.lang)
                )
                return
            chat_config.greeting = greeting_text
            await database.update_chat_config(chat.id, chat_config)
            await clear_greeting_forbidden(chat.id)
            await message.reply(
                i18n.t("bot.msg.greeting.set_success", locale=chat_config.lang)
            )
        case "remove":
            chat_config.greeting = None
            await database.update_chat_config(chat.id, chat_config)
            await message.reply(
                i18n.t("bot.msg.greeting.remove_success", locale=chat_config.lang)
            )
        case "show":
            if chat_config.greeting is None:
                await message.reply(
                    i18n.t("bot.msg.greeting.not_set", locale=chat_config.lang)
                )
            else:
                try:
                    t = Template(chat_config.greeting)
                    greeting_text = t.safe_substitute(
                        user=user.mention(style="html")
                        if isinstance(user, pyrogram.types.User)
                        else common.mention_html(user),
                        chat=chat.title,
                    )
                    await message.reply(
                        greeting_text,
                        parse_mode=pyrogram.enums.ParseMode.HTML,
                    )
                except Exception as e:
                    logger.error(
                        f"Error in greeting template: {e.__class__.__name__}:{e}"
                    )
                    await message.reply(
                        i18n.t(
                            "bot.msg.greeting.template_error", locale=chat_config.lang
                        )
                    )
        case _:
            await message.reply(
                i18n.t("bot.msg.greeting.usage", locale=chat_config.lang)
            )


async def _greet_join_users(
    client: Client,
    chat: pyrogram.types.Chat,
    users: Iterable[pyrogram.types.User | None],
    *,
    reply_to: pyrogram.types.Message | None = None,
) -> None:
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return
    db_chat = await database.get_chat_by_id(chat_id)
    if db_chat is None:
        return
    greeting = db_chat.chat_config.greeting
    if not greeting:
        return
    forbidden_key = f"{_GREETING_FORBIDDEN_PREFIX}{chat_id}"
    if await common.memttlcache.get(forbidden_key):
        return
    thread_id = forum_thread_id(reply_to)
    topic_closed_key = f"{_GREETING_TOPIC_CLOSED_PREFIX}{chat_id}:{thread_id or 0}"
    if await common.memttlcache.get(topic_closed_key):
        return

    template = Template(greeting)
    for member in users:
        if member is None or member.id is None:
            continue
        if client.me is not None and member.id == client.me.id:
            continue
        dedup_key = f"join_greeting:{chat_id}:{member.id}"
        if not await reserve_once_key(dedup_key, _JOIN_GREETING_DEDUP_TTL):
            continue
        try:
            greet_text = template.safe_substitute(
                user=member.mention(style="html"),
                chat=chat.title,
            )
            if reply_to is not None:
                await reply_to.reply(
                    greet_text,
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
            else:
                await client.send_message(
                    chat_id,
                    greet_text,
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
        except pyrogram.errors.TopicClosed:
            await common.memttlcache.set(
                topic_closed_key, True, ttl=_GREETING_FORBIDDEN_TTL
            )
            logger.warning(
                f"Greeting paused for 6h in closed topic {thread_id or 0} "
                f"of chat {chat_id}"
            )
            return
        except _GREETING_FORBIDDEN_ERRORS as e:
            await common.memttlcache.set(
                forbidden_key, True, ttl=_GREETING_FORBIDDEN_TTL
            )
            logger.warning(
                f"Greeting paused for 6h in chat {chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )
            return
        except Exception as e:
            await common.memttlcache.delete(dedup_key)
            logger.error(
                f"Error sending greeting to {member.id} in {chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )


@Client.on_message(pyrogram.filters.new_chat_members & pyrogram.filters.group, group=1)
async def greeting_new_member(client: Client, message: pyrogram.types.Message) -> None:
    """Fallback for chats that still deliver the join service message."""
    chat = message.chat
    if chat is None or not message.new_chat_members:
        return
    await _greet_join_users(
        client,
        chat,
        message.new_chat_members,
        reply_to=message,
    )


@Client.on_chat_member_updated(pyrogram.filters.group, group=1)
async def greeting_chat_member_joined(
    client: Client, update: pyrogram.types.ChatMemberUpdated
) -> None:
    """Reliable join trigger; large groups may stop sending new_chat_members."""
    member = joined_chat_member(update)
    if member is None or member.user is None:
        return
    await _greet_join_users(client, update.chat, [member.user])
