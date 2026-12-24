import json
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import sqlalchemy
import sqlalchemy.dialects
import sqlalchemy.dialects.mysql
import sqlalchemy.dialects.postgresql
import sqlalchemy.dialects.sqlite
from pyrogram.types import Chat
from sqlalchemy.ext.asyncio import AsyncSession

from kmua.common.memory_store import memttlcache
from kmua.config import app_config, runtime_config
from kmua.database import pagination

from .db import AsyncSessionFactory, with_session, with_tx
from .models import ChatConfig, ChatData, UserChatAssociation, UserData

# Bounded LRU cache of synced chat identity snapshots:
# key: chat_id, value: (title, username)
_UPSERT_CHAT_CACHE_MAX = 5_000
_upsert_chat_cache: OrderedDict[int, tuple] = OrderedDict()

_CHAT_CONFIG_CACHE_TTL = 300  # 5 分钟
_CHAT_CONFIG_L1_TTL = 60.0 if app_config.redis else 300.0
_CHAT_CONFIG_CACHE_PREFIX = "chat_config:"
_chat_config_l1: OrderedDict[int, tuple[float, ChatConfig]] = OrderedDict()


def _clone_title_permissions(raw: dict | str | None) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _clone_chat_config(cfg: ChatConfig) -> ChatConfig:
    return replace(
        cfg,
        title_permissions=_clone_title_permissions(cfg.title_permissions),
        parse_sites_enabled=(
            dict(cfg.parse_sites_enabled)
            if isinstance(cfg.parse_sites_enabled, dict)
            else {}
        ),
        verify_questions=(
            list(cfg.verify_questions)
            if isinstance(cfg.verify_questions, list)
            else []
        ),
    )


def _l1_get_chat_config(chat_id: int) -> ChatConfig | None:
    entry = _chat_config_l1.get(chat_id)
    if entry is None:
        return None
    expires_at, cfg = entry
    if time.monotonic() >= expires_at:
        _chat_config_l1.pop(chat_id, None)
        return None
    _chat_config_l1.move_to_end(chat_id)
    return _clone_chat_config(cfg)


def _l1_set_chat_config(chat_id: int, cfg: ChatConfig) -> None:
    if chat_id in _chat_config_l1:
        _chat_config_l1.move_to_end(chat_id)
    elif len(_chat_config_l1) >= _UPSERT_CHAT_CACHE_MAX:
        _chat_config_l1.popitem(last=False)
    _chat_config_l1[chat_id] = (
        time.monotonic() + _CHAT_CONFIG_L1_TTL,
        _clone_chat_config(cfg),
    )


def _cache_chat_snapshot(chat_id: int, snapshot: tuple) -> None:
    if chat_id in _upsert_chat_cache:
        _upsert_chat_cache.move_to_end(chat_id)
    elif len(_upsert_chat_cache) >= _UPSERT_CHAT_CACHE_MAX:
        _upsert_chat_cache.popitem(last=False)
    _upsert_chat_cache[chat_id] = snapshot


@with_session
async def count_chats(session: AsyncSession | None = None) -> int:
    assert session is not None

    stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(ChatData)
    result = await session.execute(stmt)
    return result.scalar() or 0


async def ensure_chat_synced(chat: Chat) -> ChatConfig:
    """Ensure chat identity is persisted and return its ChatConfig.

    Hot-path helper for per-message middleware: avoids opening any DB session
    or hitting Redis when both identity snapshot and L1 config cache hit.
    """
    if chat.id is None:
        raise ValueError("chat.id must not be None")
    chat_id: int = chat.id
    cache_data = (chat.title, chat.username)
    if _upsert_chat_cache.get(chat_id) == cache_data:
        _upsert_chat_cache.move_to_end(chat_id)
        l1_cfg = _l1_get_chat_config(chat_id)
        if l1_cfg is not None:
            return l1_cfg
        return await get_chat_config(chat_id)
    chat_db = await upsert_chat(chat)
    cfg = chat_db.chat_config
    _l1_set_chat_config(chat_id, cfg)
    return _clone_chat_config(cfg)


async def upsert_chat(chat: Chat, session: AsyncSession | None = None) -> ChatData:
    if chat.id is None:
        raise ValueError("chat.id must not be None")
    chat_id: int = chat.id

    # Fast read-only path when identity snapshot is unchanged (no write tx!).
    cache_data = (chat.title, chat.username)
    if _upsert_chat_cache.get(chat_id) == cache_data:
        _upsert_chat_cache.move_to_end(chat_id)
        if session is not None:
            cached = await session.get(ChatData, chat_id)
            if cached is not None:
                return cached
        else:
            async with AsyncSessionFactory() as read_session:
                cached = await read_session.get(ChatData, chat_id)
                if cached is not None:
                    return cached

    return await _upsert_chat_tx(chat, chat_id, cache_data, session=session)


@with_tx
async def _upsert_chat_tx(
    chat: Chat,
    chat_id: int,
    cache_data: tuple,
    session: AsyncSession | None = None,
) -> ChatData:
    assert session is not None

    if runtime_config.db_is_postgres:
        stmt = (
            sqlalchemy.dialects.postgresql.insert(ChatData)
            .values(
                id=chat_id,
                title=chat.title,
                username=chat.username,
            )
            .on_conflict_do_update(
                index_elements=["id"],
                set_={
                    "title": chat.title,
                    "username": chat.username,
                },
            )
            .returning(ChatData)
        )
    elif runtime_config.db_is_mysql:
        stmt = (
            sqlalchemy.dialects.mysql.insert(ChatData)
            .values(
                id=chat_id,
                title=chat.title,
                username=chat.username,
            )
            .on_duplicate_key_update(
                title=chat.title,
                username=chat.username,
            )
            .returning(ChatData)
        )
    elif runtime_config.db_is_sqlite:
        stmt = (
            sqlalchemy.dialects.sqlite.insert(ChatData)
            .values(
                id=chat_id,
                title=chat.title,
                username=chat.username,
            )
            .on_conflict_do_update(
                index_elements=["id"],
                set_={
                    "title": chat.title,
                    "username": chat.username,
                },
            )
            .returning(ChatData)
        )
    else:
        chat_data = await session.get(ChatData, chat_id)
        if chat_data is None:
            chat_data = ChatData(
                id=chat_id,
                title=chat.title,
                username=chat.username,
            )
            session.add(chat_data)
        else:
            chat_data.title = chat.title or ""
            chat_data.username = chat.username
        _cache_chat_snapshot(chat_id, cache_data)
        return chat_data

    result = await session.execute(stmt)
    chat_data = result.scalars().first()
    if chat_data is not None:
        _cache_chat_snapshot(chat_id, cache_data)
        return chat_data

    data = await session.get(ChatData, chat_id)
    assert data is not None
    _cache_chat_snapshot(chat_id, cache_data)
    return data


@with_session
async def get_chat_by_id(
    chat_id: int, session: AsyncSession | None = None
) -> ChatData | None:
    assert session is not None

    chat_data = await session.get(ChatData, chat_id)
    if chat_data is None:
        return None
    return chat_data


async def get_chat_config(chat: int | ChatData | Chat) -> ChatConfig:
    if isinstance(chat, ChatData):
        config = chat.chat_config
        _l1_set_chat_config(chat.id, config)
        await memttlcache.set(
            f"{_CHAT_CONFIG_CACHE_PREFIX}{chat.id}", config, _CHAT_CONFIG_CACHE_TTL
        )
        return config

    chat_id: int
    if isinstance(chat, Chat):
        if chat.id is None:
            raise ValueError("chat.id must not be None")
        chat_id = chat.id
    elif isinstance(chat, int):
        chat_id = chat
    else:
        raise TypeError("chat must be int, ChatData or Chat")

    l1_cached = _l1_get_chat_config(chat_id)
    if l1_cached is not None:
        return l1_cached

    cached = await memttlcache.get(f"{_CHAT_CONFIG_CACHE_PREFIX}{chat_id}")
    if cached is not None:
        _l1_set_chat_config(chat_id, cached)
        return _clone_chat_config(cached)

    chat_data: ChatData | None = None
    if isinstance(chat, Chat):
        chat_data = await upsert_chat(chat)
    else:
        chat_data = await get_chat_by_id(chat_id)

    if chat_data is None:
        raise ValueError("Chat not found")

    config = chat_data.chat_config
    _l1_set_chat_config(chat_id, config)
    await memttlcache.set(
        f"{_CHAT_CONFIG_CACHE_PREFIX}{chat_id}", config, _CHAT_CONFIG_CACHE_TTL
    )
    return config


@with_tx
async def update_chat_config(
    chat: int | ChatData | Chat, config: ChatConfig, session: AsyncSession | None = None
) -> ChatConfig:
    assert session is not None

    chat_id = 0
    if isinstance(chat, ChatData):
        chat_id = chat.id
    elif isinstance(chat, Chat):
        if chat.id is None:
            raise ValueError("chat.id must not be None")
        chat_id = chat.id
    elif isinstance(chat, int):
        chat_id = chat
    else:
        raise TypeError("chat must be int, ChatData or Chat")

    chat_data = await session.get(ChatData, chat_id)
    if chat_data is None:
        if isinstance(chat, Chat):
            chat_data = ChatData(
                id=chat_id,
                title=chat.title,
                username=chat.username,
            )
            session.add(chat_data)
            await session.flush()
        else:
            raise ValueError(f"Chat with id {chat_id} not found")
    chat_data.chat_config = config

    # 立即更新缓存，使新配置对后续请求即时生效
    _l1_set_chat_config(chat_id, config)
    await memttlcache.set(
        f"{_CHAT_CONFIG_CACHE_PREFIX}{chat_id}", config, _CHAT_CONFIG_CACHE_TTL
    )

    return chat_data.chat_config


@with_tx
async def update_chat_config_fields(
    chat: int | ChatData | Chat,
    fields: dict[str, object],
    session: AsyncSession | None = None,
) -> ChatConfig:
    """Atomically update selected config fields from the latest database row."""
    assert session is not None

    if isinstance(chat, ChatData):
        chat_id = chat.id
    elif isinstance(chat, Chat):
        if chat.id is None:
            raise ValueError("chat.id must not be None")
        chat_id = chat.id
    elif isinstance(chat, int):
        chat_id = chat
    else:
        raise TypeError("chat must be int, ChatData or Chat")

    chat_data = await session.get(ChatData, chat_id)
    if chat_data is None:
        if isinstance(chat, Chat):
            chat_data = ChatData(id=chat_id, title=chat.title, username=chat.username)
            session.add(chat_data)
            await session.flush()
        else:
            raise ValueError(f"Chat with id {chat_id} not found")

    config = chat_data.chat_config
    for name, value in fields.items():
        if not hasattr(config, name):
            raise ValueError(f"Unknown chat config field: {name}")
        setattr(config, name, value)
    chat_data.chat_config = config
    _l1_set_chat_config(chat_id, config)
    await memttlcache.set(
        f"{_CHAT_CONFIG_CACHE_PREFIX}{chat_id}", config, _CHAT_CONFIG_CACHE_TTL
    )
    return config


@with_session
async def get_chats_page(
    page: int = 1,
    size: int = pagination.DEFAULT_PAGE_SIZE,
    query: str = "",
    session: AsyncSession | None = None,
) -> pagination.Page[ChatData]:
    """List groups for the developer panel, newest first."""
    assert session is not None

    page, size = pagination.normalize_page(page, size)
    conditions = []
    query = query.strip()
    if query:
        wanted_id = pagination.parse_id_query(query)
        if wanted_id is not None:
            conditions.append(ChatData.id == wanted_id)
        else:
            conditions.append(
                sqlalchemy.or_(
                    pagination.text_match(ChatData.title, query),
                    pagination.text_match(ChatData.username, query),
                )
            )

    total_stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(ChatData)
    if conditions:
        total_stmt = total_stmt.where(*conditions)
    total = (await session.execute(total_stmt)).scalar() or 0

    stmt = sqlalchemy.select(ChatData)
    if conditions:
        stmt = stmt.where(*conditions)
    stmt = (
        stmt.order_by(ChatData.created_at.desc(), ChatData.id.desc())
        .offset(pagination.offset_for(page, size))
        .limit(size)
    )
    items = (await session.execute(stmt)).scalars().all()
    return pagination.Page(items=items, total=total, page=page, size=size)


@with_session
async def count_chat_members(chat_id: int, session: AsyncSession | None = None) -> int:
    """Count members the bot knows about, which is what the panel can act on.

    This is the association count, not Telegram's member count: the two differ
    until /syncmembers runs.
    """
    assert session is not None

    stmt = (
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(UserChatAssociation)
        .where(UserChatAssociation.chat_id == chat_id)
    )
    return (await session.execute(stmt)).scalar() or 0


@with_session
async def count_chat_members_many(
    chat_ids: Sequence[int], session: AsyncSession | None = None
) -> dict[int, int]:
    """Count members for several chats in one query, for the panel's list view.

    A page of groups would otherwise cost one count query per row, which on a
    large association table is the slowest part of opening the list.
    """
    assert session is not None
    if not chat_ids:
        return {}

    stmt = (
        sqlalchemy.select(UserChatAssociation.chat_id, sqlalchemy.func.count())
        .where(UserChatAssociation.chat_id.in_(chat_ids))
        .group_by(UserChatAssociation.chat_id)
    )
    counted = {chat_id: total for chat_id, total in (await session.execute(stmt))}
    return {chat_id: counted.get(chat_id, 0) for chat_id in chat_ids}


@with_session
async def count_chat_active_real_members(
    chat_id: int,
    days: int = 14,
    session: AsyncSession | None = None,
) -> int:
    """Count real non-bot members of `chat_id` active within the last `days`."""
    assert session is not None
    since = datetime.now(UTC) - timedelta(days=max(1, int(days)))
    stmt = (
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(UserChatAssociation)
        .join(UserData, UserData.id == UserChatAssociation.user_id)
        .where(
            UserChatAssociation.chat_id == chat_id,
            UserData.id > 0,
            UserData.is_real_user.is_(True),
            UserData.is_bot.is_(False),
            sqlalchemy.or_(
                UserChatAssociation.updated_at >= since,
                UserData.updated_at >= since,
            ),
        )
    )
    return int((await session.execute(stmt)).scalar() or 0)


@with_tx
async def set_chat_blocked(
    chat_id: int, value: bool, session: AsyncSession | None = None
) -> None:
    assert session is not None

    chat_data = await session.get(ChatData, chat_id)
    if chat_data is None:
        raise ValueError(f"Chat with id {chat_id} not found")
    chat_data.is_blocked = value
    _upsert_chat_cache.pop(chat_id, None)


@with_tx
async def delete_chat(chat_id: int, session: AsyncSession | None = None) -> bool:
    """Remove a group and its cascaded rows. Returns False when absent."""
    assert session is not None

    chat_data = await session.get(ChatData, chat_id)
    if chat_data is None:
        return False
    # The user_chat_association join rows reference chat_data with a RESTRICT
    # constraint in the database, and the members relationship is noload, so
    # clear them explicitly before deleting the chat row.
    await session.execute(
        sqlalchemy.delete(UserChatAssociation).where(
            UserChatAssociation.chat_id == chat_id
        )
    )
    await session.delete(chat_data)
    _upsert_chat_cache.pop(chat_id, None)
    _chat_config_l1.pop(chat_id, None)
    await memttlcache.delete(f"{_CHAT_CONFIG_CACHE_PREFIX}{chat_id}")
    return True
