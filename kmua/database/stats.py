"""Aggregate queries for the administrator statistics dashboard."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession

from kmua.config import runtime_config

from .affection import AffectionHistogram
from .db import with_session
from .models import Bottle, BottleReply, ChatData, Quote, UserChatAssociation, UserData

# Width of the "recent activity" window the dashboard shows.
RECENT_DAYS = 7

# Short TTL cache + singleflight lock so dashboard polls do not stampede
# multi-million-row tables.
_STATS_CACHE_TTL = 30.0
_stats_cache: tuple[float, dict[str, object]] | None = None
_stats_lock = asyncio.Lock()


async def get_panel_stats(session: AsyncSession | None = None) -> dict[str, object]:
    global _stats_cache
    if session is not None:
        return await _get_panel_stats_db(session=session)
    now = time.monotonic()
    if _stats_cache is not None and now - _stats_cache[0] < _STATS_CACHE_TTL:
        return _stats_cache[1]
    async with _stats_lock:
        now = time.monotonic()
        if _stats_cache is not None and now - _stats_cache[0] < _STATS_CACHE_TTL:
            return _stats_cache[1]
        result = await _get_panel_stats_db()
        _stats_cache = (time.monotonic(), result)
        return result


@with_session
async def _get_panel_stats_db(session: AsyncSession | None = None) -> dict[str, object]:
    """Return every counter the panel dashboard shows, in one session.

    When `affection_histogram` is populated (maintained by trigger on Postgres/
    SQLite), total users and user-structure breakdowns use the 350-row histogram
    plus tiny partial indexes instead of seq-scanning millions of `user_data`
    rows. When the histogram is empty (fresh DB without triggers), falls back
    to a single-pass aggregate over `user_data`.
    """
    assert session is not None
    since = datetime.now(UTC) - timedelta(days=RECENT_DAYS)

    histogram = await session.execute(
        sqlalchemy.select(
            sqlalchemy.func.count(AffectionHistogram.bucket),
            sqlalchemy.func.min(AffectionHistogram.bucket),
            sqlalchemy.func.max(AffectionHistogram.bucket),
            sqlalchemy.func.coalesce(sqlalchemy.func.sum(AffectionHistogram.cnt), 0),
        )
    )
    bucket_count, min_bucket, max_bucket, hist_users = histogram.one()
    hist_users = int(hist_users or 0)

    # Only PostgreSQL installs the trigger that keeps affection_histogram in sync
    # with user_data; SQLite/MySQL only build the histogram once when empty.
    if runtime_config.db_is_postgres and hist_users > 0:
        # Each predicate matches a dedicated tiny partial index on user_data.
        users = hist_users
        bots = int(
            (
                await session.execute(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(UserData)
                    .where(UserData.is_bot.is_(True))
                )
            ).scalar_one()
        )
        global_admins = int(
            (
                await session.execute(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(UserData)
                    .where(UserData.is_bot_global_admin.is_(True))
                )
            ).scalar_one()
        )
        married_users = int(
            (
                await session.execute(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(UserData)
                    .where(UserData.is_married.is_(True))
                )
            ).scalar_one()
        )
        not_real_users = int(
            (
                await session.execute(
                    sqlalchemy.select(sqlalchemy.func.count())
                    .select_from(UserData)
                    .where(UserData.is_real_user.is_(False))
                )
            ).scalar_one()
        )
        real_users = max(0, users - not_real_users)
    else:
        totals = await session.execute(
            sqlalchemy.select(
                sqlalchemy.func.count(UserData.id),
                sqlalchemy.func.count(UserData.id).filter(UserData.is_real_user),
                sqlalchemy.func.count(UserData.id).filter(UserData.is_bot),
                sqlalchemy.func.count(UserData.id).filter(UserData.is_bot_global_admin),
                sqlalchemy.func.count(UserData.id).filter(UserData.is_married),
            )
        )
        users, real_users, bots, global_admins, married_users = totals.one()

    async def count_all(model) -> int:
        result = await session.execute(
            sqlalchemy.select(sqlalchemy.func.count()).select_from(model)
        )
        return result.scalar_one()

    async def count_since(model, column) -> int:
        result = await session.execute(
            sqlalchemy.select(sqlalchemy.func.count())
            .select_from(model)
            .where(column >= since)
        )
        return result.scalar_one()

    chat_row = (
        await session.execute(
            sqlalchemy.select(
                sqlalchemy.func.count(ChatData.id),
                sqlalchemy.func.count(ChatData.id).filter(ChatData.created_at >= since),
            )
        )
    ).one()
    chats, recent_chats = int(chat_row[0] or 0), int(chat_row[1] or 0)

    bottle_row = (
        await session.execute(
            sqlalchemy.select(
                sqlalchemy.func.count(Bottle.id),
                sqlalchemy.func.coalesce(sqlalchemy.func.sum(Bottle.picks), 0),
                sqlalchemy.func.coalesce(sqlalchemy.func.sum(Bottle.reports), 0),
            )
        )
    ).one()
    bottles, picks, reports = (
        int(bottle_row[0] or 0),
        int(bottle_row[1] or 0),
        int(bottle_row[2] or 0),
    )

    quotes = await count_all(Quote)
    associations = await count_all(UserChatAssociation)

    recent_quotes = await count_since(Quote, Quote.created_at)
    recent_associations = await count_since(
        UserChatAssociation, UserChatAssociation.created_at
    )
    recent_bottles = await count_since(Bottle, Bottle.created_at)
    recent_replies = await count_since(BottleReply, BottleReply.created_at)

    return {
        "users": users,
        "chats": chats,
        "quotes": quotes,
        "associations": associations,
        "bottles": bottles,
        "affection": {
            "total_users": users,
            "bucket_count": bucket_count,
            "min_bucket": min_bucket,
            "max_bucket": max_bucket,
        },
        "dashboard": {
            "users": users,
            "user_structure": {
                "real_users": real_users,
                "bots": bots,
                "global_admins": global_admins,
                "married_users": married_users,
            },
            "recent": {
                "days": RECENT_DAYS,
                "chats": recent_chats,
                "quotes": recent_quotes,
                "associations": recent_associations,
                "bottles": recent_bottles,
                "bottle_replies": recent_replies,
            },
            "bottle_interactions": {
                "picks": picks,
                "reports": reports,
                "replies": recent_replies,
            },
        },
    }


__all__ = ["get_panel_stats"]
