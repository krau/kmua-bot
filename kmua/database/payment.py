"""Database operations for paid credit orders, verified payments, and sync cursors."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_quota import adjust_credits
from .db import with_session, with_tx
from .models import PaymentOrder, PaymentRecord, PaymentSyncCursor

CREDIT_REASON_PAYMENT = "payment"

PURPOSE_CREDITS = "credits"
PURPOSE_DONATION = "donation"

PROVIDER_AFDIAN = "afdian"
PROVIDER_TRC20_USDT = "trc20_usdt"
PROVIDER_EVM_USDC = "evm_usdc"

ORDER_STATUS_PENDING = "pending"
ORDER_STATUS_FULFILLED = "fulfilled"
ORDER_STATUS_EXPIRED = "expired"
ORDER_STATUS_CANCELLED = "cancelled"

RECORD_STATUS_FULFILLED = "fulfilled"
RECORD_STATUS_UNCLAIMED = "unclaimed"
RECORD_STATUS_PENDING_REVIEW = "pending_review"
RECORD_STATUS_IGNORED = "ignored"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _new_order_no() -> str:
    return f"KM{secrets.token_hex(5).upper()}"


def normalize_decimal_str(value: str | Decimal, places: int = 4) -> str:
    """Format a decimal value with fixed fractional precision for exact matching."""
    quant = Decimal(10) ** (-places)
    return str(Decimal(str(value)).quantize(quant))


@with_session
async def get_payment_cursor(
    cursor_key: str, session: AsyncSession | None = None
) -> str | None:
    assert session is not None
    row = await session.get(PaymentSyncCursor, cursor_key)
    return row.cursor_value if row is not None else None


@with_tx
async def set_payment_cursor(
    cursor_key: str, cursor_value: str, session: AsyncSession | None = None
) -> None:
    assert session is not None
    row = await session.get(PaymentSyncCursor, cursor_key)
    if row is None:
        session.add(
            PaymentSyncCursor(cursor_key=cursor_key, cursor_value=cursor_value)
        )
    else:
        row.cursor_value = cursor_value


@with_session
async def get_payment_order_by_no(
    order_no: str, session: AsyncSession | None = None
) -> PaymentOrder | None:
    assert session is not None
    return await session.scalar(
        sqlalchemy.select(PaymentOrder).where(PaymentOrder.order_no == order_no)
    )


@with_session
async def get_payment_record_by_id(
    record_id: int, session: AsyncSession | None = None
) -> PaymentRecord | None:
    assert session is not None
    return await session.get(PaymentRecord, record_id)


@with_session
async def get_payment_record_by_external(
    provider: str, external_tx_id: str, session: AsyncSession | None = None
) -> PaymentRecord | None:
    assert session is not None
    return await session.scalar(
        sqlalchemy.select(PaymentRecord).where(
            PaymentRecord.provider == provider,
            PaymentRecord.external_tx_id == external_tx_id,
        )
    )


@with_tx
async def expire_stale_payment_orders(
    now: datetime | None = None, session: AsyncSession | None = None
) -> int:
    assert session is not None
    cutoff = now or _utc_now()
    result = await session.execute(
        sqlalchemy.update(PaymentOrder)
        .where(
            PaymentOrder.status == ORDER_STATUS_PENDING,
            PaymentOrder.expires_at.is_not(None),
            PaymentOrder.expires_at <= cutoff,
        )
        .values(status=ORDER_STATUS_EXPIRED)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


@with_tx
async def create_payment_order(
    *,
    purpose: str,
    provider: str,
    target_scope: str,
    target_id: int,
    payer_user_id: int,
    currency: str,
    expected_amount: str,
    chain: str | None = None,
    plan_id: str | None = None,
    credits: int = 0,
    pay_address: str | None = None,
    donor_name: str | None = None,
    donor_note: str | None = None,
    anonymous: bool = False,
    ttl_minutes: int = 30,
    allocate_unique_suffix: bool = False,
    session: AsyncSession | None = None,
) -> PaymentOrder:
    """Create a pending checkout or donation order, optionally allocating a unique 4-decimal crypto suffix."""
    assert session is not None
    now = _utc_now()
    expires_at = now + timedelta(minutes=ttl_minutes) if ttl_minutes > 0 else None

    amount_str = expected_amount
    if allocate_unique_suffix:
        base = Decimal(str(expected_amount)).quantize(Decimal("0.01"))
        active_amounts = set(
            (
                await session.scalars(
                    sqlalchemy.select(PaymentOrder.expected_amount).where(
                        PaymentOrder.status == ORDER_STATUS_PENDING,
                        PaymentOrder.provider == provider,
                        PaymentOrder.chain == chain,
                        sqlalchemy.or_(
                            PaymentOrder.expires_at.is_(None),
                            PaymentOrder.expires_at > now,
                        ),
                    )
                )
            ).all()
        )
        chosen: str | None = None
        for _ in range(64):
            suffix = secrets.randbelow(999) + 1  # 0.0001 .. 0.0999
            candidate = str((base + Decimal(suffix) / Decimal(10_000)).quantize(Decimal("0.0001")))
            if candidate not in active_amounts:
                chosen = candidate
                break
        if chosen is None:
            for suffix in range(1, 1000):
                candidate = str((base + Decimal(suffix) / Decimal(10_000)).quantize(Decimal("0.0001")))
                if candidate not in active_amounts:
                    chosen = candidate
                    break
        if chosen is None:
            raise RuntimeError("No available unique amount suffix for pending crypto orders")
        amount_str = chosen

    order = PaymentOrder(
        order_no=_new_order_no(),
        purpose=purpose,
        provider=provider,
        chain=chain,
        plan_id=plan_id,
        credits=credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        currency=currency,
        expected_amount=amount_str,
        pay_address=pay_address,
        donor_name=donor_name,
        donor_note=donor_note,
        anonymous=anonymous,
        status=ORDER_STATUS_PENDING,
        expires_at=expires_at,
    )
    session.add(order)
    await session.flush()
    return order


@with_session
async def find_matching_pending_crypto_order(
    *,
    provider: str,
    chain: str,
    amount_str: str,
    grace_minutes: int = 15,
    session: AsyncSession | None = None,
) -> PaymentOrder | None:
    """Find an active (or recently expired within grace) pending crypto order by exact 4-decimal amount."""
    assert session is not None
    normalized = normalize_decimal_str(amount_str, places=4)
    cutoff = _utc_now() - timedelta(minutes=grace_minutes)
    return await session.scalar(
        sqlalchemy.select(PaymentOrder)
        .where(
            PaymentOrder.provider == provider,
            PaymentOrder.chain == chain,
            PaymentOrder.expected_amount == normalized,
            PaymentOrder.status.in_((ORDER_STATUS_PENDING, ORDER_STATUS_EXPIRED)),
            sqlalchemy.or_(
                PaymentOrder.expires_at.is_(None),
                PaymentOrder.expires_at >= cutoff,
            ),
        )
        .order_by(PaymentOrder.id.desc())
        .limit(1)
    )


@with_tx
async def cancel_payment_order(
    order_no: str, payer_user_id: int, session: AsyncSession | None = None
) -> bool:
    assert session is not None
    result = await session.execute(
        sqlalchemy.update(PaymentOrder)
        .where(
            PaymentOrder.order_no == order_no,
            PaymentOrder.payer_user_id == payer_user_id,
            PaymentOrder.status == ORDER_STATUS_PENDING,
        )
        .values(status=ORDER_STATUS_CANCELLED)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0) == 1  # type: ignore[attr-defined]


@with_tx
async def fulfill_credits_payment(
    *,
    provider: str,
    external_tx_id: str,
    currency: str,
    amount: str,
    credits: int,
    target_scope: str,
    target_id: int,
    payer_user_id: int | None,
    chain: str | None = None,
    source_id: str | None = None,
    tx_url: str | None = None,
    order_no: str | None = None,
    raw_meta: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord, bool, int]:
    """Atomically record a verified credits payment and grant credits once.

    Returns `(record, created_new, new_balance)`. If `(provider, external_tx_id)`
    already exists, returns `(existing, False, 0)` without granting credits again.
    """
    assert session is not None
    existing = await session.scalar(
        sqlalchemy.select(PaymentRecord).where(
            PaymentRecord.provider == provider,
            PaymentRecord.external_tx_id == external_tx_id,
        )
    )
    if existing is not None:
        return existing, False, 0

    record = PaymentRecord(
        provider=provider,
        external_tx_id=external_tx_id,
        chain=chain,
        purpose=PURPOSE_CREDITS,
        status=RECORD_STATUS_FULFILLED,
        currency=currency,
        amount=amount,
        credits_granted=credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        source_id=source_id,
        tx_url=tx_url,
        raw_meta=raw_meta,
    )
    try:
        async with session.begin_nested():
            session.add(record)
            await session.flush()
    except IntegrityError:
        dup = await session.scalar(
            sqlalchemy.select(PaymentRecord).where(
                PaymentRecord.provider == provider,
                PaymentRecord.external_tx_id == external_tx_id,
            )
        )
        assert dup is not None
        return dup, False, 0

    new_balance = await adjust_credits(
        target_scope,
        target_id,
        credits,
        reason=CREDIT_REASON_PAYMENT,
        ref=f"{provider}:{external_tx_id}",
        session=session,
    )

    if order_no:
        await session.execute(
            sqlalchemy.update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no)
            .values(
                status=ORDER_STATUS_FULFILLED,
                payment_record_id=record.id,
            )
            .execution_options(synchronize_session=False)
        )

    return record, True, new_balance


@with_tx
async def record_unclaimed_credits_payment(
    *,
    provider: str,
    external_tx_id: str,
    currency: str,
    amount: str,
    credits: int,
    chain: str | None = None,
    source_id: str | None = None,
    donor_name: str | None = None,
    donor_note: str | None = None,
    tx_url: str | None = None,
    raw_meta: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord, bool]:
    """Store a verified credits purchase whose Telegram recipient is not yet bound."""
    assert session is not None
    existing = await session.scalar(
        sqlalchemy.select(PaymentRecord).where(
            PaymentRecord.provider == provider,
            PaymentRecord.external_tx_id == external_tx_id,
        )
    )
    if existing is not None:
        return existing, False

    record = PaymentRecord(
        provider=provider,
        external_tx_id=external_tx_id,
        chain=chain,
        purpose=PURPOSE_CREDITS,
        status=RECORD_STATUS_UNCLAIMED,
        currency=currency,
        amount=amount,
        credits_granted=credits,
        source_id=source_id,
        donor_name=donor_name,
        donor_note=donor_note,
        tx_url=tx_url,
        raw_meta=raw_meta,
    )
    try:
        async with session.begin_nested():
            session.add(record)
            await session.flush()
    except IntegrityError:
        dup = await session.scalar(
            sqlalchemy.select(PaymentRecord).where(
                PaymentRecord.provider == provider,
                PaymentRecord.external_tx_id == external_tx_id,
            )
        )
        assert dup is not None
        return dup, False
    return record, True


@with_tx
async def claim_unclaimed_credits_record(
    *,
    provider: str,
    external_tx_id: str,
    target_scope: str,
    target_id: int,
    payer_user_id: int,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord | None, bool, int]:
    """Atomically claim an `unclaimed` credits record and grant its credits.

    Returns `(record, claimed_now, new_balance)`.
    """
    assert session is not None
    record = await session.scalar(
        sqlalchemy.select(PaymentRecord).where(
            PaymentRecord.provider == provider,
            PaymentRecord.external_tx_id == external_tx_id,
        )
    )
    if record is None:
        return None, False, 0
    if record.purpose != PURPOSE_CREDITS or record.status != RECORD_STATUS_UNCLAIMED:
        return record, False, 0

    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record.id,
            PaymentRecord.status == RECORD_STATUS_UNCLAIMED,
        )
        .values(
            status=RECORD_STATUS_FULFILLED,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:  # type: ignore[attr-defined]
        await session.refresh(record)
        return record, False, 0

    new_balance = await adjust_credits(
        target_scope,
        target_id,
        record.credits_granted,
        reason=CREDIT_REASON_PAYMENT,
        ref=f"{provider}:{external_tx_id}",
        session=session,
    )
    await session.refresh(record)
    return record, True, new_balance


@with_tx
async def record_donation_payment(
    *,
    provider: str,
    external_tx_id: str,
    currency: str,
    amount: str,
    status: str = RECORD_STATUS_FULFILLED,
    chain: str | None = None,
    payer_user_id: int | None = None,
    source_id: str | None = None,
    donor_name: str | None = None,
    donor_note: str | None = None,
    tx_url: str | None = None,
    order_no: str | None = None,
    raw_meta: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord, bool]:
    """Idempotently record an uncompensated sponsorship/donation."""
    assert session is not None
    existing = await session.scalar(
        sqlalchemy.select(PaymentRecord).where(
            PaymentRecord.provider == provider,
            PaymentRecord.external_tx_id == external_tx_id,
        )
    )
    if existing is not None:
        return existing, False

    record = PaymentRecord(
        provider=provider,
        external_tx_id=external_tx_id,
        chain=chain,
        purpose=PURPOSE_DONATION,
        status=status,
        currency=currency,
        amount=amount,
        credits_granted=0,
        payer_user_id=payer_user_id,
        source_id=source_id,
        donor_name=donor_name,
        donor_note=donor_note,
        tx_url=tx_url,
        raw_meta=raw_meta,
    )
    try:
        async with session.begin_nested():
            session.add(record)
            await session.flush()
    except IntegrityError:
        dup = await session.scalar(
            sqlalchemy.select(PaymentRecord).where(
                PaymentRecord.provider == provider,
                PaymentRecord.external_tx_id == external_tx_id,
            )
        )
        assert dup is not None
        return dup, False

    if order_no:
        await session.execute(
            sqlalchemy.update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no)
            .values(
                status=ORDER_STATUS_FULFILLED,
                payment_record_id=record.id,
            )
            .execution_options(synchronize_session=False)
        )

    return record, True


@with_tx
async def mark_payment_record_thanks(
    record_id: int,
    thanks_message_id: int,
    *,
    status: str = RECORD_STATUS_FULFILLED,
    session: AsyncSession | None = None,
) -> None:
    assert session is not None
    await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(PaymentRecord.id == record_id)
        .values(thanks_message_id=thanks_message_id, status=status)
        .execution_options(synchronize_session=False)
    )


@with_tx
async def update_payment_record_status(
    record_id: int, status: str, session: AsyncSession | None = None
) -> None:
    assert session is not None
    await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(PaymentRecord.id == record_id)
        .values(status=status)
        .execution_options(synchronize_session=False)
    )


@with_tx
async def mark_payment_record_praise_sent(
    record_id: int, session: AsyncSession | None = None
) -> None:
    assert session is not None
    await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(PaymentRecord.id == record_id)
        .values(praise_sent=True)
        .execution_options(synchronize_session=False)
    )


@with_session
async def count_recent_donations_from_source(
    provider: str,
    source_id: str,
    window_seconds: int,
    session: AsyncSession | None = None,
) -> int:
    """Count recent donation records from `source_id` within `window_seconds`."""
    assert session is not None
    cutoff = _utc_now() - timedelta(seconds=window_seconds)
    cnt = await session.scalar(
        sqlalchemy.select(sqlalchemy.func.count(PaymentRecord.id)).where(
            PaymentRecord.provider == provider,
            PaymentRecord.purpose == PURPOSE_DONATION,
            PaymentRecord.source_id == source_id,
            PaymentRecord.created_at >= cutoff,
        )
    )
    return int(cnt or 0)


__all__ = [
    "CREDIT_REASON_PAYMENT",
    "ORDER_STATUS_CANCELLED",
    "ORDER_STATUS_EXPIRED",
    "ORDER_STATUS_FULFILLED",
    "ORDER_STATUS_PENDING",
    "PROVIDER_AFDIAN",
    "PROVIDER_EVM_USDC",
    "PROVIDER_TRC20_USDT",
    "PURPOSE_CREDITS",
    "PURPOSE_DONATION",
    "RECORD_STATUS_FULFILLED",
    "RECORD_STATUS_IGNORED",
    "RECORD_STATUS_PENDING_REVIEW",
    "RECORD_STATUS_UNCLAIMED",
    "cancel_payment_order",
    "claim_unclaimed_credits_record",
    "count_recent_donations_from_source",
    "create_payment_order",
    "expire_stale_payment_orders",
    "find_matching_pending_crypto_order",
    "fulfill_credits_payment",
    "get_payment_cursor",
    "get_payment_order_by_no",
    "get_payment_record_by_external",
    "get_payment_record_by_id",
    "mark_payment_record_praise_sent",
    "mark_payment_record_thanks",
    "normalize_decimal_str",
    "record_donation_payment",
    "record_unclaimed_credits_payment",
    "set_payment_cursor",
    "update_payment_record_status",
]
