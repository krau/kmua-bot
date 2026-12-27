import datetime
import html
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass

import pyrogram
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.types import Chat, User

from kmua import database, enums
from kmua.bot import client
from kmua.config import app_config
from kmua.database.models import ChatData, UserData
from kmua.logger import logger

from .memory_store import memttlcache
from .rich_message import message_plain_text

_MAX_TRACKED_CHATS = 4096
_LATEST_MSG_ID_TTL = 30 * 86400
_chat_cached_msg_ids: OrderedDict[int, deque[int]] = OrderedDict()
_chat_latest_msg_ids: OrderedDict[int, int] = OrderedDict()


def chat_message_cache_key(chat_id: int, message_id: int) -> str:
    """Generate a cache key for a chat message."""
    return f"chat_history:{chat_id}:{message_id}"


def chat_latest_message_id_key(chat_id: int) -> str:
    """Generate a cache key for the latest known message ID in a chat."""
    return f"chat_latest_msg_id:{chat_id}"


def _set_latest_msg_id_l1(chat_id: int, message_id: int) -> None:
    if chat_id in _chat_latest_msg_ids:
        _chat_latest_msg_ids.move_to_end(chat_id)
    elif len(_chat_latest_msg_ids) >= _MAX_TRACKED_CHATS:
        _chat_latest_msg_ids.popitem(last=False)
    _chat_latest_msg_ids[chat_id] = message_id


async def record_chat_latest_message_id(chat_id: int, message_id: int) -> None:
    """Monotonically record the latest observed message ID for a chat.

    Backed by a bounded in-process L1 dict plus `memttlcache` (Redis in
    production) so headless runs such as scheduled tasks still know the group's
    latest message ID after a process restart.
    """
    if not chat_id or not message_id or message_id <= 0:
        return
    prev = _chat_latest_msg_ids.get(chat_id)
    if prev is not None:
        if message_id <= prev:
            return
        _set_latest_msg_id_l1(chat_id, message_id)
    else:
        key = chat_latest_message_id_key(chat_id)
        cached: int | None = None
        try:
            raw = await memttlcache.get(key, None)
            if isinstance(raw, int) and raw > 0:
                cached = raw
        except Exception as e:
            logger.debug(
                f"Failed to read latest message id for chat {chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )
        if cached is not None and cached >= message_id:
            _set_latest_msg_id_l1(chat_id, cached)
            return
        _set_latest_msg_id_l1(chat_id, message_id)

    try:
        await memttlcache.set(
            chat_latest_message_id_key(chat_id),
            message_id,
            ttl=_LATEST_MSG_ID_TTL,
        )
    except Exception as e:
        logger.debug(
            f"Failed to persist latest message id for chat {chat_id}: "
            f"{e.__class__.__name__}: {e}"
        )


async def get_chat_latest_message_id(chat_id: int) -> int | None:
    """Return the highest known message ID for `chat_id`, or None if unknown."""
    if not chat_id:
        return None
    best = _chat_latest_msg_ids.get(chat_id)
    if best is None:
        try:
            raw = await memttlcache.get(chat_latest_message_id_key(chat_id), None)
            if isinstance(raw, int) and raw > 0:
                best = raw
        except Exception as e:
            logger.debug(
                f"Failed to load latest message id for chat {chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )
    ring = _chat_cached_msg_ids.get(chat_id)
    if ring:
        ring_max = max(ring)
        if ring_max > 0 and (best is None or ring_max > best):
            best = ring_max
    if best is not None and best > 0:
        _set_latest_msg_id_l1(chat_id, best)
        return best
    return None


def chat_message_object_cache_key(chat_id: int, message_id: int) -> str:
    """Generate a cache key for a full chat message object."""
    return f"chat_message_obj:{chat_id}:{message_id}"


async def cache_message_object(message: pyrogram.types.Message) -> None:
    """Cache a full, non-deleted message object for later retrieval.

    Enforces `app_config.cache_message_object_per_chat_limit` per chat so busy
    groups cannot retain tens of thousands of full Pyrogram Message graphs.
    """
    if getattr(message, "empty", False):
        return
    if not message.chat or not message.chat.id:
        return

    chat_id = message.chat.id
    message_id = message.id
    await record_chat_latest_message_id(chat_id, message_id)
    cache_key = chat_message_object_cache_key(chat_id, message_id)
    ttl = app_config.cachettl_message_object
    await memttlcache.set(cache_key, message, ttl=ttl)

    limit = app_config.cache_message_object_per_chat_limit
    if limit > 0:
        ring = _chat_cached_msg_ids.get(chat_id)
        if ring is None:
            if len(_chat_cached_msg_ids) >= _MAX_TRACKED_CHATS:
                evict_chat_id, evict_ring = _chat_cached_msg_ids.popitem(last=False)
                for old_id in evict_ring:
                    await memttlcache.delete(
                        chat_message_object_cache_key(evict_chat_id, old_id)
                    )
            ring = deque()
            _chat_cached_msg_ids[chat_id] = ring
        else:
            _chat_cached_msg_ids.move_to_end(chat_id)
        ring.append(message_id)
        while len(ring) > limit:
            evicted_id = ring.popleft()
            if evicted_id != message_id:
                await memttlcache.delete(
                    chat_message_object_cache_key(chat_id, evicted_id)
                )


async def invalidate_cached_message_objects(
    messages: Iterable[pyrogram.types.Message],
) -> None:
    """Remove message-object cache entries announced as deleted by Telegram."""
    for message in messages:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        message_id = getattr(message, "id", None)
        if chat_id is None or not message_id:
            continue
        await memttlcache.delete(chat_message_object_cache_key(chat_id, message_id))


async def get_cached_message_object(
    chat_id: int, message_id: int
) -> pyrogram.types.Message | None:
    """Get a cached message object."""
    cache_key = chat_message_object_cache_key(chat_id, message_id)
    return await memttlcache.get(cache_key, None)


async def get_cached_messages_objects(
    chat_id: int, message_ids: list[int]
) -> list[pyrogram.types.Message]:
    """Get multiple cached message objects, fetching from API if not in cache."""
    cached_messages: dict[int, pyrogram.types.Message] = {}
    to_fetch_ids: list[int] = []

    unique_ids = list(dict.fromkeys(message_ids))
    keys = [chat_message_object_cache_key(chat_id, msg_id) for msg_id in unique_ids]
    cached_values = await memttlcache.get_many(keys)

    for msg_id, key, cached in zip(unique_ids, keys, cached_values):
        if cached is not None and getattr(cached, "empty", False):
            await memttlcache.delete(key)
            cached = None
        if cached is not None:
            cached_messages[msg_id] = cached
        else:
            to_fetch_ids.append(msg_id)

    if to_fetch_ids:
        logger.debug(f"Fetching {len(to_fetch_ids)} uncached messages from API")
        try:
            fetched = await client.get_messages(
                chat_id=chat_id,
                message_ids=to_fetch_ids,
            )
            if isinstance(fetched, pyrogram.types.Message):
                fetched = [fetched] if fetched else []
            else:
                fetched = fetched or []

            for msg in fetched:
                if msg and not getattr(msg, "empty", False):
                    await cache_message_object(msg)
                    cached_messages[msg.id] = msg
        except Exception as e:
            logger.debug(f"Failed to fetch messages from API: {e}")

    result = list(cached_messages.values())
    result.sort(key=lambda x: x.id)
    return result


@dataclass
class HistoryMessage:
    message_id: int
    chat_id: int
    user_id: int
    text: str
    time: datetime.datetime | None


async def get_messages_with_cache(
    chat_id: int,
    message_ids: list[int],
    reply: bool = False,
    pinned: bool = False,
    replies: int = 1,
) -> list[HistoryMessage]:
    logger.debug(f"Fetching {len(message_ids)} messages for {chat_id}")
    to_fetch_ids = []
    cached_messages: dict[int, HistoryMessage] = {}
    unique_ids = list(dict.fromkeys(message_ids))
    keys = [chat_message_cache_key(chat_id, i) for i in unique_ids]
    cached_values = await memttlcache.get_many(keys)
    for i, cached_msg in zip(unique_ids, cached_values):
        if cached_msg is not None:
            cached_messages[i] = cached_msg
        else:
            to_fetch_ids.append(i)
    fetched_messages: list[pyrogram.types.Message] = []
    if to_fetch_ids:
        fetched = await client.get_messages(
            chat_id=chat_id,
            message_ids=to_fetch_ids,
            reply=reply,
            pinned=pinned,
            replies=replies,
        )

        if isinstance(fetched, pyrogram.types.Message):
            fetched = [fetched]
        fetched_messages.extend(fetched or [])
    new_history_messages: list[HistoryMessage] = []
    for msg in fetched_messages:
        if not (msg.sender_chat or msg.from_user):
            continue
        text = message_plain_text(msg)
        if not text:
            continue
        new_history_messages.append(
            HistoryMessage(
                message_id=msg.id,
                chat_id=msg.chat.id if msg.chat and msg.chat.id else 0,
                user_id=(
                    msg.sender_chat.id
                    if msg.sender_chat and msg.sender_chat.id is not None
                    else msg.from_user.id
                    if msg.from_user and msg.from_user.id is not None
                    else 0
                ),
                text=text,
                time=msg.date,
            )
        )
    for msg in new_history_messages:
        await memttlcache.set(
            chat_message_cache_key(chat_id, msg.message_id),
            msg,
            ttl=app_config.cachettl_history_message,
        )
    history_messages: list[HistoryMessage] = [
        *new_history_messages,
        *cached_messages.values(),
    ]
    history_messages.sort(key=lambda x: 0 if x.time is None else x.time.timestamp())
    return history_messages


async def mention_html(chat: User | Chat | UserData | ChatData) -> str:
    if not chat.id:
        raise ValueError("Chat must have an ID")
    db_user = await database.get_user_by_id(chat.id)
    if not db_user:
        raise ValueError("User not found in database")
    if not db_user.is_real_user:
        if db_user.username and db_user.full_name:
            return f"<a href='https://t.me/{db_user.username}'>{html.escape(db_user.full_name)}</a>"
    return f"<a href='tg://user?id={db_user.id}'>{html.escape(db_user.full_name)}</a>"


async def can_user_manage_bot_in_chat(
    user: User | Chat | int, chat: Chat | int
) -> bool:
    if isinstance(chat, Chat):
        if chat.type == ChatType.PRIVATE:
            raise ValueError("Chat must not be private")
    user_id = user.id if isinstance(user, (User, Chat)) else user
    chat_id = chat.id if isinstance(chat, Chat) else chat
    if not user_id or not chat_id:
        raise ValueError("User ID and Chat ID must not be None")
    if user_id == enums.ChatID.ANONYMOUS_ADMIN:
        return True
    db_user = await database.get_user_by_id(user_id)
    if db_user is None:
        raise ValueError("User not found")
    if db_user.is_bot_global_admin:
        return True
    association = await database.get_association(user_id, chat_id)
    if association is None:
        return False
    if association.is_bot_admin:
        return True
    if await memttlcache.get(f"can_manage_bot:{user_id}:{chat_id}", None):
        return True
    chat_member = await client.get_chat_member(chat_id, user_id)
    if chat_member.status == ChatMemberStatus.OWNER:
        association.is_bot_admin = True
        await database.update_association(association)
        return True
    if chat_member.status == ChatMemberStatus.ADMINISTRATOR:
        if (
            chat_member.privileges is not None
            and chat_member.privileges.can_promote_members
        ):
            await memttlcache.set(f"can_manage_bot:{user_id}:{chat_id}", True, ttl=3600)
            return True
    return False


def get_message_origin(
    message: pyrogram.types.Message,
) -> pyrogram.types.User | pyrogram.types.Chat | None:
    if origin := message.forward_origin:
        match origin.type:
            case pyrogram.enums.MessageOriginType.USER:
                return origin.sender_user  # type: ignore
            case pyrogram.enums.MessageOriginType.CHANNEL:
                return origin.chat  # type: ignore
            case pyrogram.enums.MessageOriginType.CHAT:
                return origin.sender_chat  # type: ignore
    return message.sender_chat or message.from_user


async def get_chat_member(
    client: pyrogram.client.Client,
    chat_id: int,
    user_id: int | str,
    *,
    use_cache: bool = True,
) -> pyrogram.types.ChatMember:
    """Get chat member with cache

    Arguments:
        client -- pyrogram client
        chat_id -- chat_id
        user_id -- user_id
        use_cache -- return the one-hour cached value when available

    Returns:
        ChatMember
    """
    cache_key = f"chat_member:{chat_id}:{user_id}"
    if use_cache:
        cached = await memttlcache.get(cache_key, None)
        if cached and isinstance(cached, pyrogram.types.ChatMember):
            return cached
    member = await client.get_chat_member(chat_id, user_id)
    await memttlcache.set(cache_key, member, ttl=3600)
    return member
