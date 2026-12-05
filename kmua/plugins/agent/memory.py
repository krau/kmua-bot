import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime

import pyrogram
from pyrogram.client import Client

from kmua import common, database, enums
from kmua.common.memory_store import memttlcache
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import quota, state
from kmua.plugins.agent.user_memory import update_user_memory

from . import powermem_usage
from .agent import memory_agent, powermemory
from .myfilter import (
    base_filter,
    mention_me_filter,
    not_bottle_reply_filter,
    reply_me_filter,
)
from .whitelist import is_chat_allowed

_AGENT_MEMORY_TRIGGER_COUNT = 100
# Pyrogram stops dispatching within a group after the first matching handler.
# These paths overlap on group messages, so each memory path needs its own group.
_MEMORY_HANDLER_GROUP = 100
_AGENT_MEMORY_HANDLER_GROUP = 101
_GROUP_MEMORY_HANDLER_GROUP = 102

# Chats/users whose background memory update is currently running.
_group_memory_inflight_chats: set[int] = set()
_user_memory_inflight: set[int] = set()
_agent_memory_inflight: set[int] = set()

# Process-local bounded buffers so ordinary group messages append in O(1)
# instead of pickle-deserializing and re-serializing 100-item lists in
# memttlcache/Redis on every single message (O(N^2) serialization I/O).
_MAX_MEMORY_BUCKETS = 4096
_user_messages_buf: OrderedDict[int, list["UserMessageGlobal"]] = OrderedDict()
_agent_messages_buf: OrderedDict[int, list["AgentMessage"]] = OrderedDict()
_group_messages_buf: OrderedDict[int, list["GroupMessage"]] = OrderedDict()


def _get_buffer[T](buf: OrderedDict[int, list[T]], key: int) -> list[T]:
    items = buf.get(key)
    if items is None:
        if len(buf) >= _MAX_MEMORY_BUCKETS:
            buf.popitem(last=False)
        items = []
        buf[key] = items
    else:
        buf.move_to_end(key)
    return items


_GROUP_MEMORY_MAX_CHARS = 2000
_GROUP_MEMORY_PREFIX = "群聊消息记录:\n"


@dataclass
class UserMessageGlobal:
    chat_id: int
    message_id: int
    text: str


@dataclass
class AgentMessage:
    chat_id: int
    chat_name: str
    is_group: bool
    date: datetime
    text: str


@dataclass
class GroupMessage:
    chat_id: int
    message_id: int
    text: str
    sender_name: str
    sender_id: int
    date: datetime


def _group_memory_chunks(messages: list[GroupMessage]) -> list[str]:
    """Split a group batch into provider-safe, lossless text chunks."""
    budget = _GROUP_MEMORY_MAX_CHARS - len(_GROUP_MEMORY_PREFIX)
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0
    for message in messages:
        line = f"{message.sender_name}({message.sender_id})说: {message.text}"
        while line:
            separator = 1 if current else 0
            capacity = budget - current_size - separator
            if capacity <= 0:
                chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
                current = []
                current_size = 0
                continue
            piece, line = line[:capacity], line[capacity:]
            current.append(piece)
            current_size += separator + len(piece)
            if line:
                chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
                current = []
                current_size = 0
    if current:
        chunks.append(_GROUP_MEMORY_PREFIX + "\n".join(current))
    return chunks


async def _base_memory_filter_func(
    _, client: Client, message: pyrogram.types.Message
) -> bool:
    if not app_config.agent:
        return False
    if not message:
        return False
    if not message.from_user or not message.from_user.id:
        return False
    if not message.chat or not message.chat.id:
        return False
    user = message.from_user
    chat = message.chat
    if not chat.id or not user.id:
        return False
    if not is_chat_allowed(chat.id):
        return False
    if (
        user.is_bot
        or message.outgoing
        or message.service
        or message.automatic_forward
        or message.forward_from_chat
        or message.forward_from
        or message.forward_sender_name
        or message.via_bot
        or (
            user.id
            in (
                enums.ChatID.ANONYMOUS_ADMIN,
                enums.ChatID.SERVICE_CHAT,
                enums.ChatID.FAKE_CHANNEL,
            )
        )
    ):
        return False
    text = message.caption or message.text
    if not text or len(text) < 2 or len(text) > 2048:
        return False
    return True


base_memory_filter = pyrogram.filters.create(_base_memory_filter_func)

agent_memory_filter = (
    base_memory_filter
    & base_filter
    & (reply_me_filter | pyrogram.filters.private | mention_me_filter)
    & not_bottle_reply_filter
)

group_memory_filter = base_memory_filter & pyrogram.filters.group


def format_user_messages(messages: list[AgentMessage]) -> str:
    """按聊天分组、带时间戳的紧凑格式, 供 memory agent 阅读。"""
    if not messages:
        return ""
    grouped: dict[int, list[AgentMessage]] = {}
    for msg in messages:
        grouped.setdefault(msg.chat_id, []).append(msg)
    parts: list[str] = ["用户与 AI 的聊天记录(按聊天分组, 时间为 UTC):"]
    for msgs in grouped.values():
        first = msgs[0]
        header = "私聊" if not first.is_group else f"群聊「{first.chat_name}」"
        parts.append(f"[{header}]")
        for msg in msgs:
            text = msg.text.replace("\n", " ")
            parts.append(f"  {msg.date:%Y-%m-%d %H:%M} {text}")
    return "\n".join(parts)


async def _run_user_memory_update(
    user_id: int,
    texts: str,
    subject: quota.Subject,
    last_update_key: str,
    batch: list[UserMessageGlobal],
) -> None:
    try:
        updated = False
        if memory_agent is not None:
            updated = await update_user_memory(memory_agent, texts, user_id, subject)
        if updated:
            await memttlcache.set(last_update_key, True, ttl=3600)
        else:
            # Keep the attempted batch for retry when update skipped/failed.
            buf = _get_buffer(_user_messages_buf, user_id)
            if len(buf) < 100:
                buf[:] = (batch + buf)[-100:]
    except Exception as e:
        logger.warning(
            f"cross-group user memory update failed for {user_id}: "
            f"{e.__class__.__name__} - {e}"
        )
    finally:
        _user_memory_inflight.discard(user_id)


async def _run_agent_memory_update(
    user_id: int,
    formatted: str,
    subject: quota.Subject,
    last_update_key: str,
    batch: list[AgentMessage],
) -> None:
    try:
        updated = False
        if memory_agent is not None:
            updated = await update_user_memory(
                memory_agent, formatted, user_id, subject
            )
        if updated:
            await memttlcache.set(last_update_key, True, ttl=3600)
        else:
            buf = _get_buffer(_agent_messages_buf, user_id)
            if len(buf) < _AGENT_MEMORY_TRIGGER_COUNT:
                buf[:] = (batch + buf)[-_AGENT_MEMORY_TRIGGER_COUNT:]
    except Exception as e:
        logger.warning(
            f"agent user memory update failed for {user_id}: "
            f"{e.__class__.__name__} - {e}"
        )
    finally:
        _agent_memory_inflight.discard(user_id)


async def _run_group_memory_update(
    chat_id: int,
    batch_messages: list[GroupMessage],
    subject: quota.Subject,
    last_update_key: str,
) -> None:
    assert powermemory is not None
    chunks = _group_memory_chunks(batch_messages)
    logger.debug(
        f"Updating group memory for chat {chat_id} with "
        f"{len(batch_messages)} messages in {len(chunks)} chunks"
    )
    # powermem 自己调模型, 用量只在它的回调里看得到: 整段收集起来, 结束后记到
    # 群账上, 否则这段开销在任何地方都不显示。
    with powermem_usage.collect() as memory_calls:
        try:
            for index, batch_text in enumerate(chunks, start=1):
                coro = powermemory.add(
                    batch_text, infer=True, user_id=f"group_{chat_id}"
                )
                if app_config.agent_model_timeout > 0:
                    result = await asyncio.wait_for(
                        coro, timeout=app_config.agent_model_timeout
                    )
                else:
                    result = await coro
                logger.debug(
                    f"Updated group memory chunk {index}/{len(chunks)} for chat "
                    f"{chat_id}, powermem result: {result}"
                )
        except TimeoutError:
            logger.warning(f"group memory update timed out for chat {chat_id}")
            buf = _get_buffer(_group_messages_buf, chat_id)
            if len(buf) < 100:
                buf[:] = (batch_messages + buf)[-100:]
        except Exception as e:
            logger.exception(
                f"group memory update failed for chat {chat_id}: "
                f"{e.__class__.__name__}: {e}"
            )
            buf = _get_buffer(_group_messages_buf, chat_id)
            if len(buf) < 100:
                buf[:] = (batch_messages + buf)[-100:]
        else:
            await memttlcache.set(last_update_key, True, ttl=3600)
        finally:
            _group_memory_inflight_chats.discard(chat_id)
    memory_usage = powermem_usage.usage_of(memory_calls)
    if memory_usage is not None:
        await quota.settle(subject, memory_usage)


@Client.on_message(base_memory_filter, group=_MEMORY_HANDLER_GROUP)
async def record_memory(client: Client, message: pyrogram.types.Message):
    if not app_config.agent or not app_config.agent_cross_group_memory:
        return
    user = message.from_user
    chat = message.chat
    text = message.caption or message.text
    assert (
        user is not None
        and chat is not None
        and text is not None
        and user.id is not None
        and chat.id is not None
    ), "Invalid message state in record_memory"
    if not is_chat_allowed(chat.id):
        return
    in_group = chat.type in GROUP_CHAT_TYPES
    if in_group:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.ai_reply:
            return

    user_messages = _get_buffer(_user_messages_buf, user.id)
    user_messages.append(
        UserMessageGlobal(
            chat_id=chat.id,
            message_id=message.id,
            text=text,
        )
    )
    if len(user_messages) > 100:
        batch = user_messages[-100:]
        user_messages[:] = batch
        # 每个用户每小时最多成功更新一次记忆
        last_update_key = state.user_memory_update_key(user.id)
        if user.id not in _user_memory_inflight and not await memttlcache.get(
            last_update_key
        ):
            _user_memory_inflight.add(user.id)
            user_messages.clear()
            texts = "\n".join(um.text for um in batch)
            common.spawn(
                _run_user_memory_update(
                    user.id,
                    texts,
                    quota.subject_of(message),
                    last_update_key,
                    batch,
                ),
                name=f"user-memory-{user.id}",
            )


@Client.on_message(agent_memory_filter, group=_AGENT_MEMORY_HANDLER_GROUP)
async def record_agent_memory(client: Client, message: pyrogram.types.Message):
    if not app_config.agent:
        return
    user = message.from_user
    chat = message.chat
    text = message.caption or message.text
    assert (
        user is not None
        and chat is not None
        and text is not None
        and user.id is not None
        and chat.id is not None
    ), "Invalid message state in record_agent_memory"
    if not is_chat_allowed(chat.id):
        return
    in_group = chat.type in GROUP_CHAT_TYPES
    if in_group:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.ai_reply:
            return
        chat_name = chat.title or f"chat {chat.id}"
    else:
        chat_name = ""

    agent_messages = _get_buffer(_agent_messages_buf, user.id)
    agent_messages.append(
        AgentMessage(
            chat_id=chat.id,
            chat_name=chat_name,
            is_group=in_group,
            date=message.date or datetime.now(UTC),
            text=text,
        )
    )
    if len(agent_messages) >= _AGENT_MEMORY_TRIGGER_COUNT:
        batch = agent_messages[-_AGENT_MEMORY_TRIGGER_COUNT:]
        agent_messages[:] = batch
        # 每个用户每小时最多成功更新一次记忆
        last_update_key = state.agent_memory_update_key(user.id)
        if user.id not in _agent_memory_inflight and not await memttlcache.get(
            last_update_key
        ):
            _agent_memory_inflight.add(user.id)
            agent_messages.clear()
            common.spawn(
                _run_agent_memory_update(
                    user.id,
                    format_user_messages(batch),
                    quota.subject_of(message),
                    last_update_key,
                    batch,
                ),
                name=f"agent-memory-{user.id}",
            )


@Client.on_message(group_memory_filter, group=_GROUP_MEMORY_HANDLER_GROUP)
async def record_group_memory(client: Client, message: pyrogram.types.Message):
    if not app_config.agent or not app_config.agent_group_memory:
        return
    if powermemory is None:
        return
    user = message.from_user
    chat = message.chat
    text = message.caption or message.text
    assert (
        user is not None
        and chat is not None
        and text is not None
        and user.id is not None
        and chat.id is not None
    ), "Invalid message state in record_group_memory"
    if not is_chat_allowed(chat.id):
        return
    # 利用缓存的 chat config，避免重复 DB 查询
    chat_config = await database.get_chat_config(chat.id)
    if not chat_config.ai_reply or not chat_config.group_memory_enabled:
        return

    group_messages = _get_buffer(_group_messages_buf, chat.id)
    group_messages.append(
        GroupMessage(
            chat_id=chat.id,
            message_id=message.id,
            text=text,
            sender_name=user.full_name or f"{user.id}",
            sender_id=user.id,
            date=message.date or datetime.now(UTC),
        )
    )
    if len(group_messages) > 100:
        batch_messages = group_messages[-100:]
        # 每个群组每小时最多通过此函数更新一次记忆
        last_update_key = state.group_memory_update_key(chat.id)
        last_updated = await memttlcache.get(last_update_key)
        subject = quota.Subject(user_id=None, chat_id=chat.id, in_group=True)
        if last_updated or chat.id in _group_memory_inflight_chats:
            group_messages.clear()
        elif not await quota.can_start(subject):
            # 群没额度就别总结, 静默跳过: 保留这批消息(截到最近 100 条), 等有额度时再补,
            # 也不消耗"每小时一次"的名额。
            logger.debug(f"Skip group memory update for chat {chat.id}: no quota")
            group_messages[:] = batch_messages
        else:
            _group_memory_inflight_chats.add(chat.id)
            group_messages.clear()
            common.spawn(
                _run_group_memory_update(
                    chat.id,
                    batch_messages,
                    subject,
                    last_update_key,
                ),
                name=f"group-memory-{chat.id}",
            )
