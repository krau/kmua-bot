import pyrogram
import pyrogram.errors
from pyrogram.client import Client

from kmua import common, database
from kmua.logger import logger

_NO_DELETE_PERM_PREFIX = "service_delete:no_perm:"
_NO_DELETE_PERM_TTL = 3600


async def clear_service_delete_no_perm(chat_id: int) -> None:
    await common.memttlcache.delete(f"{_NO_DELETE_PERM_PREFIX}{chat_id}")


@Client.on_message(pyrogram.filters.service & pyrogram.filters.group, group=1)
async def delete_service_message(client: Client, message: pyrogram.types.Message):
    chat = message.chat
    if chat is None or chat.id is None:
        return
    chat_config = await database.get_chat_config(chat.id)
    if not chat_config.delete_events_enabled:
        return
    no_perm_key = f"{_NO_DELETE_PERM_PREFIX}{chat.id}"
    if await common.memttlcache.get(no_perm_key):
        return
    if message.service:
        try:
            await message.delete()
        except (
            pyrogram.errors.MessageDeleteForbidden,
            pyrogram.errors.ChatAdminRequired,
        ) as e:
            await common.memttlcache.set(no_perm_key, True, ttl=_NO_DELETE_PERM_TTL)
            logger.warning(
                f"Bot lacks delete rights in chat {chat.id}; pausing service "
                f"message deletion for 1h ({e.__class__.__name__})"
            )
        except Exception as e:
            logger.error(
                f"Failed to delete service message {message.id} in chat {chat.id}: {e.__class__.__name__}:{e}"
            )
