from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from .db import with_session, with_tx
from .models import UserData, UserMemory


@with_session
async def get_user_memory_row(
    user_id: int,
    session: AsyncSession | None = None,
) -> UserMemory | None:
    assert session is not None
    return await session.get(UserMemory, user_id)


@with_tx
async def upsert_user_memory(
    user_id: int,
    profile: dict[str, Any],
    *,
    turns_delta: int = 0,
    session: AsyncSession | None = None,
) -> UserMemory | None:
    """Persist `profile` for `user_id`. Returns None if `user_data` row doesn't exist."""
    assert session is not None
    row = await session.get(UserMemory, user_id)
    now = datetime.now(UTC)
    if row is None:
        user = await session.get(UserData, user_id)
        if user is None:
            return None
        row = UserMemory(
            user_id=user_id,
            profile=dict(profile),
            turn_count=max(0, int(turns_delta)),
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.profile = dict(profile)
        flag_modified(row, "profile")
        if turns_delta > 0:
            row.turn_count = int(row.turn_count or 0) + int(turns_delta)
        row.updated_at = now
    await session.flush()
    return row


@with_tx
async def touch_user_memory_row(
    user_id: int,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """Refresh `updated_at` so active users are not evicted by retention cleanup."""
    assert session is not None
    ts = now or datetime.now(UTC)
    result = await session.execute(
        sa.update(UserMemory)
        .where(UserMemory.user_id == user_id)
        .values(updated_at=ts)
    )
    return bool(result.rowcount)


@with_tx
async def delete_user_memory_row(
    user_id: int,
    session: AsyncSession | None = None,
) -> bool:
    assert session is not None
    result = await session.execute(
        sa.delete(UserMemory).where(UserMemory.user_id == user_id)
    )
    return bool(result.rowcount)


@with_tx
async def delete_user_memories_before(
    cutoff: datetime,
    session: AsyncSession | None = None,
) -> int:
    """Evict dormant user portraits whose `updated_at` is older than `cutoff`."""
    assert session is not None
    result = await session.execute(
        sa.delete(UserMemory).where(UserMemory.updated_at < cutoff)
    )
    return int(result.rowcount or 0)


__all__ = [
    "delete_user_memories_before",
    "delete_user_memory_row",
    "get_user_memory_row",
    "touch_user_memory_row",
    "upsert_user_memory",
]
