from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from kmua import gift
from kmua.database.db import with_session, with_tx
from kmua.database.models import Gift, UserData
from kmua.database.user import user_config_lock


@with_tx
async def add_gift_to_user(
    owner_id: int,
    gift_id: gift.GiftID | str,
    rarity: int = 1,
    *,
    source: str = "shop",
    from_user_id: int | None = None,
    session: AsyncSession | None = None,
) -> Gift:
    assert session is not None, "Session must be provided"
    gift_entry = Gift(
        owner_id=owner_id,
        gift_id=str(gift_id),
        sent_to_bot=False,
        rarity=rarity,
        source=source,
        from_user_id=from_user_id,
    )
    session.add(gift_entry)
    await session.flush()
    return gift_entry


@with_session
async def get_user_gifts(
    owner_id: int,
    sent: bool = False,
    offset: int = 0,
    limit: int = 5,
    session: AsyncSession | None = None,
) -> list[Gift]:
    assert session is not None, "Session must be provided"
    order_col = Gift.sent_at.desc().nulls_last() if sent else Gift.created_at.desc()
    result = await session.execute(
        sa.select(Gift)
        .where(Gift.owner_id == owner_id)
        .where(Gift.sent_to_bot == sent)
        .order_by(order_col, Gift.id.desc())
        .offset(max(0, offset))
        .limit(limit)
    )
    return list(result.scalars().all())


@with_session
async def get_all_user_gifts(
    owner_id: int,
    sent: bool = False,
    session: AsyncSession | None = None,
) -> list[Gift]:
    """Fetch all bag (or sent) gifts for `owner_id`, ordered oldest-first."""
    assert session is not None, "Session must be provided"
    result = await session.execute(
        sa.select(Gift)
        .where(Gift.owner_id == owner_id)
        .where(Gift.sent_to_bot == sent)
        .order_by(Gift.created_at.asc(), Gift.id.asc())
    )
    return list(result.scalars().all())


@with_tx
async def mark_gift_as_sent(
    gift_db_id: int,
    *,
    sent_at: datetime | None = None,
    session: AsyncSession | None = None,
) -> None:
    assert session is not None, "Session must be provided"
    stmt = (
        sa.update(Gift)
        .where(Gift.id == gift_db_id)
        .values(sent_to_bot=True, sent_at=sent_at or datetime.now(UTC))
    )
    await session.execute(stmt)


@with_tx
async def _buy_gift_for_user_tx(
    owner_id: int,
    gift_id: gift.GiftID,
    rarity: int = 1,
    *,
    price_override: int | None = None,
    session: AsyncSession | None = None,
) -> Gift:
    assert session is not None, "Session must be provided"
    item = gift.get_gift_by_id(gift_id)
    if not item.purchasable:
        raise ValueError("Gift is not purchasable")
    cost = item.price if price_override is None else max(0, int(price_override))
    user_data = await session.get(UserData, owner_id, with_for_update=True)
    if user_data is None:
        raise ValueError("User not found")
    config = user_data.user_config
    if config.coins < cost:
        raise ValueError("Not enough coins to buy gift")
    config.coins = max(-144 * 16, config.coins - cost)
    user_data.user_config = config
    return await add_gift_to_user(
        owner_id, gift_id, rarity, source="shop", session=session
    )


async def buy_gift_for_user(
    owner_id: int,
    gift_id: gift.GiftID,
    rarity: int = 1,
    *,
    price_override: int | None = None,
    session: AsyncSession | None = None,
) -> Gift:
    if session is not None:
        return await _buy_gift_for_user_tx(
            owner_id,
            gift_id,
            rarity,
            price_override=price_override,
            session=session,
        )
    async with user_config_lock(owner_id):
        return await _buy_gift_for_user_tx(
            owner_id, gift_id, rarity, price_override=price_override
        )


@with_tx
async def consume_and_mint_gift(
    owner_id: int,
    consume_ids: list[int],
    new_gift_id: gift.GiftID,
    new_rarity: int,
    *,
    source: str = "craft",
    session: AsyncSession | None = None,
) -> Gift:
    """Atomically delete `consume_ids` owned by `owner_id` (unsent) and mint one new gift."""
    assert session is not None, "Session must be provided"
    if not consume_ids:
        raise ValueError("No gifts selected to craft")
    unique_ids = list(dict.fromkeys(consume_ids))
    delete_result = await session.execute(
        sa.delete(Gift).where(
            Gift.id.in_(unique_ids),
            Gift.owner_id == owner_id,
            Gift.sent_to_bot.is_(False),
        )
    )
    if (delete_result.rowcount or 0) != len(unique_ids):
        raise ValueError("Required gifts are missing or already used")
    await session.flush()
    return await add_gift_to_user(
        owner_id, new_gift_id, new_rarity, source=source, session=session
    )


@with_tx
async def _transfer_gift_owner_tx(
    gift_db_id: int,
    from_user_id: int,
    to_user_id: int,
    *,
    bonus_per_rarity: int = 0,
    session: AsyncSession | None = None,
) -> tuple[Gift, int, bool]:
    assert session is not None, "Session must be provided"
    if from_user_id == to_user_id:
        raise ValueError("Cannot transfer a gift to yourself")
    first_id, second_id = sorted((from_user_id, to_user_id))
    first_u = await session.get(UserData, first_id, with_for_update=True)
    second_u = await session.get(UserData, second_id, with_for_update=True)
    sender = first_u if from_user_id == first_id else second_u
    target = second_u if to_user_id == second_id else first_u
    if sender is None:
        raise ValueError("User not found")
    if target is None:
        raise ValueError("Recipient user not found")
    gift_entry = await session.get(Gift, gift_db_id)
    if gift_entry is None:
        raise ValueError("Gift not found")
    if gift_entry.owner_id != from_user_id:
        raise ValueError("This is not your gift")
    if gift_entry.sent_to_bot:
        raise ValueError("Gift was already sent")

    already_transferred = bool(
        gift_entry.from_user_id is not None or gift_entry.source == "transfer"
    )
    rarity = int(gift_entry.rarity)

    update_result = await session.execute(
        sa.update(Gift)
        .where(
            Gift.id == gift_db_id,
            Gift.owner_id == from_user_id,
            Gift.sent_to_bot.is_(False),
        )
        .values(
            owner_id=to_user_id,
            from_user_id=from_user_id,
            source="transfer",
        )
    )
    if (update_result.rowcount or 0) != 1:
        raise ValueError("This is not your gift")

    bonus_each = 0
    if (
        bonus_per_rarity > 0
        and not already_transferred
        and sender.is_real_user
        and not sender.is_bot
        and sender.id > 0
        and target.is_real_user
        and not target.is_bot
        and target.id > 0
    ):
        bonus_each = bonus_per_rarity * rarity
        sender_cfg = sender.user_config
        sender_cfg.coins += bonus_each
        sender.user_config = sender_cfg
        target_cfg = target.user_config
        target_cfg.coins += bonus_each
        target.user_config = target_cfg

    await session.flush()
    await session.refresh(gift_entry)
    return gift_entry, bonus_each, already_transferred


async def transfer_gift_owner(
    gift_db_id: int,
    from_user_id: int,
    to_user_id: int,
    *,
    bonus_per_rarity: int = 0,
    session: AsyncSession | None = None,
) -> tuple[Gift, int, bool]:
    """Atomically transfer an unsent gift and optionally pay first-transfer coin bonus.

    Returns `(transferred_gift, bonus_coins_each, already_transferred)`.
    All mutations (conditional ownership UPDATE + coin payouts to both users)
    run in a single transaction so partial failures roll back completely.
    """
    if from_user_id == to_user_id:
        raise ValueError("Cannot transfer a gift to yourself")
    if session is not None:
        return await _transfer_gift_owner_tx(
            gift_db_id,
            from_user_id,
            to_user_id,
            bonus_per_rarity=bonus_per_rarity,
            session=session,
        )
    first_id, second_id = sorted((from_user_id, to_user_id))
    async with user_config_lock(first_id):
        async with user_config_lock(second_id):
            return await _transfer_gift_owner_tx(
                gift_db_id,
                from_user_id,
                to_user_id,
                bonus_per_rarity=bonus_per_rarity,
            )


@with_tx
async def _recycle_gift_for_user_tx(
    owner_id: int,
    gift_db_id: int,
    refund_coins: int,
    session: AsyncSession | None = None,
) -> tuple[Gift, int]:
    assert session is not None, "Session must be provided"
    user_data = await session.get(UserData, owner_id, with_for_update=True)
    if user_data is None:
        raise ValueError("User not found")
    gift_entry = await session.get(Gift, gift_db_id)
    if gift_entry is None:
        raise ValueError("Gift not found")
    if gift_entry.owner_id != owner_id:
        raise ValueError("This is not your gift")
    if gift_entry.sent_to_bot:
        raise ValueError("Gift was already sent")

    del_result = await session.execute(
        sa.delete(Gift).where(
            Gift.id == gift_db_id,
            Gift.owner_id == owner_id,
            Gift.sent_to_bot.is_(False),
        )
    )
    if (del_result.rowcount or 0) != 1:
        raise ValueError("Gift was already used or removed")

    refund = max(0, int(refund_coins))
    cfg = user_data.user_config
    # Preserve herbarium unlock & craft/hybrid milestone record before row deletion
    # so recycling a user's only copy never erases unlocked collection progress.
    gid_str = str(gift_entry.gift_id)
    prev_rarity = int(cfg.herbarium_unlocked.get(gid_str, 0) or 0)
    cfg.herbarium_unlocked[gid_str] = max(prev_rarity, int(gift_entry.rarity))
    if gift_entry.source == "craft" and (
        "first_craft" not in cfg.unlocked_milestones
        and "first_craft" not in cfg.claimed_milestones
    ):
        cfg.unlocked_milestones = [*cfg.unlocked_milestones, "first_craft"]
    elif gift_entry.source == "hybrid" and (
        "first_hybrid" not in cfg.unlocked_milestones
        and "first_hybrid" not in cfg.claimed_milestones
    ):
        cfg.unlocked_milestones = [*cfg.unlocked_milestones, "first_hybrid"]
    if refund > 0 and user_data.is_real_user and not user_data.is_bot and user_data.id > 0:
        cfg.coins += refund
    user_data.user_config = cfg
    await session.flush()
    return gift_entry, user_data.user_config.coins


async def recycle_gift_for_user(
    owner_id: int,
    gift_db_id: int,
    refund_coins: int,
    session: AsyncSession | None = None,
) -> tuple[Gift, int]:
    """Atomically delete one unsent gift owned by `owner_id` and credit `refund_coins`."""
    if session is not None:
        return await _recycle_gift_for_user_tx(
            owner_id, gift_db_id, refund_coins, session=session
        )
    async with user_config_lock(owner_id):
        return await _recycle_gift_for_user_tx(owner_id, gift_db_id, refund_coins)


@with_session
async def get_user_gift_sources(
    owner_id: int,
    session: AsyncSession | None = None,
) -> set[str]:
    """Return distinct Gift.source values ever obtained by `owner_id`."""
    assert session is not None, "Session must be provided"
    rows = (
        await session.execute(
            sa.select(sa.distinct(Gift.source)).where(Gift.owner_id == owner_id)
        )
    ).scalars().all()
    return {str(s) for s in rows if s}


@with_session
async def get_gift_by_db_id(
    gift_db_id: int,
    session: AsyncSession | None = None,
) -> Gift | None:
    assert session is not None, "Session must be provided"
    result = await session.execute(sa.select(Gift).where(Gift.id == gift_db_id))
    return result.scalar_one_or_none()


@with_session
async def count_user_gifts(
    owner_id: int,
    sent: bool = False,
    session: AsyncSession | None = None,
) -> int:
    assert session is not None, "Session must be provided"
    result = await session.execute(
        sa.select(sa.func.count(Gift.id))
        .where(Gift.owner_id == owner_id)
        .where(Gift.sent_to_bot == sent)
    )
    return int(result.scalar_one() or 0)


@with_session
async def get_user_herbarium_stats(
    owner_id: int,
    session: AsyncSession | None = None,
) -> dict[str, dict[str, int]]:
    """Aggregate per-gift_id collection stats: in_bag, sent_count, max_rarity."""
    assert session is not None, "Session must be provided"
    stmt = (
        sa.select(
            Gift.gift_id,
            sa.func.sum(sa.case((Gift.sent_to_bot.is_(False), 1), else_=0)).label(
                "in_bag"
            ),
            sa.func.sum(sa.case((Gift.sent_to_bot.is_(True), 1), else_=0)).label(
                "sent_count"
            ),
            sa.func.max(Gift.rarity).label("max_rarity"),
        )
        .where(Gift.owner_id == owner_id)
        .group_by(Gift.gift_id)
    )
    rows: list[Any] = list((await session.execute(stmt)).all())
    return {
        row.gift_id: {
            "in_bag": int(row.in_bag or 0),
            "sent_count": int(row.sent_count or 0),
            "max_rarity": int(row.max_rarity or 0),
        }
        for row in rows
    }
