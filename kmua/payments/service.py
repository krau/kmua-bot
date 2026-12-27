"""Core payment orchestration: paid credits fulfillment and sponsor thanks pipelines."""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua import database
from kmua.common.memory_store import memttlcache
from kmua.common.utils import spawn
from kmua.config import PaymentCreditPlan, app_config
from kmua.logger import logger

from . import afdian, agent_hooks, crypto
from .chains import (
    EVM_USDC_CHAINS,
    enabled_evm_chains,
    format_amount_display,
    mask_address,
)

_poll_lock: asyncio.Lock | None = None
_poll_lock_loop: asyncio.AbstractEventLoop | None = None
_last_afdian_poll_mono: float = 0.0

_CLAIM_USER_COOLDOWN_SECONDS = 10
_CLAIM_MISS_CACHE_SECONDS = 60
_AFDIAN_MAX_POLL_PAGES = 20
_AFDIAN_UNPAID_HOLD_SECONDS = 7200
# Paid amount may fall short of the configured price by at most this before review.
_AFDIAN_AMOUNT_TOLERANCE_CNY = Decimal("0.01")


def _get_poll_lock() -> asyncio.Lock:
    global _poll_lock, _poll_lock_loop
    loop = asyncio.get_running_loop()
    if _poll_lock is None or _poll_lock_loop is not loop:
        _poll_lock = asyncio.Lock()
        _poll_lock_loop = loop
    return _poll_lock


def _get_tg_client():
    from kmua.bot.client import client

    return client


def _positive_price(raw: str) -> bool:
    try:
        dec = Decimal(str(raw).strip())
        return dec.is_finite() and dec >= Decimal("0.01")
    except InvalidOperation:
        return False


def is_afdian_ready() -> bool:
    """True when Afdian payments are enabled AND API credentials are configured."""
    return bool(
        app_config.payment_enabled
        and app_config.payment_afdian_enabled
        and app_config.payment_afdian_user_id.strip()
        and app_config.payment_afdian_token.strip()
    )


def is_crypto_ready() -> bool:
    """True when crypto payments are enabled AND at least one receive address is configured."""
    return bool(
        app_config.payment_enabled
        and app_config.payment_crypto_enabled
        and (app_config.payment_trc20_address.strip() or enabled_evm_chains())
    )


def is_plan_afdian_ready(plan: PaymentCreditPlan) -> bool:
    """True when `plan` can be safely purchased & classified via Afdian."""
    has_binding = bool(plan.afdian_sku_id.strip() or plan.afdian_plan_id.strip())
    has_checkout = bool(
        plan.afdian_url.strip()
        or plan.afdian_plan_id.strip()
        or app_config.payment_afdian_profile_url.strip()
    )
    return bool(
        is_afdian_ready()
        and has_binding
        and has_checkout
        and _positive_price(plan.cny_price)
    )


def is_plan_crypto_ready(plan: PaymentCreditPlan) -> bool:
    """True when `plan` can be safely purchased via crypto (strictly positive USD price)."""
    return bool(is_crypto_ready() and _positive_price(plan.usd_price))


def available_credit_plans() -> list[PaymentCreditPlan]:
    """Return plans that have at least one ready checkout channel."""
    return [
        plan
        for plan in app_config.payment_credit_plans
        if is_plan_afdian_ready(plan) or is_plan_crypto_ready(plan)
    ]


def has_any_buy_channel() -> bool:
    return bool(available_credit_plans())


def has_any_donate_channel() -> bool:
    return bool(
        (is_afdian_ready() and app_config.payment_afdian_profile_url.strip())
        or is_crypto_ready()
    )


def get_credit_plan(plan_id: str) -> PaymentCreditPlan | None:
    for plan in app_config.payment_credit_plans:
        if plan.id == plan_id:
            return plan
    return None


@dataclass(frozen=True)
class ClaimResult:
    ok: bool
    message: str
    credits_granted: int = 0
    new_balance: int = 0
    pending_review: bool = False


@dataclass(frozen=True)
class ReviewResult:
    ok: bool
    finalized: bool
    message: str


def _format_plan_summary(matched_plans: tuple[tuple[str, int], ...]) -> str:
    if not matched_plans:
        return "AI 额度"
    parts = [
        f"{name}×{cnt}" if cnt > 1 else name
        for name, cnt in matched_plans
    ]
    return " + ".join(parts)


async def create_credits_order(
    *,
    plan_id: str,
    provider: str,
    payer_user_id: int,
    target_scope: str,
    target_id: int,
    chain: str | None = None,
) -> tuple[database.PaymentOrder, str | None]:
    """Create a pending paid-credits order and return `(order, checkout_url)`."""
    if not app_config.payment_enabled:
        raise ValueError("支付功能暂未开启")
    plan = get_credit_plan(plan_id)
    if plan is None:
        raise ValueError(f"Unknown credit plan: {plan_id}")

    if target_scope == database.SCOPE_CHAT:
        if target_id >= 0 or await database.get_chat_by_id(target_id) is None:
            raise ValueError("未找到目标群聊记录，无法为该群创建订单")
    elif target_scope != database.SCOPE_USER:
        raise ValueError(f"Unsupported target_scope: {target_scope}")

    if provider == database.PROVIDER_AFDIAN:
        if not is_afdian_ready():
            raise ValueError("爱发电支付未启用或凭证未配置完整")
        if not is_plan_afdian_ready(plan):
            raise ValueError("该档位未配置爱发电商品绑定、价格或支付链接")
        order = await database.create_payment_order(
            provider=database.PROVIDER_AFDIAN,
            plan_id=plan.id,
            credits=plan.credits,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
            currency="CNY",
            expected_amount=plan.cny_price,
            ttl_minutes=app_config.payment_order_ttl_minutes,
            allocate_unique_suffix=False,
        )
        return order, afdian.build_afdian_checkout_url(plan, order.order_no)

    if provider == database.PROVIDER_TRC20_USDT:
        addr = app_config.payment_trc20_address.strip()
        if not (is_crypto_ready() and addr):
            raise ValueError("USDT-TRC20 收款未配置")
        if not is_plan_crypto_ready(plan):
            raise ValueError("该档位未配置有效的美元价格，不支持加密货币支付")
        order = await database.create_payment_order(
            provider=database.PROVIDER_TRC20_USDT,
            chain="tron",
            plan_id=plan.id,
            credits=plan.credits,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
            currency="USDT",
            expected_amount=plan.usd_price,
            pay_address=addr,
            ttl_minutes=app_config.payment_order_ttl_minutes,
            allocate_unique_suffix=True,
        )
        return order, None

    if provider == database.PROVIDER_EVM_USDC:
        addr = app_config.payment_evm_address.strip()
        chain_key = (chain or "").strip().lower()
        enabled_keys = {c.key for c in enabled_evm_chains()}
        if not (is_crypto_ready() and addr and chain_key in enabled_keys):
            raise ValueError(f"不支持或未启用 USDC-{chain_key or 'EVM'}")
        if not is_plan_crypto_ready(plan):
            raise ValueError("该档位未配置有效的美元价格，不支持加密货币支付")
        order = await database.create_payment_order(
            provider=database.PROVIDER_EVM_USDC,
            chain=chain_key,
            plan_id=plan.id,
            credits=plan.credits,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
            currency="USDC",
            expected_amount=plan.usd_price,
            pay_address=addr,
            ttl_minutes=app_config.payment_order_ttl_minutes,
            allocate_unique_suffix=True,
        )
        return order, None

    raise ValueError(f"Unsupported provider: {provider}")


async def _notify_owners(
    text: str, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    client = _get_tg_client()
    for owner_id in app_config.owners:
        try:
            await client.send_message(
                owner_id,
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.debug(
                f"payments: failed to notify owner {owner_id}: {e.__class__.__name__}: {e}"
            )


async def _send_credits_receipt_and_praise(
    *,
    record: database.PaymentRecord,
    new_balance: int,
    plan_summary: str,
) -> None:
    """Deliver receipt + praise; never raises.

    Credits are already committed when this runs, so a failure here must not
    propagate into pollers (a retry would see `duplicate` and the receipt would
    be lost anyway) or into the caller's success response.
    """
    try:
        await _deliver_credits_receipt(
            record=record, new_balance=new_balance, plan_summary=plan_summary
        )
    except Exception as e:
        logger.warning(
            f"payments: receipt delivery failed for record {record.id}: "
            f"{e.__class__.__name__}: {e}"
        )


async def _deliver_credits_receipt(
    *,
    record: database.PaymentRecord,
    new_balance: int,
    plan_summary: str,
) -> None:
    """Deliver deterministic receipt first, then proactively send kmua's praise."""
    client = _get_tg_client()
    target_scope = record.target_scope or database.SCOPE_USER
    target_id = record.target_id or record.payer_user_id
    payer_user_id = record.payer_user_id or (
        target_id if target_scope == database.SCOPE_USER else None
    )

    target_chat_title: str | None = None
    if target_scope == database.SCOPE_CHAT and target_id is not None:
        db_chat = await database.get_chat_by_id(target_id)
        target_chat_title = db_chat.title if db_chat is not None else str(target_id)

    payer_name = "老板"
    if payer_user_id is not None:
        db_user = await database.get_user_by_id(payer_user_id)
        if db_user is not None and db_user.full_name:
            payer_name = db_user.full_name

    target_desc = (
        f"群聊 <b>{html.escape(target_chat_title or str(target_id))}</b> 共享额度池"
        if target_scope == database.SCOPE_CHAT
        else "个人 AI 额度账户"
    )
    pretty_amount = format_amount_display(record.amount)
    amount_display = (
        f"¥{pretty_amount}"
        if record.currency.upper() == "CNY"
        else f"{pretty_amount} {record.currency.upper()}"
    )
    receipt_lines = [
        f"✅ <b>额度已到账</b>（{html.escape(plan_summary)}）",
        f"• 到账额度：<code>+{record.credits_granted:,}</code> Credits",
        f"• 充值账户：{target_desc}",
        f"• 当前余额：<code>{new_balance:,}</code> Credits",
        f"• 实付金额：<code>{html.escape(amount_display)}</code>",
    ]
    if record.tx_url:
        receipt_lines.append(
            f'• 链上记录：<a href="{html.escape(record.tx_url, quote=True)}">查看交易</a>'
        )
    receipt_html = "\n".join(receipt_lines)

    if payer_user_id is not None:
        try:
            await client.send_message(
                payer_user_id,
                receipt_html,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.warning(
                f"payments: failed to DM receipt to user {payer_user_id}: "
                f"{e.__class__.__name__}: {e}"
            )

    if target_scope == database.SCOPE_CHAT and target_id is not None:
        try:
            group_notice = (
                f"✨ <b>{html.escape(payer_name)}</b> 为本群补充了 "
                f"<code>+{record.credits_granted:,}</code> Credits（{html.escape(plan_summary)}），"
                f"当前群余额 <code>{new_balance:,}</code> Credits！"
            )
            await client.send_message(
                target_id,
                group_notice,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.debug(
                f"payments: failed to post group receipt in {target_id}: "
                f"{e.__class__.__name__}: {e}"
            )

    if payer_user_id is not None and app_config.payment_purchase_praise_enabled:
        spawn(
            _deliver_purchase_praise(
                record_id=record.id,
                payer_user_id=payer_user_id,
                payer_name=payer_name,
                plan_summary=plan_summary,
                credits=record.credits_granted,
                provider=record.provider,
                chain=record.chain,
                target_scope=target_scope,
                target_id=target_id,
                target_chat_title=target_chat_title,
            ),
            name=f"payment-praise-{record.id}",
        )


async def _deliver_purchase_praise(
    *,
    record_id: int,
    payer_user_id: int,
    payer_name: str,
    plan_summary: str,
    credits: int,
    provider: str,
    chain: str | None,
    target_scope: str,
    target_id: int | None,
    target_chat_title: str | None,
) -> None:
    praise_text = await agent_hooks.generate_purchase_praise(
        payer_user_id=payer_user_id,
        payer_name=payer_name,
        plan_summary=plan_summary,
        credits=credits,
        provider=provider,
        chain=chain,
        target_scope=target_scope,
        target_chat_id=target_id if target_scope == database.SCOPE_CHAT else payer_user_id,
        target_chat_title=target_chat_title,
    )
    if not praise_text:
        return
    client = _get_tg_client()
    dest_chat_id = (
        target_id
        if (target_scope == database.SCOPE_CHAT and target_id is not None)
        else payer_user_id
    )
    try:
        await client.send_message(
            dest_chat_id,
            praise_text,
            parse_mode=ParseMode.DISABLED,
            disable_web_page_preview=True,
        )
        await database.mark_payment_record_praise_sent(record_id)
    except Exception as e:
        if dest_chat_id != payer_user_id:
            try:
                await client.send_message(
                    payer_user_id,
                    praise_text,
                    parse_mode=ParseMode.DISABLED,
                    disable_web_page_preview=True,
                )
                await database.mark_payment_record_praise_sent(record_id)
                return
            except Exception:
                pass
        logger.debug(
            f"payments: failed to deliver proactive praise for record {record_id}: "
            f"{e.__class__.__name__}: {e}"
        )


async def _post_sponsor_thanks_to_channel(
    record: database.PaymentRecord, html_text: str
) -> int | None:
    channel_spec = app_config.sponsor_thanks_channel.strip()
    if not channel_spec:
        logger.info(
            f"payments: sponsor_thanks_channel not configured; skipping channel post for record {record.id}"
        )
        return None
    is_int_channel = channel_spec.isdigit() or (
        channel_spec.startswith("-") and channel_spec[1:].isdigit()
    )
    target: int | str = int(channel_spec) if is_int_channel else channel_spec
    client = _get_tg_client()
    msg = await client.send_message(
        target,
        html_text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    msg_id = getattr(msg, "id", None)
    if isinstance(msg_id, int) and msg_id > 0:
        await database.mark_payment_record_thanks(
            record.id, msg_id, status=database.RECORD_STATUS_FULFILLED
        )
        return msg_id
    return None


async def _send_donation_review_notice(
    record: database.PaymentRecord, *, reason: str
) -> None:
    review_text = (
        f"🛡 <b>无偿赞助待审核（未自动发频道）</b>\n"
        f"• 记录 ID：<code>#{record.id}</code>\n"
        f"• 触发原因：{html.escape(reason)}\n"
        f"• 来源：<code>{html.escape(record.source_id or 'unknown')}</code>\n"
        f"• 金额：<code>{html.escape(format_amount_display(record.amount))} {html.escape(record.currency)}</code>\n"
        f"• 署名：{html.escape(record.donor_name or '(无)')}\n"
        f"• 寄语：{html.escape(record.donor_note or '(无)')}"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ 放行发频道",
                    callback_data=f"pay_review:approve:{record.id}",
                ),
                InlineKeyboardButton(
                    "✅ 去寄语发频道",
                    callback_data=f"pay_review:approve_no_note:{record.id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🚫 忽略",
                    callback_data=f"pay_review:ignore:{record.id}",
                )
            ],
        ]
    )
    await _notify_owners(review_text, reply_markup=markup)


async def _handle_donation(
    *,
    provider: str,
    external_tx_id: str,
    currency: str,
    amount: str,
    chain: str | None = None,
    payer_user_id: int | None = None,
    source_id: str | None = None,
    donor_name: str | None = None,
    donor_note: str | None = None,
    tx_url: str | None = None,
    raw_meta: dict[str, Any] | None = None,
) -> database.PaymentRecord | None:
    """Process one uncompensated donation: anti-spam, AI thanks, and channel post."""
    existing = await database.get_payment_record_by_external(provider, external_tx_id)
    if existing is not None:
        return existing

    rate_limited = False
    if source_id:
        recent_cnt = await database.count_recent_donations_from_source(
            provider,
            source_id,
            app_config.sponsor_thanks_rate_limit_window_seconds,
        )
        if recent_cnt >= app_config.sponsor_thanks_rate_limit_max:
            rate_limited = True

    rendered = await agent_hooks.generate_sponsor_thanks(
        provider=provider,
        chain=chain,
        currency=currency,
        amount=amount,
        donor_name=donor_name,
        donor_note=donor_note,
        source_id=source_id,
        tx_url=tx_url,
    )

    needs_review = rate_limited or rendered.is_spam
    initial_status = (
        database.RECORD_STATUS_PENDING_REVIEW
        if needs_review
        else database.RECORD_STATUS_PUBLISHING
    )
    record, created = await database.record_donation_payment(
        provider=provider,
        external_tx_id=external_tx_id,
        currency=currency,
        amount=amount,
        status=initial_status,
        chain=chain,
        payer_user_id=payer_user_id,
        source_id=source_id,
        donor_name=donor_name,
        donor_note=donor_note,
        tx_url=tx_url,
        raw_meta=raw_meta,
    )
    if not created:
        return record

    if needs_review:
        reason = (
            "同来源短时间高频赞助（防刷屏）"
            if rate_limited
            else (rendered.spam_reason or "疑似包含广告或异常内容")
        )
        await _send_donation_review_notice(record, reason=reason)
        return record

    try:
        msg_id = await _post_sponsor_thanks_to_channel(record, rendered.html_text)
    except Exception as e:
        logger.warning(
            f"payments: failed to post sponsor thanks for record {record.id}: "
            f"{e.__class__.__name__}: {e}"
        )
        await database.revert_donation_publish_to_review(record.id)
        await _send_donation_review_notice(
            record, reason=f"频道自动发送失败（{e.__class__.__name__}），可手动重试"
        )
        return record

    if msg_id is None:
        await database.revert_donation_publish_to_review(record.id)
        await _send_donation_review_notice(
            record, reason="未配置 sponsor_thanks_channel 或发送未返回消息 ID，可配置后手动重试"
        )
    return record


async def owner_resolve_donation_review(record_id: int, action: str) -> ReviewResult:
    """Handle Owner review callback (`approve` | `approve_no_note` | `ignore`)."""
    if action == "ignore":
        record, ignored = await database.ignore_donation_review(record_id)
        if record is None:
            return ReviewResult(False, True, "未找到该赞助记录。")
        if ignored:
            return ReviewResult(True, True, f"已忽略赞助记录 #{record.id}。")
        if record.thanks_message_id is not None or (
            record.status == database.RECORD_STATUS_FULFILLED
        ):
            return ReviewResult(False, True, "该赞助已发过频道鸣谢。")
        if record.status == database.RECORD_STATUS_IGNORED:
            return ReviewResult(False, True, "该赞助记录已被忽略。")
        if record.status == database.RECORD_STATUS_PUBLISHING:
            return ReviewResult(False, False, "该赞助正在发布处理中，请稍候。")
        return ReviewResult(False, True, f"当前状态（{record.status}）不可忽略。")

    record, claimed = await database.claim_donation_for_publish(record_id)
    if record is None:
        return ReviewResult(False, True, "未找到该赞助记录。")
    if not claimed:
        if record.thanks_message_id is not None or (
            record.status == database.RECORD_STATUS_FULFILLED
        ):
            return ReviewResult(False, True, "该赞助已发过频道鸣谢。")
        if record.status == database.RECORD_STATUS_IGNORED:
            return ReviewResult(False, True, "该赞助记录已被忽略，无法再发布。")
        if record.status == database.RECORD_STATUS_PUBLISHING:
            return ReviewResult(False, False, "该赞助正在发布处理中，请稍候。")
        return ReviewResult(False, True, f"当前状态（{record.status}）不可发布。")

    force_include_note = action == "approve"
    try:
        rendered = await agent_hooks.generate_sponsor_thanks(
            provider=record.provider,
            chain=record.chain,
            currency=record.currency,
            amount=record.amount,
            donor_name=record.donor_name,
            donor_note=record.donor_note,
            source_id=record.source_id,
            tx_url=record.tx_url,
            force_include_note=force_include_note,
        )
        msg_id = await _post_sponsor_thanks_to_channel(record, rendered.html_text)
    except Exception as e:
        logger.warning(
            f"payments: owner review publish failed for record {record.id}: "
            f"{e.__class__.__name__}: {e}"
        )
        await database.revert_donation_publish_to_review(record.id)
        return ReviewResult(
            False, False, f"频道发送失败（{e.__class__.__name__}），请稍后重试。"
        )

    if msg_id is None:
        await database.revert_donation_publish_to_review(record.id)
        return ReviewResult(
            False, False, "频道未配置或发送失败，请检查 sponsor_thanks_channel 后重试。"
        )
    return ReviewResult(True, True, f"已发布频道鸣谢（message_id={msg_id}）。")


def _plan_summary_from_record(record: database.PaymentRecord) -> str:
    plans_meta = (record.raw_meta or {}).get("plans") or []
    return _format_plan_summary(
        tuple(
            (str(p["name"]), int(p.get("count", 1)))
            for p in plans_meta
            if isinstance(p, dict) and "name" in p
        )
    )


def _amount_short(paid: str, expected: Decimal) -> bool:
    """True when `paid` is below the configured price total (coupon, price change)."""
    try:
        paid_dec = Decimal(str(paid).strip())
    except InvalidOperation:
        return True
    return expected > 0 and paid_dec + _AFDIAN_AMOUNT_TOLERANCE_CNY < expected


async def _target_desc_html(scope: str | None, target_id: int | None) -> str:
    if scope is None or target_id is None:
        return "（未指定）"
    if scope == database.SCOPE_CHAT:
        chat = await database.get_chat_by_id(target_id)
        title = chat.title if chat is not None and chat.title else str(target_id)
        return f"群聊 {html.escape(title)} <code>{target_id}</code>"
    return f"用户 <code>{target_id}</code>"


async def _send_credits_review_notice(
    record: database.PaymentRecord, *, reason: str
) -> None:
    """Ask Owners to approve/reject granting a reviewing credits purchase."""
    pretty_amount = format_amount_display(record.amount)
    amount_display = (
        f"¥{pretty_amount}"
        if record.currency.upper() == "CNY"
        else f"{pretty_amount} {record.currency.upper()}"
    )
    lines = [
        "🧾 <b>购额订单待审核（未发放额度）</b>",
        f"• 记录 ID：<code>#{record.id}</code>",
        f"• 触发原因：{html.escape(reason)}",
        f"• 渠道：<code>{html.escape(record.provider)}</code>"
        + (f" · {html.escape(record.chain)}" if record.chain else ""),
        f"• 外部单号：<code>{html.escape(record.external_tx_id)}</code>",
        f"• 实付：<code>{html.escape(amount_display)}</code>",
        f"• 商品：{html.escape(_plan_summary_from_record(record))}"
        f"（<code>+{record.credits_granted:,}</code> Credits）",
        f"• 申请充值到：{await _target_desc_html(record.target_scope, record.target_id)}",
    ]
    if record.payer_user_id is not None:
        lines.append(f"• 申请人：<code>{record.payer_user_id}</code>")
    if record.tx_url:
        lines.append(
            f'• 链上记录：<a href="{html.escape(record.tx_url, quote=True)}">查看交易</a>'
        )
    rows: list[list[InlineKeyboardButton]] = []
    if record.target_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    "✅ 确认发放", callback_data=f"pay_credit:approve:{record.id}"
                )
            ]
        )
    else:
        lines.append(
            "• 尚无领取人：买家可私聊发送 "
            f"<code>/claim {html.escape(record.external_tx_id)}</code> 提交申请，之后再审核。"
        )
    rows.append(
        [InlineKeyboardButton("🚫 驳回", callback_data=f"pay_credit:reject:{record.id}")]
    )
    await _notify_owners("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


async def _notify_payer(user_id: int | None, text: str) -> None:
    if user_id is None:
        return
    try:
        await _get_tg_client().send_message(
            user_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except Exception as e:
        logger.debug(
            f"payments: failed to notify payer {user_id}: {e.__class__.__name__}: {e}"
        )


async def owner_resolve_credits_review(record_id: int, action: str) -> ReviewResult:
    """Handle Owner review of a credits purchase (`approve` | `reject`)."""
    record = await database.get_payment_record_by_id(record_id)
    if record is None or record.purpose != database.PURPOSE_CREDITS:
        return ReviewResult(False, True, "未找到该购额记录。")
    if record.status == database.RECORD_STATUS_FULFILLED:
        return ReviewResult(False, True, "该订单已发放过额度。")
    if record.status == database.RECORD_STATUS_IGNORED:
        return ReviewResult(False, True, "该订单已被驳回。")

    if action == "reject":
        if await database.ignore_credits_review(record_id):
            await _notify_payer(
                record.payer_user_id,
                f"你提交的购额订单 <code>{html.escape(record.external_tx_id)}</code> "
                "未通过审核，如有疑问请联系管理员。",
            )
            return ReviewResult(True, True, f"已驳回购额记录 #{record_id}。")
        return ReviewResult(False, True, "该记录状态已变更。")

    if record.target_scope is None or record.target_id is None:
        return ReviewResult(
            False, False, "该订单还没有领取人，请等买家 /claim 提交后再确认。"
        )
    claimed_record, claimed, new_balance = await database.claim_unclaimed_credits_record(
        provider=record.provider,
        external_tx_id=record.external_tx_id,
        target_scope=record.target_scope,
        target_id=record.target_id,
        payer_user_id=record.payer_user_id or record.target_id,
        from_statuses=(database.RECORD_STATUS_CREDITS_REVIEW,),
        order_no=(record.raw_meta or {}).get("order_no"),
    )
    if not claimed or claimed_record is None:
        return ReviewResult(False, True, "该记录状态已变更，未重复发放。")
    await _send_credits_receipt_and_praise(
        record=claimed_record,
        new_balance=new_balance,
        plan_summary=_plan_summary_from_record(claimed_record),
    )
    return ReviewResult(
        True, True, f"已发放 +{claimed_record.credits_granted:,} Credits。"
    )


async def _queue_credits_review(
    *,
    provider: str,
    external_tx_id: str,
    currency: str,
    amount: str,
    credits: int,
    reason: str,
    chain: str | None = None,
    target_scope: str | None = None,
    target_id: int | None = None,
    payer_user_id: int | None = None,
    source_id: str | None = None,
    donor_note: str | None = None,
    tx_url: str | None = None,
    raw_meta: dict[str, Any] | None = None,
) -> database.PaymentRecord:
    record, created = await database.record_unclaimed_credits_payment(
        provider=provider,
        external_tx_id=external_tx_id,
        currency=currency,
        amount=amount,
        credits=credits,
        chain=chain,
        status=database.RECORD_STATUS_CREDITS_REVIEW,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        source_id=source_id,
        donor_note=donor_note,
        tx_url=tx_url,
        raw_meta=raw_meta,
    )
    if created:
        logger.info(
            f"payments: queued credits record {provider}:{external_tx_id} for review ({reason})"
        )
        await _send_credits_review_notice(record, reason=reason)
    return record


async def process_afdian_order(order: dict[str, Any]) -> str:
    """Process one verified Afdian order dict into credits fulfillment or sponsor thanks."""
    out_trade_no = str(order.get("out_trade_no") or "").strip()
    if not out_trade_no:
        return "missing_out_trade_no"
    try:
        status_val = int(order.get("status") or 0)
    except (TypeError, ValueError):
        status_val = 0
    if status_val != afdian.AFDIAN_ORDER_STATUS_PAID:
        return "not_paid"

    existing = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, out_trade_no
    )
    if existing is not None:
        return "duplicate"

    amount = str(order.get("total_amount") or order.get("show_amount") or "0.00").strip()
    afdian_uid = str(order.get("user_id") or "").strip() or None
    remark = str(order.get("remark") or "").strip() or None
    classification = afdian.classify_afdian_order(order)
    order_no, remark_uid, remark_chat_id = afdian.extract_order_binding(order)
    local_order = (
        await database.get_payment_order_by_no(order_no) if order_no else None
    )

    if classification.is_credits_purchase:
        plan_summary = _format_plan_summary(classification.matched_plans)
        target_scope: str | None = None
        target_id: int | None = None
        payer_user_id: int | None = None
        if local_order is not None:
            target_scope = local_order.target_scope
            target_id = local_order.target_id
            payer_user_id = local_order.payer_user_id
        elif remark_chat_id is not None:
            if await database.get_chat_by_id(remark_chat_id) is not None:
                target_scope = database.SCOPE_CHAT
                target_id = remark_chat_id
                payer_user_id = remark_uid
        elif remark_uid is not None:
            target_scope = database.SCOPE_USER
            target_id = remark_uid
            payer_user_id = remark_uid

        raw_meta = {
            "plans": [
                {"name": name, "count": cnt}
                for name, cnt in classification.matched_plans
            ],
            "remark": remark,
            "custom_order_id": order.get("custom_order_id"),
            "order_no": local_order.order_no if local_order is not None else None,
        }
        if _amount_short(amount, classification.expected_cny):
            await _queue_credits_review(
                provider=database.PROVIDER_AFDIAN,
                external_tx_id=out_trade_no,
                currency="CNY",
                amount=amount,
                credits=classification.total_credits,
                reason=(
                    f"实付低于档位价格（应付 ¥{classification.expected_cny}），"
                    "可能使用了优惠或价格已调整"
                ),
                target_scope=target_scope,
                target_id=target_id,
                payer_user_id=payer_user_id,
                source_id=afdian_uid,
                donor_note=remark,
                raw_meta=raw_meta,
            )
            return "credits_review"
        if target_scope is not None and target_id is not None:
            record, created, new_balance = await database.fulfill_credits_payment(
                provider=database.PROVIDER_AFDIAN,
                external_tx_id=out_trade_no,
                currency="CNY",
                amount=amount,
                credits=classification.total_credits,
                target_scope=target_scope,
                target_id=target_id,
                payer_user_id=payer_user_id,
                source_id=afdian_uid,
                order_no=local_order.order_no if local_order is not None else None,
                raw_meta=raw_meta,
            )
            if created:
                logger.info(
                    f"payments: fulfilled Afdian credits order {out_trade_no} "
                    f"(+{classification.total_credits} -> {target_scope}:{target_id})"
                )
                await _send_credits_receipt_and_praise(
                    record=record, new_balance=new_balance, plan_summary=plan_summary
                )
            return "fulfilled_credits"

        # No Telegram target bound: store as unclaimed so the buyer can self-claim via /claim.
        record, created = await database.record_unclaimed_credits_payment(
            provider=database.PROVIDER_AFDIAN,
            external_tx_id=out_trade_no,
            currency="CNY",
            amount=amount,
            credits=classification.total_credits,
            source_id=afdian_uid,
            donor_note=remark,
            raw_meta=raw_meta,
        )
        if created:
            logger.info(
                f"payments: stored unclaimed Afdian credits order {out_trade_no} "
                f"(+{classification.total_credits} credits)"
            )
            await _notify_owners(
                f"🧾 <b>收到未绑定 TG 的爱发电购额订单</b>\n"
                f"• 订单号：<code>{html.escape(out_trade_no)}</code>\n"
                f"• 商品：{html.escape(plan_summary)}（<code>+{classification.total_credits:,}</code> Credits）\n"
                f"• 实付：<code>¥{html.escape(format_amount_display(amount))}</code>\n"
                f"• 买家可私聊发送 <code>/claim {html.escape(out_trade_no)}</code> 提交认领，"
                "提交后需 Owner 审核确认才会发放。"
            )
        return "unclaimed_credits"

    # Uncompensated donation -> sponsor thanks channel pipeline.
    donor_name = await afdian.query_sponsor_name(afdian_uid) if afdian_uid else None

    await _handle_donation(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id=out_trade_no,
        currency="CNY",
        amount=amount,
        source_id=afdian_uid,
        donor_name=donor_name,
        donor_note=remark,
        raw_meta={"plan_id": order.get("plan_id"), "remark": remark},
    )
    return "donation"


async def handle_afdian_webhook(out_trade_no: str) -> str:
    """Verify an Afdian webhook wake-up by querying Afdian's authenticated API."""
    trade_no = (out_trade_no or "").strip()
    if not trade_no:
        return "ignored"
    orders = await afdian.query_orders(out_trade_no=trade_no)
    for item in orders:
        if str(item.get("out_trade_no") or "").strip() == trade_no:
            return await process_afdian_order(item)
    logger.warning(
        f"payments: Afdian webhook order {trade_no} not found via query-order"
    )
    return "not_found"


async def _submit_claim_for_review(
    record: database.PaymentRecord,
    *,
    payer_user_id: int,
    target_scope: str,
    target_id: int,
) -> ClaimResult:
    """Attach a /claim request to a non-granted record and ask Owners to confirm."""
    if record.target_id is not None:
        if record.payer_user_id == payer_user_id:
            return ClaimResult(False, "你已提交过认领申请，请等待管理员审核。")
        return ClaimResult(False, "这笔订单已有人提交认领申请，如有疑问请联系管理员。")
    updated = await database.set_credits_record_claim(
        record_id=record.id,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
    )
    if updated is None:
        return ClaimResult(False, "订单已被领取或状态已变更。")
    await _send_credits_review_notice(updated, reason="买家通过 /claim 申请认领")
    return _CLAIM_PENDING_RESULT


_CLAIM_PENDING_RESULT = ClaimResult(
    True,
    "已提交认领申请，管理员确认后会自动发放额度并私聊通知你。",
    pending_review=True,
)


async def claim_afdian_order_by_user(
    *,
    out_trade_no: str,
    payer_user_id: int,
    target_scope: str,
    target_id: int,
) -> ClaimResult:
    """Allow a user to self-claim an unlinked Afdian Credits SKU order via `/claim`."""
    trade_no = (out_trade_no or "").strip()
    if len(trade_no) < 10 or not trade_no.isalnum():
        return ClaimResult(False, "订单号格式不对，请填写完整的爱发电订单号。")

    existing = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, trade_no
    )
    if existing is not None:
        if existing.purpose != database.PURPOSE_CREDITS:
            return ClaimResult(False, "这笔订单属于无偿赞助而非额度商品，无需认领。")
        if existing.status == database.RECORD_STATUS_FULFILLED:
            return ClaimResult(False, "这笔订单已经领取过额度啦。")
        if existing.status == database.RECORD_STATUS_IGNORED:
            return ClaimResult(False, "这笔订单未通过审核，如有疑问请联系管理员。")
        if existing.status in (
            database.RECORD_STATUS_UNCLAIMED,
            database.RECORD_STATUS_CREDITS_REVIEW,
        ):
            return await _submit_claim_for_review(
                existing,
                payer_user_id=payer_user_id,
                target_scope=target_scope,
                target_id=target_id,
            )

    if not is_afdian_ready():
        return ClaimResult(False, "爱发电自动核销暂未开启。")

    cd_key = f"payment:claim_cd:{payer_user_id}"
    if await memttlcache.get(cd_key):
        return ClaimResult(False, "查询太频繁啦，请稍等几秒后再试。")
    miss_key = f"payment:claim_miss:{trade_no}"
    if await memttlcache.get(miss_key):
        return ClaimResult(False, "未在爱发电查到这笔订单，请稍后再试或核对订单号。")

    await memttlcache.set(cd_key, True, ttl=_CLAIM_USER_COOLDOWN_SECONDS)
    try:
        orders = await afdian.query_orders(out_trade_no=trade_no)
    except Exception as e:
        logger.warning(
            f"payments: /claim Afdian query failed for {trade_no}: "
            f"{e.__class__.__name__}: {e}"
        )
        return ClaimResult(False, "暂时无法查询爱发电订单，请稍后再试。")

    matched_order = next(
        (
            item
            for item in orders
            if str(item.get("out_trade_no") or "").strip() == trade_no
        ),
        None,
    )
    if matched_order is None:
        await memttlcache.set(miss_key, True, ttl=_CLAIM_MISS_CACHE_SECONDS)
        return ClaimResult(False, "未在爱发电查到这笔订单，请核对订单号是否正确。")
    try:
        status_val = int(matched_order.get("status") or 0)
    except (TypeError, ValueError):
        status_val = 0
    if status_val != afdian.AFDIAN_ORDER_STATUS_PAID:
        return ClaimResult(False, "该订单尚未完成支付。")

    classification = afdian.classify_afdian_order(matched_order)
    if not classification.is_credits_purchase:
        return ClaimResult(False, "这笔订单不是额度商品（无偿赞助会自动发频道鸣谢，无需认领）。")

    # Respect any existing local order or remark binding so /claim cannot hijack
    # another user's or group's pre-bound purchase before the webhook arrives.
    order_no, remark_uid, remark_chat_id = afdian.extract_order_binding(matched_order)
    local_order = (
        await database.get_payment_order_by_no(order_no) if order_no else None
    )
    is_owner = payer_user_id in app_config.owners
    eff_scope = target_scope
    eff_target_id = target_id
    eff_payer_id = payer_user_id
    eff_order_no: str | None = None
    # Only a local order or explicit remark binding proves who paid; otherwise the
    # order number alone is not proof of ownership, so the claim goes to review.
    bound = False

    if local_order is not None:
        if local_order.payer_user_id != payer_user_id and not is_owner:
            return ClaimResult(
                False, "这笔订单已绑定其他账号的下单记录，不能由当前账号认领。"
            )
        eff_scope = local_order.target_scope
        eff_target_id = local_order.target_id
        eff_payer_id = local_order.payer_user_id
        eff_order_no = local_order.order_no
        bound = True
    elif remark_chat_id is not None or remark_uid is not None:
        if remark_uid is not None and remark_uid != payer_user_id and not is_owner:
            return ClaimResult(
                False, "这笔订单备注已绑定其他用户，不能由当前账号认领。"
            )
        if remark_chat_id is not None:
            if await database.get_chat_by_id(remark_chat_id) is None:
                return ClaimResult(
                    False, "该订单备注绑定的群聊不存在或 Bot 不在群内，请联系管理员。"
                )
            eff_scope = database.SCOPE_CHAT
            eff_target_id = remark_chat_id
            eff_payer_id = remark_uid or payer_user_id
        elif remark_uid is not None:
            eff_scope = database.SCOPE_USER
            eff_target_id = remark_uid
            eff_payer_id = remark_uid
        # A remark naming only a chat does not identify the payer.
        bound = remark_uid is not None

    amount = str(
        matched_order.get("total_amount") or matched_order.get("show_amount") or "0.00"
    ).strip()
    afdian_uid = str(matched_order.get("user_id") or "").strip() or None
    plan_summary = _format_plan_summary(classification.matched_plans)
    plans_meta = [
        {"name": name, "count": cnt} for name, cnt in classification.matched_plans
    ]

    amount_short = _amount_short(amount, classification.expected_cny)
    if not bound or amount_short:
        reason = (
            f"实付低于档位价格（应付 ¥{classification.expected_cny}）"
            if amount_short
            else "订单未绑定 TG 账号，凭订单号认领需人工确认"
        )
        record = await _queue_credits_review(
            provider=database.PROVIDER_AFDIAN,
            external_tx_id=trade_no,
            currency="CNY",
            amount=amount,
            credits=classification.total_credits,
            reason=reason,
            target_scope=eff_scope,
            target_id=eff_target_id,
            payer_user_id=eff_payer_id,
            source_id=afdian_uid,
            donor_note=str(matched_order.get("remark") or "").strip() or None,
            raw_meta={
                "plans": plans_meta,
                "claimed_via": "slash_claim",
                "order_no": eff_order_no,
            },
        )
        if record.payer_user_id == eff_payer_id and record.target_id == eff_target_id:
            return _CLAIM_PENDING_RESULT
        # The record already existed (webhook raced us): attach this claim to it.
        return await _submit_claim_for_review(
            record,
            payer_user_id=eff_payer_id,
            target_scope=eff_scope,
            target_id=eff_target_id,
        )

    record, created, new_balance = await database.fulfill_credits_payment(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id=trade_no,
        currency="CNY",
        amount=amount,
        credits=classification.total_credits,
        target_scope=eff_scope,
        target_id=eff_target_id,
        payer_user_id=eff_payer_id,
        source_id=afdian_uid,
        order_no=eff_order_no,
        raw_meta={"plans": plans_meta, "claimed_via": "slash_claim"},
    )
    if not created:
        return ClaimResult(False, "这笔订单已经领取过额度啦。")

    await _send_credits_receipt_and_praise(
        record=record, new_balance=new_balance, plan_summary=plan_summary
    )
    return ClaimResult(
        True,
        f"认领成功！已发放 +{record.credits_granted:,} Credits。",
        credits_granted=record.credits_granted,
        new_balance=new_balance,
    )


async def process_crypto_transfer(transfer: crypto.CryptoTransfer) -> str:
    """Route a confirmed incoming crypto transfer to credits fulfillment or sponsor thanks."""
    existing = await database.get_payment_record_by_external(
        transfer.provider, transfer.external_tx_id
    )
    if existing is not None:
        return "duplicate"

    amount_str = str(transfer.amount)
    order = await database.find_matching_pending_crypto_order(
        provider=transfer.provider,
        chain=transfer.chain,
        amount_str=amount_str,
    )

    if order is not None:
        plan = get_credit_plan(order.plan_id or "")
        plan_summary = plan.name if plan is not None else "AI 额度"
        record, created, new_balance = await database.fulfill_credits_payment(
            provider=transfer.provider,
            external_tx_id=transfer.external_tx_id,
            currency=transfer.currency,
            amount=amount_str,
            credits=order.credits,
            target_scope=order.target_scope,
            target_id=order.target_id,
            payer_user_id=order.payer_user_id,
            chain=transfer.chain,
            source_id=transfer.from_address,
            tx_url=transfer.tx_url,
            order_no=order.order_no,
            raw_meta={
                "tx_hash": transfer.tx_hash,
                "from": transfer.from_address,
                "block_or_ts": transfer.block_or_ts,
                "plan_id": order.plan_id,
            },
        )
        if created:
            logger.info(
                f"payments: fulfilled crypto credits order {order.order_no} "
                f"({transfer.chain} {amount_str} {transfer.currency} -> +{order.credits})"
            )
            await _send_credits_receipt_and_praise(
                record=record, new_balance=new_balance, plan_summary=plan_summary
            )
        return "fulfilled_credits"

    near_orders = await database.find_recent_crypto_orders_near_amount(
        provider=transfer.provider,
        chain=transfer.chain,
        amount_str=amount_str,
    )
    if near_orders:
        candidate = near_orders[0]
        plan = get_credit_plan(candidate.plan_id or "")
        await _queue_credits_review(
            provider=transfer.provider,
            external_tx_id=transfer.external_tx_id,
            currency=transfer.currency,
            amount=amount_str,
            credits=candidate.credits,
            chain=transfer.chain,
            reason=(
                f"金额与订单 {candidate.order_no}（应付 {candidate.expected_amount}，"
                f"状态 {candidate.status}）接近但未精确匹配"
                + (f"，附近共 {len(near_orders)} 笔订单" if len(near_orders) > 1 else "")
            ),
            target_scope=candidate.target_scope,
            target_id=candidate.target_id,
            payer_user_id=candidate.payer_user_id,
            source_id=transfer.from_address,
            tx_url=transfer.tx_url,
            raw_meta={
                "tx_hash": transfer.tx_hash,
                "from": transfer.from_address,
                "block_or_ts": transfer.block_or_ts,
                "plan_id": candidate.plan_id,
                "plans": [{"name": plan.name if plan else "AI 额度", "count": 1}],
                "order_no": candidate.order_no,
                "candidate_orders": [o.order_no for o in near_orders[:10]],
            },
        )
        return "credits_review"

    await _handle_donation(
        provider=transfer.provider,
        external_tx_id=transfer.external_tx_id,
        currency=transfer.currency,
        amount=amount_str,
        chain=transfer.chain,
        source_id=transfer.from_address,
        donor_name=mask_address(transfer.from_address),
        tx_url=transfer.tx_url,
        raw_meta={
            "tx_hash": transfer.tx_hash,
            "from": transfer.from_address,
            "block_or_ts": transfer.block_or_ts,
        },
    )
    return "donation"


async def poll_afdian_orders() -> int:
    """Periodic fallback poller for Afdian orders with pagination & per-order isolation."""
    if not is_afdian_ready():
        return 0

    cursor_key = "afdian:poll_since"
    raw_cursor = await database.get_payment_cursor(cursor_key)
    now_sec = int(time.time())
    if raw_cursor is None:
        # First activation: seed to now so historical Afdian orders are never replayed.
        await database.set_payment_cursor(cursor_key, str(now_sec))
        logger.info(f"payments: initialized Afdian poll cursor at {now_sec}")
        return 0

    poll_since = int(raw_cursor)
    window_floor = max(0, poll_since - 300)
    collected: list[dict[str, Any]] = []
    page = 1
    while page <= _AFDIAN_MAX_POLL_PAGES:
        orders, total_page = await afdian.query_orders_page(page=page)
        if not orders:
            break
        reached_older = False
        for item in orders:
            try:
                create_ts = int(item.get("create_time") or 0)
            except (TypeError, ValueError):
                create_ts = 0
            if create_ts and create_ts < window_floor:
                reached_older = True
                continue
            collected.append(item)
        if reached_older or page >= total_page:
            break
        page += 1

    processed = 0
    newest_ok_ts = poll_since
    hold_back_ts: int | None = None

    for item in reversed(collected):
        try:
            create_ts = int(item.get("create_time") or 0)
        except (TypeError, ValueError):
            create_ts = 0
        try:
            outcome = await process_afdian_order(item)
        except Exception as e:
            trade_no = str(item.get("out_trade_no") or "?")
            logger.warning(
                f"payments: Afdian order {trade_no} processing failed (continuing): "
                f"{e.__class__.__name__}: {e}"
            )
            if create_ts and (hold_back_ts is None or create_ts < hold_back_ts):
                hold_back_ts = create_ts
            continue

        if outcome == "not_paid":
            # Hold cursor back for recent pending orders so they are not skipped once paid.
            if (
                create_ts
                and (now_sec - create_ts) <= _AFDIAN_UNPAID_HOLD_SECONDS
                and (hold_back_ts is None or create_ts < hold_back_ts)
            ):
                hold_back_ts = create_ts
            continue

        if outcome not in ("duplicate", "missing_out_trade_no"):
            processed += 1
        if create_ts > newest_ok_ts:
            newest_ok_ts = create_ts

    next_cursor = newest_ok_ts
    if hold_back_ts is not None:
        next_cursor = min(next_cursor, max(poll_since, hold_back_ts - 1))
    if next_cursor > poll_since:
        await database.set_payment_cursor(cursor_key, str(next_cursor))
    return processed


async def poll_payments_tick() -> None:
    """Periodic scheduler tick: expire pending orders, poll Afdian & crypto chains."""
    global _last_afdian_poll_mono
    if not app_config.payment_enabled:
        return
    lock = _get_poll_lock()
    if lock.locked():
        return
    async with lock:
        try:
            await database.expire_stale_payment_orders()
        except Exception as e:
            logger.debug(
                f"payments: expire_stale_payment_orders failed: "
                f"{e.__class__.__name__}: {e}"
            )

        try:
            recovered = await database.recover_stale_publishing_donations()
            for rec in recovered:
                await _send_donation_review_notice(
                    rec, reason="上次频道发送中断（进程重启），请手动确认发布"
                )
        except Exception as e:
            logger.debug(
                f"payments: recover_stale_publishing_donations failed: "
                f"{e.__class__.__name__}: {e}"
            )

        now_mono = time.monotonic()
        if (
            is_afdian_ready()
            and (now_mono - _last_afdian_poll_mono)
            >= app_config.payment_afdian_poll_interval_seconds
        ):
            _last_afdian_poll_mono = now_mono
            try:
                await poll_afdian_orders()
            except Exception as e:
                logger.warning(
                    f"payments: Afdian poll failed: {e.__class__.__name__}: {e}"
                )

        if is_crypto_ready():
            chain_batches_list = await crypto.fetch_all_crypto_batches()
            for chain_batches in chain_batches_list:
                for batch in chain_batches:
                    batch_ok = True
                    for tx in batch.transfers:
                        try:
                            await process_crypto_transfer(tx)
                        except Exception as e:
                            batch_ok = False
                            logger.warning(
                                f"payments: failed to process crypto tx {tx.external_tx_id} "
                                f"(cursor {batch.cursor_key} NOT advanced): "
                                f"{e.__class__.__name__}: {e}"
                            )
                            break
                    if not batch_ok:
                        break
                    if batch.next_cursor is not None:
                        await database.set_payment_cursor(
                            batch.cursor_key, batch.next_cursor
                        )
                    if batch.skipped_range is not None:
                        await _notify_owners(
                            "⚠️ <b>链上轮询落后过多，已跳过部分区块</b>\n"
                            f"• 游标：<code>{html.escape(batch.cursor_key)}</code>\n"
                            f"• 跳过区块：<code>{batch.skipped_range[0]}</code> - "
                            f"<code>{batch.skipped_range[1]}</code>\n"
                            "这段区间内的转账不会自动处理，请在区块浏览器手动对账。"
                        )


def format_evm_chain_label(chain_key: str) -> str:
    chain_obj = EVM_USDC_CHAINS.get(chain_key.lower())
    return chain_obj.display_name if chain_obj else chain_key.upper()


__all__ = [
    "ClaimResult",
    "ReviewResult",
    "available_credit_plans",
    "claim_afdian_order_by_user",
    "create_credits_order",
    "format_evm_chain_label",
    "get_credit_plan",
    "handle_afdian_webhook",
    "has_any_buy_channel",
    "has_any_donate_channel",
    "is_afdian_ready",
    "is_crypto_ready",
    "is_plan_afdian_ready",
    "is_plan_crypto_ready",
    "owner_resolve_credits_review",
    "owner_resolve_donation_review",
    "poll_afdian_orders",
    "poll_payments_tick",
    "process_afdian_order",
    "process_crypto_transfer",
]
