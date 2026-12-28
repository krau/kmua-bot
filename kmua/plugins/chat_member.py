from pyrogram import filters
from pyrogram.client import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.types import ChatMemberUpdated, Message

from kmua import common, database
from kmua.common import ops
from kmua.common.chat_member import (
    chat_member_update_user,
    is_current_chat_member,
)
from kmua.config import app_config
from kmua.enums import ChatID
from kmua.i18n import i18n
from kmua.logger import logger
from kmua.plugins.verify import verify as verify_plugin


@Client.on_chat_member_updated(filters.group, group=0)
async def chat_member_updated(
    client: Client, chat_member_updated: ChatMemberUpdated
) -> None:
    """Synchronize DB membership with Telegram's member-status updates.

    Telegram only sends other members' ``chat_member`` updates to bots that are
    administrators in the group. Kurigram exposes raw transitions either by
    omitting one side or with an explicit LEFT/BANNED/RESTRICTED snapshot, so
    decisions are based on effective membership instead of field presence.
    """
    chat = chat_member_updated.chat
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return
    old_member = chat_member_updated.old_chat_member
    new_member = chat_member_updated.new_chat_member
    user = chat_member_update_user(old_member, new_member)
    if user is None or user.id is None:
        return

    user_id = user.id
    was_member = is_current_chat_member(old_member)
    is_member = is_current_chat_member(new_member)
    gained_membership = is_member and not was_member
    lost_membership = was_member and not is_member
    is_banned = new_member is not None and new_member.status == ChatMemberStatus.BANNED

    # A fresh get_chat_member call should observe the new role/tag immediately.
    await common.memttlcache.delete(f"chat_member:{chat_id}:{user_id}")

    if user.is_deleted or user.full_name is None:
        logger.warning(f"User is deleted or has no full name: {user}")
        if lost_membership or is_banned:
            await database.remove_association(user_id, chat_id)
            await verify_plugin.handle_user_left(chat_id, user_id)
        return

    db_user = await database.upsert_user(user)
    db_chat = await database.upsert_chat(chat)
    if not db_user or not db_chat:
        return

    if gained_membership:
        logger.info(f"[{chat_id}]({user_id}): {user.full_name} joined the chat")
        await database.add_association_in_chat(db_chat, db_user)
    elif lost_membership or is_banned:
        action = "was banned from" if is_banned else "left"
        logger.info(f"[{chat_id}]({user_id}): {user.full_name} {action} the chat")
        await database.remove_association(db_user.id, db_chat.id)
        await verify_plugin.handle_user_left(chat_id, user_id)


@Client.on_message(filters.group & filters.left_chat_member, group=0)
async def on_left_chat_member(client: Client, message: Message):
    """
    Handle the event when a user leaves a group chat.
    This is a fallback for cases where the chat_member_updated event does not trigger.
    """
    chat = message.chat
    user = message.left_chat_member
    chat_id = getattr(chat, "id", None)
    user_id = getattr(user, "id", None)
    if chat_id is None or user_id is None:
        return
    db_chat = await database.upsert_chat(chat)
    if not db_chat:
        return
    await common.memttlcache.delete(f"chat_member:{chat_id}:{user_id}")
    logger.info(f"[{chat_id}]({user_id}): {user.full_name} left the chat")
    await database.remove_association(user_id, chat_id)
    await verify_plugin.handle_user_left(chat_id, user_id)


@Client.on_message(filters.group & filters.command("syncmembers"), group=0)
async def sync_chat_members(client: Client, message: Message):
    chat = message.chat
    if not chat or not chat.id:
        return
    sender_chat = message.sender_chat
    is_anonymous_admin = (sender_chat is not None and sender_chat.id == chat.id) or (
        message.from_user is not None and message.from_user.id == ChatID.ANONYMOUS_ADMIN
    )
    actor = message.sender_chat or message.from_user
    db_chat = await database.upsert_chat(chat)
    if not db_chat:
        logger.error(f"Failed to upsert chat {chat.id}")
        return
    lang = db_chat.chat_config.lang
    if is_anonymous_admin:
        can_manage = True
    else:
        if actor is None:
            return
        try:
            can_manage = await common.can_user_manage_bot_in_chat(actor, chat)
        except Exception as e:
            logger.debug(f"syncmembers permission check failed for {chat.id}: {e}")
            can_manage = False
    if not can_manage:
        await message.reply_text(i18n.t("bot.msg.no_permission_group", locale=lang))
        return
    cooldown_key = f"sync_members:{chat.id}"
    if await common.memttlcache.get(cooldown_key):
        await message.reply_text(i18n.t("bot.msg.sync_members_cd", locale=lang))
        return
    await common.memttlcache.set(cooldown_key, True, app_config.cachettl_sync_members)
    await message.reply_text(i18n.t("bot.msg.sync_members_start", locale=lang))
    # 在数据库中删除已经不在群组中的用户
    try:
        result = await ops.sync_chat_members(chat.id)
    except Exception as e:
        logger.error(f"Failed to sync members for chat {chat.id}: {e}")
        await common.memttlcache.delete(cooldown_key)
        await message.reply_text(i18n.t("bot.msg.sync_members_error", locale=lang))
        return
    await message.reply_text(
        i18n.t("bot.msg.sync_members_done", locale=lang).format(count=result.removed)
    )
