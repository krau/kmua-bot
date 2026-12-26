import random
from collections.abc import Sequence

import sqlalchemy
import sqlalchemy.orm
from sqlalchemy.ext.asyncio import AsyncSession

from kmua.config import app_config, runtime_config
from kmua.database import pagination
from kmua.database.db import with_session, with_tx
from kmua.database.models import ChatData, Quote, UserChatAssociation, UserData


def _build_text_search_condition(query: str) -> sqlalchemy.ColumnElement[bool]:
    """
    根据数据库类型和配置构建文本搜索条件。

    对于 PostgreSQL:
    - 如果启用了 PGroonga (pg_pgroonga=true)，使用 &@~ 操作符进行全文搜索
    - 否则使用 pg_trgm 的 ilike

    对于其他数据库:
    - 使用标准的 ilike
    """
    if runtime_config.db_is_postgres and app_config.pg_pgroonga:
        # PGroonga 全文搜索操作符 &@~
        return Quote.text.op("&@~")(query)
    else:
        # 标准 ILIKE 查询（SQLite, MySQL, PostgreSQL with pg_trgm）
        return Quote.text.ilike(f"%{query}%")


@with_session
async def count_quotes(
    session: AsyncSession | None = None,
) -> int:
    assert session is not None

    stmt = sqlalchemy.select(sqlalchemy.func.count()).select_from(Quote)
    result = await session.execute(stmt)
    return result.scalar_one() or 0


@with_session
async def get_quote_by_link(
    link: str, session: AsyncSession | None = None
) -> Quote | None:
    assert session is not None

    return await session.get(Quote, link)


@with_tx
async def add_quote(
    chat: ChatData,
    user: UserData,
    qer: UserData,
    link: str,
    message_id: int,
    text: str | None = None,
    img: str | None = None,
    session: AsyncSession | None = None,
):
    assert session is not None

    if await session.get(Quote, link):
        return
    quote = Quote(
        chat_id=chat.id,
        user_id=user.id,
        message_id=message_id,
        link=link,
        qer_id=qer.id,
        text=text,
        img=img,
    )
    session.add(quote)


@with_session
async def get_chat_random_quote(
    chat_id: int, with_text: bool = False, session: AsyncSession | None = None
) -> Quote | None:
    assert session is not None

    conditions: list = [Quote.chat_id == chat_id]
    if with_text:
        conditions.append(Quote.text.is_not(None))

    total = (
        await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(Quote)
            .where(*conditions)
        )
    ).scalar_one()
    if total <= 0:
        return None

    offset = random.randrange(total)
    stmt = (
        sqlalchemy.select(Quote)
        .options(sqlalchemy.orm.selectinload(Quote.user))
        .where(*conditions)
        .offset(offset)
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


@with_tx
async def delete_quote(link: str, session: AsyncSession | None = None) -> None:
    assert session is not None

    quote = await session.get(Quote, link)
    await session.delete(quote)


@with_session
async def take_quotes_user_can_see(
    user_id: int,
    query: str = "",
    limit: int = 50,
    session: AsyncSession | None = None,
) -> Sequence[Quote]:
    assert session is not None

    conditions = [
        Quote.text.is_not(None),
        sqlalchemy.or_(
            Quote.chat_id.in_(
                sqlalchemy.select(UserChatAssociation.chat_id).where(
                    UserChatAssociation.user_id == user_id
                )
            ),
            Quote.user_id == user_id,
            Quote.qer_id == user_id,
        ),
    ]

    if query:
        conditions.append(_build_text_search_condition(query))

    stmt = (
        sqlalchemy.select(Quote)
        .options(sqlalchemy.orm.selectinload(Quote.user))
        .where(*conditions)
        .order_by(sqlalchemy.func.random())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return result.scalars().all()


@with_session
async def get_user_quote_count(
    user_id: int, session: AsyncSession | None = None
) -> int:
    assert session is not None

    stmt = sqlalchemy.select(sqlalchemy.func.count()).where(Quote.user_id == user_id)
    result = await session.execute(stmt)
    return result.scalar_one()


@with_session
async def get_user_quotes_page(
    user_id: int, page: int, page_size: int, session: AsyncSession | None = None
) -> Sequence[Quote]:
    assert session is not None

    stmt = (
        sqlalchemy.select(Quote)
        .where(Quote.user_id == user_id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await session.execute(stmt)
    return result.scalars().all()


@with_session
async def get_chat_quotes(
    chat_id: int,
    query: str = "",
    limit: int = 50,
    session: AsyncSession | None = None,
) -> Sequence[Quote]:
    assert session is not None

    conditions = [
        Quote.text.is_not(other=None),
        Quote.chat_id == chat_id,
    ]

    if query:
        conditions.append(_build_text_search_condition(query))

    stmt = (
        sqlalchemy.select(Quote)
        .options(sqlalchemy.orm.selectinload(Quote.user))
        .where(*conditions)
        .order_by(sqlalchemy.func.random())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return result.scalars().all()


@with_session
async def get_user_quotes_paged(
    user_id: int,
    page: int = 1,
    size: int = pagination.DEFAULT_PAGE_SIZE,
    session: AsyncSession | None = None,
) -> pagination.Page[Quote]:
    """Page through a user's quotes, newest first.

    `get_user_quotes_page` exists for the inline keyboard flow but returns no
    total and has no deterministic order, neither of which works for a pager.
    """
    assert session is not None

    page, size = pagination.normalize_page(page, size)
    total = (
        await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(Quote)
            .where(Quote.user_id == user_id)
        )
    ).scalar() or 0

    stmt = (
        sqlalchemy.select(Quote)
        .where(Quote.user_id == user_id)
        .order_by(Quote.created_at.desc(), Quote.link)
        .offset(pagination.offset_for(page, size))
        .limit(size)
    )
    items = (await session.execute(stmt)).scalars().all()
    return pagination.Page(items=items, total=total, page=page, size=size)


@with_session
async def get_chat_quotes_paged(
    chat_id: int,
    page: int = 1,
    size: int = pagination.DEFAULT_PAGE_SIZE,
    query: str = "",
    session: AsyncSession | None = None,
) -> pagination.Page[Quote]:
    """Page through a chat's quotes, newest first, with optional text search."""
    assert session is not None

    page, size = pagination.normalize_page(page, size)
    conditions: list[sqlalchemy.ColumnElement[bool]] = [Quote.chat_id == chat_id]
    query = query.strip()
    if query:
        conditions.append(_build_text_search_condition(query))

    total = (
        await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(Quote)
            .where(*conditions)
        )
    ).scalar() or 0

    stmt = (
        sqlalchemy.select(Quote)
        .options(sqlalchemy.orm.selectinload(Quote.user))
        .where(*conditions)
        .order_by(Quote.created_at.desc(), Quote.link)
        .offset(pagination.offset_for(page, size))
        .limit(size)
    )
    items = (await session.execute(stmt)).scalars().all()
    return pagination.Page(items=items, total=total, page=page, size=size)


@with_session
async def count_chat_quotes(chat_id: int, session: AsyncSession | None = None) -> int:
    assert session is not None

    stmt = (
        sqlalchemy.select(sqlalchemy.func.count())
        .select_from(Quote)
        .where(Quote.chat_id == chat_id)
    )
    return (await session.execute(stmt)).scalar() or 0


def _quote_text_char_length():
    """Return portable character-length SQL expression (char_length on MySQL)."""
    if runtime_config.db_is_mysql:
        return sqlalchemy.func.char_length(Quote.text)
    return sqlalchemy.func.length(Quote.text)


@with_session
async def get_chat_quote_quiz_candidates(
    chat_id: int,
    min_authors: int = 4,
    session: AsyncSession | None = None,
) -> tuple[Quote, list[UserData]] | None:
    """Pick a random text quote and 3 distractor human authors from `chat_id`.

    Returns `(quote, [author, distractor1, distractor2, distractor3])` or `None`
    if `chat_id` has fewer than `min_authors` distinct real-user quote authors.
    """
    assert session is not None
    text_len = _quote_text_char_length()

    author_ids = list(
        (
            await session.execute(
                sqlalchemy.select(sqlalchemy.distinct(Quote.user_id))
                .join(UserData, UserData.id == Quote.user_id)
                .where(
                    Quote.chat_id == chat_id,
                    Quote.text.is_not(None),
                    text_len >= 4,
                    text_len <= 220,
                    UserData.id > 0,
                    sqlalchemy.not_(UserData.is_bot),
                    UserData.is_real_user.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    if len(author_ids) < min_authors:
        return None

    chosen_author_id = random.choice(author_ids)
    quote_conditions = (
        Quote.chat_id == chat_id,
        Quote.user_id == chosen_author_id,
        Quote.text.is_not(None),
        text_len >= 4,
        text_len <= 220,
    )
    total = (
        await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(Quote)
            .where(*quote_conditions)
        )
    ).scalar_one()
    if total <= 0:
        return None

    offset = random.randrange(total)
    quote_stmt = (
        sqlalchemy.select(Quote)
        .options(sqlalchemy.orm.selectinload(Quote.user))
        .where(*quote_conditions)
        .offset(offset)
        .limit(1)
    )
    quote = (await session.execute(quote_stmt)).scalar_one_or_none()
    if quote is None or quote.user is None:
        return None

    other_ids = [uid for uid in author_ids if uid != chosen_author_id]
    distractor_ids = random.sample(other_ids, k=min_authors - 1)
    distractors = list(
        (
            await session.execute(
                sqlalchemy.select(UserData).where(UserData.id.in_(distractor_ids))
            )
        )
        .scalars()
        .all()
    )
    if len(distractors) < min_authors - 1:
        return None
    return quote, [quote.user, *distractors]


@with_session
async def get_user_quote_quiz_candidates(
    user_id: int,
    min_authors: int = 4,
    session: AsyncSession | None = None,
) -> tuple[Quote, list[UserData]] | None:
    """Pick a quote quiz question for `user_id` (DM play) from non-blocked shared groups.

    Prefers groups that meet `coin_group_min_members` so DM players in active
    groups are not randomly given a 0-coin small-group question.
    """
    assert session is not None

    chat_ids = list(
        (
            await session.execute(
                sqlalchemy.select(UserChatAssociation.chat_id)
                .join(ChatData, ChatData.id == UserChatAssociation.chat_id)
                .where(
                    UserChatAssociation.user_id == user_id,
                    ChatData.is_blocked.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    if not chat_ids:
        return None

    min_members = app_config.coin_group_min_members
    if min_members > 0:
        counts_rows = (
            await session.execute(
                sqlalchemy.select(
                    UserChatAssociation.chat_id,
                    sqlalchemy.func.count(UserChatAssociation.user_id),
                )
                .join(UserData, UserData.id == UserChatAssociation.user_id)
                .where(
                    UserChatAssociation.chat_id.in_(chat_ids),
                    UserData.id > 0,
                    sqlalchemy.not_(UserData.is_bot),
                    UserData.is_real_user.is_(True),
                )
                .group_by(UserChatAssociation.chat_id)
            )
        ).all()
        counts = {int(cid): int(cnt) for cid, cnt in counts_rows}
        eligible = [cid for cid in chat_ids if counts.get(cid, 0) >= min_members]
        small = [cid for cid in chat_ids if counts.get(cid, 0) < min_members]
        random.shuffle(eligible)
        random.shuffle(small)
        ordered_chat_ids = [*eligible, *small]
    else:
        ordered_chat_ids = list(chat_ids)
        random.shuffle(ordered_chat_ids)

    for cid in ordered_chat_ids:
        candidate = await get_chat_quote_quiz_candidates(
            cid, min_authors=min_authors, session=session
        )
        if candidate is not None:
            return candidate
    return None
