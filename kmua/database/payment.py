"""Database operations for paid credit orders, verified payments, and sync cursors."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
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
# Credits purchase whose recipient or amount needs Owner confirmation before granting.
RECORD_STATUS_CREDITS_REVIEW = "credits_review"
RECORD_STATUS_PUBLISHING = "publishing"
RECORD_STATUS_IGNORED = "ignored"

CRYPTO_MATCH_GRACE_MINUTES = 15

_alloc_lock: asyncio.Lock | None = None
_alloc_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_order_alloc_lock() -> asyncio.Lock:
    global _alloc_lock, _alloc_lock_loop
    loop = asyncio.get_running_loop()
    if _alloc_lock is None or _alloc_lock_loop is not loop:
        _alloc_lock = asyncio.Lock()
        _alloc_lock_loop = loop
    return _alloc_lock


def _clip(value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    return value[:max_len] if len(value) > max_len else value


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _new_order_no() -> str:
    return f"KM{secrets.token_hex(5).upper()}"


def normalize_decimal_str(value: str | Decimal, places: int = 4) -> str:
    """Format a decimal value with fixed fractional precision."""
    quant = Decimal(10) ** (-places)
    return str(Decimal(str(value)).quantize(quant))


def exact_decimal_str(value: str | Decimal, places: int = 4) -> str | None:
    """Return fixed-precision string ONLY if `value` has no sub-precision remainder.

    Unlike `normalize_decimal_str`, this never rounds (e.g. `1.99015` returns
    `None` at `places=4` instead of rounding to `1.9902`).
    """
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    factor = Decimal(10) ** places
    scaled = dec * factor
    if scaled != scaled.to_integral_value():
        return None
    quant = Decimal(10) ** (-places)
    return str(dec.quantize(quant))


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
async def _create_payment_order_tx(
    *,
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
    ttl_minutes: int = 30,
    allocate_unique_suffix: bool = False,
    session: AsyncSession | None = None,
) -> PaymentOrder:
    assert session is not None
    now = _utc_now()
    expires_at = now + timedelta(minutes=ttl_minutes) if ttl_minutes > 0 else None

    amount_str = expected_amount
    if allocate_unique_suffix:
        try:
            raw_dec = Decimal(str(expected_amount))
        except InvalidOperation as e:
            raise ValueError(f"Invalid expected_amount: {expected_amount!r}") from e
        if not raw_dec.is_finite() or raw_dec < Decimal("0.01"):
            raise ValueError(f"expected_amount must be >= 0.01: {expected_amount!r}")
        base = raw_dec.quantize(Decimal("0.01"))
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            lock_key = f"payment_order_alloc:{provider}:{chain or ''}"
            await session.execute(
                sqlalchemy.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": lock_key},
            )
        # Reserve every amount that could still match in find_matching_pending_crypto_order
        # (both active PENDING orders and recently EXPIRED orders within the grace window).
        grace_cutoff = now - timedelta(minutes=CRYPTO_MATCH_GRACE_MINUTES)
        active_amounts = set(
            (
                await session.scalars(
                    sqlalchemy.select(PaymentOrder.expected_amount).where(
                        PaymentOrder.status.in_(
                            (ORDER_STATUS_PENDING, ORDER_STATUS_EXPIRED)
                        ),
                        PaymentOrder.provider == provider,
                        PaymentOrder.chain == chain,
                        sqlalchemy.or_(
                            PaymentOrder.expires_at.is_(None),
                            PaymentOrder.expires_at >= grace_cutoff,
                        ),
                    )
                )
            ).all()
        )
        chosen: str | None = None
        for _ in range(64):
            suffix = secrets.randbelow(999) + 1  # 0.0001 .. 0.0999
            candidate = str(
                (base + Decimal(suffix) / Decimal(10_000)).quantize(Decimal("0.0001"))
            )
            if candidate not in active_amounts:
                chosen = candidate
                break
        if chosen is None:
            for suffix in range(1, 1000):
                candidate = str(
                    (base + Decimal(suffix) / Decimal(10_000)).quantize(
                        Decimal("0.0001")
                    )
                )
                if candidate not in active_amounts:
                    chosen = candidate
                    break
        if chosen is None:
            raise RuntimeError(
                "No available unique amount suffix for pending crypto orders"
            )
        amount_str = chosen

    order = PaymentOrder(
        order_no=_new_order_no(),
        provider=provider,
        chain=chain,
        plan_id=_clip(plan_id, 32),
        credits=credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        currency=currency,
        expected_amount=_clip(amount_str, 32) or "0.00",
        pay_address=_clip(pay_address, 128),
        status=ORDER_STATUS_PENDING,
        expires_at=expires_at,
    )
    session.add(order)
    await session.flush()
    return order


async def create_payment_order(
    *,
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
    ttl_minutes: int = 30,
    allocate_unique_suffix: bool = False,
    session: AsyncSession | None = None,
) -> PaymentOrder:
    """Create a pending paid-credits checkout order, optionally allocating a unique 4-decimal crypto suffix."""
    kwargs = dict(
        provider=provider,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        currency=currency,
        expected_amount=expected_amount,
        chain=chain,
        plan_id=plan_id,
        credits=credits,
        pay_address=pay_address,
        ttl_minutes=ttl_minutes,
        allocate_unique_suffix=allocate_unique_suffix,
        session=session,
    )
    if allocate_unique_suffix and session is None:
        async with _get_order_alloc_lock():
            return await _create_payment_order_tx(**kwargs)
    return await _create_payment_order_tx(**kwargs)


@with_session
async def find_matching_pending_crypto_order(
    *,
    provider: str,
    chain: str,
    amount_str: str,
    grace_minutes: int = CRYPTO_MATCH_GRACE_MINUTES,
    session: AsyncSession | None = None,
) -> PaymentOrder | None:
    """Find an active (or recently expired within grace) pending crypto order by exact 4-decimal amount."""
    assert session is not None
    exact = exact_decimal_str(amount_str, places=4)
    if exact is None:
        return None
    cutoff = _utc_now() - timedelta(minutes=grace_minutes)
    status_priority = sqlalchemy.case(
        (PaymentOrder.status == ORDER_STATUS_PENDING, 0), else_=1
    )
    return await session.scalar(
        sqlalchemy.select(PaymentOrder)
        .where(
            PaymentOrder.provider == provider,
            PaymentOrder.chain == chain,
            PaymentOrder.expected_amount == exact,
            PaymentOrder.status.in_((ORDER_STATUS_PENDING, ORDER_STATUS_EXPIRED)),
            sqlalchemy.or_(
                PaymentOrder.expires_at.is_(None),
                PaymentOrder.expires_at >= cutoff,
            ),
        )
        .order_by(status_priority.asc(), PaymentOrder.id.desc())
        .limit(1)
    )


@with_session
async def find_recent_crypto_orders_near_amount(
    *,
    provider: str,
    chain: str,
    amount_str: str,
    tolerance: str = "0.10",
    lookback_hours: int = 24,
    session: AsyncSession | None = None,
) -> list[PaymentOrder]:
    """Find recent orders on this chain whose base price is within `tolerance` of `amount_str`.

    Used to spot buyers who paid the plan price without the unique suffix, a
    sub-precision amount, or after the grace window, so the transfer goes to
    Owner review instead of silently becoming a donation.
    """
    assert session is not None
    try:
        amount = Decimal(str(amount_str))
        tol = Decimal(tolerance)
    except InvalidOperation:
        return []
    cutoff = _utc_now() - timedelta(hours=lookback_hours)
    rows = (
        await session.scalars(
            sqlalchemy.select(PaymentOrder)
            .where(
                PaymentOrder.provider == provider,
                PaymentOrder.chain == chain,
                PaymentOrder.status.in_(
                    (ORDER_STATUS_PENDING, ORDER_STATUS_EXPIRED, ORDER_STATUS_CANCELLED)
                ),
                PaymentOrder.created_at >= cutoff,
            )
            .order_by(PaymentOrder.id.desc())
            .limit(200)
        )
    ).all()
    out: list[PaymentOrder] = []
    for row in rows:
        try:
            expected = Decimal(row.expected_amount)
        except InvalidOperation:
            continue
        if abs(expected - amount) <= tol:
            out.append(row)
    return out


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
        external_tx_id=_clip(external_tx_id, 160) or external_tx_id,
        chain=chain,
        purpose=PURPOSE_CREDITS,
        status=RECORD_STATUS_FULFILLED,
        currency=currency,
        amount=_clip(amount, 32) or "0.00",
        credits_granted=credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        source_id=_clip(source_id, 128),
        tx_url=_clip(tx_url, 256),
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
        return dup or record, False, 0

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
    status: str = RECORD_STATUS_UNCLAIMED,
    target_scope: str | None = None,
    target_id: int | None = None,
    payer_user_id: int | None = None,
    source_id: str | None = None,
    donor_name: str | None = None,
    donor_note: str | None = None,
    tx_url: str | None = None,
    raw_meta: dict[str, Any] | None = None,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord, bool]:
    """Store a verified credits purchase without granting credits yet.

    `status` is `unclaimed` (no recipient bound) or `credits_review` (recipient or
    amount needs Owner confirmation; a suggested target may be attached).
    """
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
        external_tx_id=_clip(external_tx_id, 160) or external_tx_id,
        chain=chain,
        purpose=PURPOSE_CREDITS,
        status=status,
        currency=currency,
        amount=_clip(amount, 32) or "0.00",
        credits_granted=credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        source_id=_clip(source_id, 128),
        donor_name=_clip(donor_name, 128),
        donor_note=_clip(donor_note, 256),
        tx_url=_clip(tx_url, 256),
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
        return dup or record, False
    return record, True


@with_tx
async def claim_unclaimed_credits_record(
    *,
    provider: str,
    external_tx_id: str,
    target_scope: str,
    target_id: int,
    payer_user_id: int,
    from_statuses: tuple[str, ...] = (RECORD_STATUS_UNCLAIMED,),
    order_no: str | None = None,
    session: AsyncSession | None = None,
) -> tuple[PaymentRecord | None, bool, int]:
    """Atomically move a credits record in `from_statuses` to fulfilled and grant credits.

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
    if record.purpose != PURPOSE_CREDITS or record.status not in from_statuses:
        return record, False, 0

    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record.id,
            PaymentRecord.status.in_(from_statuses),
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
    if order_no:
        await session.execute(
            sqlalchemy.update(PaymentOrder)
            .where(PaymentOrder.order_no == order_no)
            .values(status=ORDER_STATUS_FULFILLED, payment_record_id=record.id)
            .execution_options(synchronize_session=False)
        )
    await session.refresh(record)
    return record, True, new_balance


@with_tx
async def set_credits_record_claim(
    *,
    record_id: int,
    target_scope: str,
    target_id: int,
    payer_user_id: int,
    session: AsyncSession | None = None,
) -> PaymentRecord | None:
    """Attach a requested recipient to an unclaimed/reviewing record and move it to review.

    Does NOT grant credits: an Owner must approve via `claim_unclaimed_credits_record`.
    Only records without a recipient yet can be claimed, so a later request can
    never overwrite an earlier one. Returns the updated record, or None.
    """
    assert session is not None
    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record_id,
            PaymentRecord.purpose == PURPOSE_CREDITS,
            PaymentRecord.status.in_(
                (RECORD_STATUS_UNCLAIMED, RECORD_STATUS_CREDITS_REVIEW)
            ),
            PaymentRecord.target_id.is_(None),
        )
        .values(
            status=RECORD_STATUS_CREDITS_REVIEW,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
        )
        .execution_options(synchronize_session=False)
    )
    if int(result.rowcount or 0) != 1:  # type: ignore[attr-defined]
        return None
    return await session.get(PaymentRecord, record_id, populate_existing=True)


@with_tx
async def ignore_credits_review(
    record_id: int, session: AsyncSession | None = None
) -> bool:
    """Owner rejects a reviewing credits record (no credits granted)."""
    assert session is not None
    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record_id,
            PaymentRecord.purpose == PURPOSE_CREDITS,
            PaymentRecord.status.in_(
                (RECORD_STATUS_UNCLAIMED, RECORD_STATUS_CREDITS_REVIEW)
            ),
        )
        .values(status=RECORD_STATUS_IGNORED)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0) == 1  # type: ignore[attr-defined]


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
        external_tx_id=_clip(external_tx_id, 160) or external_tx_id,
        chain=chain,
        purpose=PURPOSE_DONATION,
        status=status,
        currency=currency,
        amount=_clip(amount, 32) or "0.00",
        credits_granted=0,
        payer_user_id=payer_user_id,
        source_id=_clip(source_id, 128),
        donor_name=_clip(donor_name, 128),
        donor_note=_clip(donor_note, 256),
        tx_url=_clip(tx_url, 256),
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
        return dup or record, False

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
async def claim_donation_for_publish(
    record_id: int, session: AsyncSession | None = None
) -> tuple[PaymentRecord | None, bool]:
    """Atomically claim a `pending_review` donation for channel publishing.

    Prevents concurrent owner clicks from double-posting and prevents approving
    a record that was already ignored or published.
    """
    assert session is not None
    record = await session.get(PaymentRecord, record_id)
    if record is None:
        return None, False
    if (
        record.purpose != PURPOSE_DONATION
        or record.status != RECORD_STATUS_PENDING_REVIEW
        or record.thanks_message_id is not None
    ):
        return record, False
    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record_id,
            PaymentRecord.status == RECORD_STATUS_PENDING_REVIEW,
            PaymentRecord.thanks_message_id.is_(None),
        )
        .values(status=RECORD_STATUS_PUBLISHING)
        .execution_options(synchronize_session=False)
    )
    claimed = int(result.rowcount or 0) == 1  # type: ignore[attr-defined]
    await session.refresh(record)
    return record, claimed


@with_tx
async def revert_donation_publish_to_review(
    record_id: int, session: AsyncSession | None = None
) -> bool:
    """Revert a `publishing` donation back to `pending_review` when sending fails."""
    assert session is not None
    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record_id,
            PaymentRecord.status == RECORD_STATUS_PUBLISHING,
            PaymentRecord.thanks_message_id.is_(None),
        )
        .values(status=RECORD_STATUS_PENDING_REVIEW)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0) == 1  # type: ignore[attr-defined]


@with_tx
async def recover_stale_publishing_donations(
    stale_minutes: int = 10,
    *,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> list[PaymentRecord]:
    """Revert `publishing` donations left orphaned by a crash back to `pending_review`."""
    assert session is not None
    cutoff = (now or _utc_now()) - timedelta(minutes=stale_minutes)
    rows = list(
        (
            await session.scalars(
                sqlalchemy.select(PaymentRecord).where(
                    PaymentRecord.purpose == PURPOSE_DONATION,
                    PaymentRecord.status == RECORD_STATUS_PUBLISHING,
                    PaymentRecord.thanks_message_id.is_(None),
                    PaymentRecord.updated_at <= cutoff,
                )
            )
        ).all()
    )
    for rec in rows:
        rec.status = RECORD_STATUS_PENDING_REVIEW
    if rows:
        await session.flush()
    return rows


@with_tx
async def ignore_donation_review(
    record_id: int, session: AsyncSession | None = None
) -> tuple[PaymentRecord | None, bool]:
    """Atomically mark a `pending_review` donation as `ignored`."""
    assert session is not None
    record = await session.get(PaymentRecord, record_id)
    if record is None:
        return None, False
    if (
        record.purpose != PURPOSE_DONATION
        or record.status != RECORD_STATUS_PENDING_REVIEW
        or record.thanks_message_id is not None
    ):
        return record, False
    result = await session.execute(
        sqlalchemy.update(PaymentRecord)
        .where(
            PaymentRecord.id == record_id,
            PaymentRecord.status == RECORD_STATUS_PENDING_REVIEW,
            PaymentRecord.thanks_message_id.is_(None),
        )
        .values(status=RECORD_STATUS_IGNORED)
        .execution_options(synchronize_session=False)
    )
    ignored = int(result.rowcount or 0) == 1  # type: ignore[attr-defined]
    await session.refresh(record)
    return record, ignored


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
    "CRYPTO_MATCH_GRACE_MINUTES",
    "ORDER_STATUS_CANCELLED",
    "ORDER_STATUS_EXPIRED",
    "ORDER_STATUS_FULFILLED",
    "ORDER_STATUS_PENDING",
    "PROVIDER_AFDIAN",
    "PROVIDER_EVM_USDC",
    "PROVIDER_TRC20_USDT",
    "PURPOSE_CREDITS",
    "PURPOSE_DONATION",
    "RECORD_STATUS_CREDITS_REVIEW",
    "RECORD_STATUS_FULFILLED",
    "RECORD_STATUS_IGNORED",
    "RECORD_STATUS_PENDING_REVIEW",
    "RECORD_STATUS_PUBLISHING",
    "RECORD_STATUS_UNCLAIMED",
    "cancel_payment_order",
    "claim_donation_for_publish",
    "claim_unclaimed_credits_record",
    "count_recent_donations_from_source",
    "create_payment_order",
    "exact_decimal_str",
    "expire_stale_payment_orders",
    "find_matching_pending_crypto_order",
    "find_recent_crypto_orders_near_amount",
    "fulfill_credits_payment",
    "get_payment_cursor",
    "get_payment_order_by_no",
    "get_payment_record_by_external",
    "get_payment_record_by_id",
    "ignore_credits_review",
    "ignore_donation_review",
    "mark_payment_record_praise_sent",
    "mark_payment_record_thanks",
    "normalize_decimal_str",
    "record_donation_payment",
    "record_unclaimed_credits_payment",
    "recover_stale_publishing_donations",
    "revert_donation_publish_to_review",
    "set_credits_record_claim",
    "set_payment_cursor",
    "update_payment_record_status",
]
