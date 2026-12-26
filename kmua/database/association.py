import random
from collections import OrderedDict
from collections.abc import AsyncGenerator, Sequence

import sqlalchemy
import sqlalchemy.dialects
import sqlalchemy.dialects.mysql
import sqlalchemy.dialects.postgresql
import sqlalchemy.dialects.sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from kmua import enums
from kmua.config import app_config, runtime_config

from .db import AsyncSessionFactory, with_session, with_tx
from .models import ChatData, UserChatAssociation, UserData
from .user import user_config_lock

_ASSOCIATION_CACHE_MAX = 100_000
_association_cache: OrderedDict[tuple[int, int], None] = OrderedDict()


def _remember_association(pair: tuple[int, int]) -> None:
    if pair in _association_cache:
        _association_cache.move_to_end(pair)
    elif len(_association_cache) >= _ASSOCIATION_CACHE_MAX:
        _association_cache.popitem(last=False)
    _association_cache[pair] = None


@with_session
async def count_associations(session: AsyncSession | None = None):
    assert session is not None
    stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(UserChatAssociation)
    result = await session.execute(stmt)
    return result.scalar() or 0


@with_session
async def count_chat_human_members(
    chat_id: int, session: AsyncSession | None = None
) -> int:
    """Count real, non-bot user accounts associated with `chat_id`."""
    assert session is not None
    stmt = (
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(UserChatAssociation)
        .join(UserData, UserData.id == UserChatAssociation.user_id)
        .where(
            UserChatAssociation.chat_id == chat_id,
            UserData.id > 0,
            sqlalchemy.not_(UserData.is_bot),
            UserData.is_real_user.is_(True),
        )
    )
    result = await session.execute(stmt)
    return int(result.scalar() or 0)


async def ensure_association_in_chat(chat_id: int, user_id: int) -> None:
    """Ensure a (user_id, chat_id) membership row exists without returning it.

    Hot-path helper for per-message middleware: cache hit performs zero DB
    work and opens no session or transaction.
    """
    cache_pair = (user_id, chat_id)
    if cache_pair in _association_cache:
        _association_cache.move_to_end(cache_pair)
        return
    await _ensure_association_tx(chat_id, user_id, cache_pair)


@with_tx
async def _ensure_association_tx(
    chat_id: int,
    user_id: int,
    cache_pair: tuple[int, int],
    session: AsyncSession | None = None,
) -> None:
    assert session is not None
    if runtime_config.db_is_postgres:
        stmt = (
            sqlalchemy.dialects.postgresql.insert(UserChatAssociation)
            .values(user_id=user_id, chat_id=chat_id, waifu_id=None)
            .on_conflict_do_nothing(index_elements=["user_id", "chat_id"])
        )
        await session.execute(stmt)
    elif runtime_config.db_is_mysql:
        stmt = (
            sqlalchemy.dialects.mysql.insert(UserChatAssociation)
            .values(user_id=user_id, chat_id=chat_id, waifu_id=None)
            .prefix_with("IGNORE")
        )
        await session.execute(stmt)
    elif runtime_config.db_is_sqlite:
        stmt = (
            sqlalchemy.dialects.sqlite.insert(UserChatAssociation)
            .values(user_id=user_id, chat_id=chat_id, waifu_id=None)
            .on_conflict_do_nothing(index_elements=["user_id", "chat_id"])
        )
        await session.execute(stmt)
    else:
        if await session.get(UserChatAssociation, cache_pair) is None:
            session.add(
                UserChatAssociation(user_id=user_id, chat_id=chat_id, waifu_id=None)
            )
    _remember_association(cache_pair)


async def add_association_in_chat(
    chat: ChatData,
    user: UserData,
    waifu: UserData | None = None,
    session: AsyncSession | None = None,
) -> UserChatAssociation | None:
    # Fast read-only path when association is known to exist.
    cache_pair = (user.id, chat.id)
    if cache_pair in _association_cache:
        _association_cache.move_to_end(cache_pair)
        if session is not None:
            return await session.get(UserChatAssociation, cache_pair)
        async with AsyncSessionFactory() as read_session:
            return await read_session.get(UserChatAssociation, cache_pair)

    return await _add_association_tx(chat, user, waifu, cache_pair, session=session)


@with_tx
async def _add_association_tx(
    chat: ChatData,
    user: UserData,
    waifu: UserData | None,
    cache_pair: tuple[int, int],
    session: AsyncSession | None = None,
) -> UserChatAssociation | None:
    assert session is not None

    if runtime_config.db_is_postgres:
        stmt = (
            sqlalchemy.dialects.postgresql.insert(UserChatAssociation)
            .values(
                user_id=user.id,
                chat_id=chat.id,
                waifu_id=waifu.id if waifu else None,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "chat_id"])
            .returning(UserChatAssociation)
        )
    elif runtime_config.db_is_mysql:
        stmt = (
            sqlalchemy.dialects.mysql.insert(UserChatAssociation)
            .values(
                user_id=user.id,
                chat_id=chat.id,
                waifu_id=waifu.id if waifu else None,
            )
            .prefix_with("IGNORE")
            .returning(UserChatAssociation)
        )
    elif runtime_config.db_is_sqlite:
        stmt = (
            sqlalchemy.dialects.sqlite.insert(UserChatAssociation)
            .values(
                user_id=user.id,
                chat_id=chat.id,
                waifu_id=waifu.id if waifu else None,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "chat_id"])
            .returning(UserChatAssociation)
        )
    else:
        if data := await session.get(UserChatAssociation, (user.id, chat.id)):
            _remember_association(cache_pair)
            return data
        member = UserChatAssociation(
            user_id=user.id,
            chat_id=chat.id,
            waifu_id=waifu.id if waifu else None,
        )
        session.add(member)
        _remember_association(cache_pair)
        return member

    result = await session.execute(stmt)
    association = result.scalars().first()
    _remember_association(cache_pair)
    if association is not None:
        return association
    return await session.get(UserChatAssociation, (user.id, chat.id))


@with_session
async def get_association(
    user_id: int, chat_id: int, session: AsyncSession | None = None
) -> UserChatAssociation | None:
    assert session is not None
    return await session.get(UserChatAssociation, (user_id, chat_id))


@with_tx
async def update_association(
    association: UserChatAssociation,
    session: AsyncSession | None = None,
):
    assert session is not None

    stmt = (
        sqlalchemy.update(UserChatAssociation)
        .where(
            UserChatAssociation.user_id == association.user_id,
            UserChatAssociation.chat_id == association.chat_id,
        )
        .values(
            waifu_id=association.waifu_id,
            is_bot_admin=association.is_bot_admin,
            promoted_by=association.promoted_by,
        )
    )
    await session.execute(stmt)


@with_tx
async def remove_association(
    user_id: int, chat_id: int, session: AsyncSession | None = None
) -> bool:
    assert session is not None
    stmt = (
        sqlalchemy.delete(UserChatAssociation)
        .where(
            UserChatAssociation.user_id == user_id,
            UserChatAssociation.chat_id == chat_id,
        )
        .returning(UserChatAssociation.user_id)
    )
    result = await session.execute(stmt)
    deleted = result.scalars().first()
    if deleted is not None:
        _association_cache.pop((user_id, chat_id), None)
        return True
    return False


@with_tx
async def remove_associations_and_unset_waifus_bulk(
    chat_id: int,
    user_ids: Sequence[int],
    session: AsyncSession | None = None,
) -> int:
    """Remove stale chat members and clear any waifu pointers to them in bulk."""
    assert session is not None
    ids = list(user_ids)
    if not ids:
        return 0
    removed = 0
    # Chunk to stay safely below SQLite's bind parameter limit (999).
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        del_result = await session.execute(
            sqlalchemy.delete(UserChatAssociation).where(
                UserChatAssociation.chat_id == chat_id,
                UserChatAssociation.user_id.in_(chunk),
            )
        )
        removed += int(getattr(del_result, "rowcount", 0) or 0)
        await session.execute(
            sqlalchemy.update(UserChatAssociation)
            .where(
                UserChatAssociation.chat_id == chat_id,
                UserChatAssociation.waifu_id.in_(chunk),
            )
            .values(waifu_id=None)
        )
        for uid in chunk:
            _association_cache.pop((uid, chat_id), None)
    return removed


@with_session
async def get_chat_waifu_graph_snapshot(
    chat_id: int, session: AsyncSession | None = None
) -> tuple[list[tuple[int, int]], list[UserData]]:
    """Load all waifu edges and participant UserData rows for a chat in 2 queries.

    Replaces the N+1 pattern that queried participants twice and ran two
    point queries per participant.
    """
    assert session is not None
    assoc_rows = (
        await session.execute(
            sqlalchemy.select(
                UserChatAssociation.user_id, UserChatAssociation.waifu_id
            ).where(
                UserChatAssociation.chat_id == chat_id,
                UserChatAssociation.waifu_id.is_not(None),
            )
        )
    ).all()
    if not assoc_rows:
        return [], []

    participant_ids: set[int] = set()
    assoc_waifu: dict[int, int] = {}
    for uid, wid in assoc_rows:
        participant_ids.add(uid)
        participant_ids.add(wid)
        assoc_waifu[uid] = wid

    users: list[UserData] = []
    participant_id_list = list(participant_ids)
    for start in range(0, len(participant_id_list), 500):
        chunk = participant_id_list[start : start + 500]
        users.extend(
            (
                await session.execute(
                    sqlalchemy.select(UserData).where(UserData.id.in_(chunk))
                )
            )
            .scalars()
            .all()
        )
    users_by_id = {u.id: u for u in users}

    # Include married waifus if any participant is married to someone outside assoc_rows.
    extra_married_ids = [
        u.married_waifu_id
        for u in users
        if u.married_waifu_id is not None and u.married_waifu_id not in users_by_id
    ]
    for start in range(0, len(extra_married_ids), 500):
        chunk = extra_married_ids[start : start + 500]
        extra_users = (
            await session.execute(
                sqlalchemy.select(UserData).where(UserData.id.in_(chunk))
            )
        ).scalars().all()
        for u in extra_users:
            users_by_id[u.id] = u

    edges: list[tuple[int, int]] = []
    for u in users:
        if u.married_waifu_id is not None and u.married_waifu_id in users_by_id:
            edges.append((u.id, u.married_waifu_id))
        elif u.id in assoc_waifu:
            edges.append((u.id, assoc_waifu[u.id]))

    return edges, users


@with_session
async def get_user_waifu_in_chat(
    user: UserData, chat: ChatData, session: AsyncSession | None = None
) -> tuple[UserData | None, bool]:
    """get user waifu in chat
    if user is married, return married waifu

    Returns:
        - UserData | None: waifu
        - bool: return is married waifu
    """
    assert session is not None

    if user.married_waifu_id is not None:
        waifu = await session.get(UserData, user.married_waifu_id)
        if waifu is not None:
            return waifu, True
    association = await get_association(user.id, chat.id, session)
    if association is None or association.waifu_id is None:
        return None, False
    waifu = await session.get(UserData, association.waifu_id)
    return waifu, False


@with_session
async def get_setted_waifu_in_chat(
    user: UserData, chat: ChatData, session: AsyncSession | None = None
) -> UserData | None:
    """get user setted waifu in chat"""
    assert session is not None

    association = await get_association(user.id, chat.id, session)
    if association is None or association.waifu_id is None:
        return None
    waifu = await session.get(UserData, association.waifu_id)
    return waifu


@with_session
async def is_setted_waifu_in_chat(
    user: UserData, chat: ChatData, session: AsyncSession | None = None
) -> bool:
    """check if user waifu is set in chat"""
    association = await get_association(user.id, chat.id, session)
    if association is None:
        return False
    return association.waifu_id is not None


@with_tx
async def set_user_waifu_in_chat(
    user: UserData, chat: ChatData, waifu: UserData, session: AsyncSession | None = None
) -> bool:
    association = await get_association(user.id, chat.id, session)
    if association is None:
        raise ValueError("Association not found")
    if association.waifu_id is not None:
        raise ValueError("Waifu already set")
    association.waifu_id = waifu.id
    return True


@with_tx
async def unset_user_waifu_in_chat(
    user: UserData, chat: ChatData, session: AsyncSession | None = None
) -> bool:
    association = await get_association(user.id, chat.id, session)
    if association is None:
        raise ValueError("Association not found")
    if association.waifu_id is None:
        raise ValueError("Waifu not set")
    association.waifu_id = None
    return True


@with_tx
async def unset_chat_waifus_by_waifu(
    chat: ChatData, waifu_id: int, session: AsyncSession | None = None
):
    assert session is not None

    stmt = (
        sqlalchemy.update(UserChatAssociation)
        .where(
            UserChatAssociation.chat_id == chat.id,
            UserChatAssociation.waifu_id == waifu_id,
        )
        .values(waifu_id=None)
    )
    await session.execute(stmt)


@with_session
async def take_waifu_for_user_in_chat(
    user: UserData, chat: ChatData, session: AsyncSession | None = None
) -> UserData | None:
    assert session is not None

    excluded_user_ids = [
        user.id,
        enums.ChatID.ANONYMOUS_ADMIN,
        enums.ChatID.SERVICE_CHAT,
        enums.ChatID.FAKE_CHANNEL,
    ]

    # Fast path for large supergroups (tens of thousands of members): sample a
    # random window from the chat's association index instead of joining every
    # member to user_data and sorting all of them by RANDOM().
    member_count = (
        await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(UserChatAssociation)
            .where(UserChatAssociation.chat_id == chat.id)
        )
    ).scalar_one()
    if member_count <= 0:
        return None

    if member_count > 64:
        window = 32
        max_offset = max(0, member_count - window)
        offset = random.randint(0, max_offset)
        candidate_ids = list(
            (
                await session.execute(
                    sqlalchemy.select(UserChatAssociation.user_id)
                    .where(UserChatAssociation.chat_id == chat.id)
                    .offset(offset)
                    .limit(window)
                )
            )
            .scalars()
            .all()
        )
        if candidate_ids:
            eligible = list(
                (
                    await session.execute(
                        sqlalchemy.select(UserData).where(
                            UserData.id.in_(candidate_ids),
                            sqlalchemy.not_(UserData.is_bot),
                            sqlalchemy.not_(UserData.is_married),
                            sqlalchemy.not_(UserData.id.in_(excluded_user_ids)),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if eligible:
                return random.choice(eligible)

    stmt = (
        sqlalchemy.select(UserData)
        .join(
            UserChatAssociation,
            (UserChatAssociation.user_id == UserData.id)
            & (UserChatAssociation.chat_id == chat.id),
        )
        .where(
            sqlalchemy.and_(
                sqlalchemy.not_(UserData.is_bot),
                sqlalchemy.not_(UserData.is_married),
                sqlalchemy.not_(UserData.id.in_(excluded_user_ids)),
            )
        )
        .order_by(sqlalchemy.func.random())
        .limit(1)
    )

    result = await session.execute(stmt)
    waifu = result.scalars().first()

    return waifu


def get_chat_user_participated_waifu(
    chat_id: int, batch_size: int = 100
) -> AsyncGenerator[UserData]:
    async def user_generator():
        async with AsyncSessionFactory() as session:
            offset = 0

            while True:
                users_with_waifu_stmt = (
                    sqlalchemy.select(UserData.id)
                    .join(
                        UserChatAssociation,
                        (UserChatAssociation.user_id == UserData.id)
                        & (UserChatAssociation.chat_id == chat_id),
                    )
                    .where(UserChatAssociation.waifu_id.isnot(None))
                )

                users_as_waifu_stmt = sqlalchemy.select(
                    UserChatAssociation.waifu_id
                ).where(
                    (UserChatAssociation.chat_id == chat_id)
                    & (UserChatAssociation.waifu_id.isnot(None))
                )

                union_stmt = sqlalchemy.union(
                    users_with_waifu_stmt, users_as_waifu_stmt
                ).subquery()

                stmt = (
                    sqlalchemy.select(UserData)
                    .where(UserData.id.in_(sqlalchemy.select(union_stmt.c.id)))
                    .offset(offset)
                    .limit(batch_size)
                )

                result = await session.execute(stmt)
                batch = result.scalars().all()

                if not batch:
                    break

                for user in batch:
                    yield user

                offset += batch_size

    return user_generator()


@with_session
async def count_chat_waifu_participants(
    chat_id: int, session: AsyncSession | None = None
) -> int:
    assert session is not None

    users_with_waifu_stmt = (
        sqlalchemy.select(UserData.id)
        .join(
            UserChatAssociation,
            (UserChatAssociation.user_id == UserData.id)
            & (UserChatAssociation.chat_id == chat_id),
        )
        .where(UserChatAssociation.waifu_id.isnot(None))
    )

    users_as_waifu_stmt = sqlalchemy.select(UserChatAssociation.waifu_id).where(
        (UserChatAssociation.chat_id == chat_id)
        & (UserChatAssociation.waifu_id.isnot(None))
    )

    stmt = sqlalchemy.union(users_with_waifu_stmt, users_as_waifu_stmt).subquery()

    count_stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(stmt)
    count_result = await session.execute(count_stmt)
    return count_result.scalar() or 0


@with_tx
async def cleanup_waifu_data(session: AsyncSession | None = None):
    assert session is not None

    stmt = (
        sqlalchemy.update(UserChatAssociation)
        .where(UserChatAssociation.waifu_id.isnot(None))
        .values(waifu_id=None)
    )
    await session.execute(stmt)


@with_session
async def get_chat_associations(
    chat_id: int, session: AsyncSession | None = None
) -> Sequence[UserChatAssociation]:
    assert session is not None

    stmt = sqlalchemy.select(UserChatAssociation).where(
        UserChatAssociation.chat_id == chat_id
    )
    result = await session.execute(stmt)
    return result.scalars().all()


@with_tx
async def _change_user_waifu_in_chat_tx(
    user_id: int,
    chat: ChatData,
    cost: int = app_config.cost_user_change_waifu_base,
    session: AsyncSession | None = None,
) -> UserData | None:
    assert session is not None

    user = await session.get(UserData, user_id, with_for_update=True)
    if user is None:
        raise ValueError("User not found")
    association = await get_association(user.id, chat.id, session)
    if association is None:
        raise ValueError("Association not found")
    config = user.user_config
    if cost > 0 and config.coins < cost:
        raise ValueError("Not enough coins")
    old_waifu_id = association.waifu_id
    association.waifu_id = None
    new_waifu = await take_waifu_for_user_in_chat(user, chat, session)
    if new_waifu is None:
        association.waifu_id = old_waifu_id
        return None
    if cost > 0:
        config.coins -= cost
        user.user_config = config
    association.waifu_id = new_waifu.id
    return new_waifu


async def change_user_waifu_in_chat(
    user_id: int,
    chat: ChatData,
    cost: int = app_config.cost_user_change_waifu_base,
    session: AsyncSession | None = None,
) -> UserData | None:
    if session is not None:
        return await _change_user_waifu_in_chat_tx(
            user_id, chat, cost=cost, session=session
        )
    async with user_config_lock(user_id):
        return await _change_user_waifu_in_chat_tx(user_id, chat, cost=cost)


@with_session
async def get_user_chats(
    user_id: int, session: AsyncSession | None = None
) -> Sequence[tuple[ChatData, bool]]:
    """Return the groups a user shares with the bot, plus their bot-admin flag.

    `is_bot_admin` here is the stored flag only. Group owners and admins with
    can_promote_members also count as managers, but confirming that needs a
    Telegram round trip - `common.can_user_manage_bot_in_chat` does it lazily and
    persists the result, so this flag catches up over time.
    """
    assert session is not None

    stmt = (
        sqlalchemy.select(ChatData, UserChatAssociation.is_bot_admin)
        .join(UserChatAssociation, UserChatAssociation.chat_id == ChatData.id)
        .where(UserChatAssociation.user_id == user_id)
        .order_by(ChatData.title)
    )
    result = await session.execute(stmt)
    return [(row[0], bool(row[1])) for row in result.all()]


@with_session
async def get_chat_bot_admins(
    chat_id: int, session: AsyncSession | None = None
) -> Sequence[tuple[UserData, int | None]]:
    """Return users flagged as bot admins in a chat, with who promoted them."""
    assert session is not None

    stmt = (
        sqlalchemy.select(UserData, UserChatAssociation.promoted_by)
        .join(UserChatAssociation, UserChatAssociation.user_id == UserData.id)
        .where(
            UserChatAssociation.chat_id == chat_id,
            UserChatAssociation.is_bot_admin.is_(True),
        )
        .order_by(UserData.full_name)
    )
    result = await session.execute(stmt)
    return [(row[0], row[1]) for row in result.all()]


@with_tx
async def set_association_bot_admin(
    user_id: int,
    chat_id: int,
    value: bool,
    promoted_by: int | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Toggle a user's bot-admin flag in a chat. Returns False when not a member.

    `promoted_by` is recorded on promotion and cleared on demotion; it is what
    stops a promoted admin from demoting whoever promoted them.
    """
    assert session is not None

    association = await session.get(UserChatAssociation, (user_id, chat_id))
    if association is None:
        return False
    association.is_bot_admin = value
    association.promoted_by = promoted_by if value else None
    return True
