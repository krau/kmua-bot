"""Core payment orchestration: paid credits fulfillment and sponsor thanks pipelines."""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass
from typing import Any

from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua import database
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
    plan = get_credit_plan(plan_id)
    if plan is None:
        raise ValueError(f"Unknown credit plan: {plan_id}")

    if provider == database.PROVIDER_AFDIAN:
        if not app_config.payment_afdian_enabled:
            raise ValueError("爱发电支付未启用")
        order = await database.create_payment_order(
            purpose=database.PURPOSE_CREDITS,
            provider=database.PROVIDER_AFDIAN,
            plan_id=plan.id,
            credits=plan.credits,
            target_scope=target_scope,
            target_id=target_id,
            payer_user_id=payer_user_id,
            currency="CNY",
            expected_amount=plan.cny_price,
            ttl_minutes=120,
            allocate_unique_suffix=False,
        )
        return order, afdian.build_afdian_checkout_url(plan, order.order_no)

    if provider == database.PROVIDER_TRC20_USDT:
        addr = app_config.payment_trc20_address.strip()
        if not (app_config.payment_crypto_enabled and addr):
            raise ValueError("USDT-TRC20 收款未配置")
        order = await database.create_payment_order(
            purpose=database.PURPOSE_CREDITS,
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
        if not (app_config.payment_crypto_enabled and addr and chain_key in enabled_keys):
            raise ValueError(f"不支持或未启用 USDC-{chain_key or 'EVM'}")
        order = await database.create_payment_order(
            purpose=database.PURPOSE_CREDITS,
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


async def create_donation_order(
    *,
    provider: str,
    payer_user_id: int,
    donor_name: str | None = None,
    donor_note: str | None = None,
    anonymous: bool = False,
    amount: str | None = None,
    chain: str | None = None,
) -> tuple[database.PaymentOrder, str | None]:
    """Optionally pre-register donor name/note for an upcoming uncompensated sponsorship."""
    if provider == database.PROVIDER_AFDIAN:
        order = await database.create_payment_order(
            purpose=database.PURPOSE_DONATION,
            provider=database.PROVIDER_AFDIAN,
            target_scope=database.SCOPE_USER,
            target_id=payer_user_id,
            payer_user_id=payer_user_id,
            currency="CNY",
            expected_amount=amount or "0.00",
            donor_name=None if anonymous else donor_name,
            donor_note=donor_note,
            anonymous=anonymous,
            ttl_minutes=120,
            allocate_unique_suffix=False,
        )
        base_url = app_config.payment_afdian_profile_url.strip()
        checkout_url = None
        if base_url:
            sep = "&" if "?" in base_url else "?"
            checkout_url = f"{base_url}{sep}custom_order_id={order.order_no}"
        return order, checkout_url

    if provider in (database.PROVIDER_TRC20_USDT, database.PROVIDER_EVM_USDC):
        if not amount:
            raise ValueError("登记链上赞助寄语需要指定金额，或直接向公开地址转账")
        if provider == database.PROVIDER_TRC20_USDT:
            addr = app_config.payment_trc20_address.strip()
            chain_key = "tron"
            currency = "USDT"
        else:
            addr = app_config.payment_evm_address.strip()
            chain_key = (chain or "").strip().lower()
            if chain_key not in {c.key for c in enabled_evm_chains()}:
                raise ValueError(f"未启用的链: {chain_key}")
            currency = "USDC"
        if not addr:
            raise ValueError("对应链收款地址未配置")
        order = await database.create_payment_order(
            purpose=database.PURPOSE_DONATION,
            provider=provider,
            chain=chain_key,
            target_scope=database.SCOPE_USER,
            target_id=payer_user_id,
            payer_user_id=payer_user_id,
            currency=currency,
            expected_amount=amount,
            pay_address=addr,
            donor_name=None if anonymous else donor_name,
            donor_note=donor_note,
            anonymous=anonymous,
            ttl_minutes=app_config.payment_order_ttl_minutes,
            allocate_unique_suffix=True,
        )
        return order, None

    raise ValueError(f"Unsupported donation provider: {provider}")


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
        await client.send_message(dest_chat_id, praise_text)
        await database.mark_payment_record_praise_sent(record_id)
    except Exception as e:
        if dest_chat_id != payer_user_id:
            try:
                await client.send_message(payer_user_id, praise_text)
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
    target: int | str = (
        int(channel_spec)
        if channel_spec.lstrip("-").isdigit()
        else channel_spec
    )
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
    order_no: str | None = None,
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
        else database.RECORD_STATUS_FULFILLED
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
        order_no=order_no,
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
        review_text = (
            f"🛡 <b>无偿赞助待审核（未自动发频道）</b>\n"
            f"• 记录 ID：<code>#{record.id}</code>\n"
            f"• 触发原因：{html.escape(reason)}\n"
            f"• 来源：<code>{html.escape(source_id or 'unknown')}</code>\n"
            f"• 金额：<code>{html.escape(format_amount_display(amount))} {html.escape(currency)}</code>\n"
            f"• 署名：{html.escape(donor_name or '(无)')}\n"
            f"• 寄语：{html.escape(donor_note or '(无)')}"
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
        return record

    try:
        await _post_sponsor_thanks_to_channel(record, rendered.html_text)
    except Exception as e:
        logger.warning(
            f"payments: failed to post sponsor thanks for record {record.id}: "
            f"{e.__class__.__name__}: {e}"
        )
    return record


async def owner_resolve_donation_review(record_id: int, action: str) -> str:
    """Handle Owner review callback (`approve` | `approve_no_note` | `ignore`)."""
    record = await database.get_payment_record_by_id(record_id)
    if record is None:
        return "未找到该赞助记录。"
    if record.thanks_message_id is not None:
        return "该赞助已发过频道鸣谢。"
    if action == "ignore":
        await database.update_payment_record_status(
            record.id, database.RECORD_STATUS_IGNORED
        )
        return f"已忽略赞助记录 #{record.id}。"

    force_include_note = action == "approve"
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
    if msg_id is None:
        return "频道未配置或发送失败，请检查 sponsor_thanks_channel。"
    return f"已发布频道鸣谢（message_id={msg_id}）。"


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
        }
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
                f"• 买家可直接在私聊发送 <code>/claim {html.escape(out_trade_no)}</code> 自助领额度。"
            )
        return "unclaimed_credits"

    # Uncompensated donation -> sponsor thanks channel pipeline.
    donor_name: str | None = None
    donor_note: str | None = None
    payer_uid: int | None = None
    if local_order is not None:
        payer_uid = local_order.payer_user_id
        donor_name = "匿名好心人" if local_order.anonymous else local_order.donor_name
        donor_note = local_order.donor_note or remark
    else:
        donor_note = remark
        if afdian_uid:
            donor_name = await afdian.query_sponsor_name(afdian_uid)

    await _handle_donation(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id=out_trade_no,
        currency="CNY",
        amount=amount,
        payer_user_id=payer_uid,
        source_id=afdian_uid,
        donor_name=donor_name,
        donor_note=donor_note,
        order_no=local_order.order_no if local_order is not None else None,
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
        if existing.status == database.RECORD_STATUS_UNCLAIMED:
            record, claimed, new_balance = await database.claim_unclaimed_credits_record(
                provider=database.PROVIDER_AFDIAN,
                external_tx_id=trade_no,
                target_scope=target_scope,
                target_id=target_id,
                payer_user_id=payer_user_id,
            )
            if claimed and record is not None:
                plans_meta = (record.raw_meta or {}).get("plans") or []
                summary = _format_plan_summary(
                    tuple((p["name"], int(p.get("count", 1))) for p in plans_meta if "name" in p)
                )
                await _send_credits_receipt_and_praise(
                    record=record, new_balance=new_balance, plan_summary=summary
                )
                return ClaimResult(
                    True,
                    f"认领成功！已发放 +{record.credits_granted:,} Credits。",
                    credits_granted=record.credits_granted,
                    new_balance=new_balance,
                )
            return ClaimResult(False, "订单已被领取或状态已变更。")

    if not app_config.payment_afdian_enabled:
        return ClaimResult(False, "爱发电自动核销暂未开启。")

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
        return ClaimResult(False, "未在爱发电查到这笔订单，请核对订单号是否正确。")
    if int(matched_order.get("status") or 0) != afdian.AFDIAN_ORDER_STATUS_PAID:
        return ClaimResult(False, "该订单尚未完成支付。")

    classification = afdian.classify_afdian_order(matched_order)
    if not classification.is_credits_purchase:
        return ClaimResult(False, "这笔订单不是额度商品（无偿赞助会自动发频道鸣谢，无需认领）。")

    amount = str(
        matched_order.get("total_amount") or matched_order.get("show_amount") or "0.00"
    ).strip()
    afdian_uid = str(matched_order.get("user_id") or "").strip() or None
    plan_summary = _format_plan_summary(classification.matched_plans)

    record, created, new_balance = await database.fulfill_credits_payment(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id=trade_no,
        currency="CNY",
        amount=amount,
        credits=classification.total_credits,
        target_scope=target_scope,
        target_id=target_id,
        payer_user_id=payer_user_id,
        source_id=afdian_uid,
        raw_meta={
            "plans": [
                {"name": name, "count": cnt}
                for name, cnt in classification.matched_plans
            ],
            "claimed_via": "slash_claim",
        },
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

    if order is not None and order.purpose == database.PURPOSE_CREDITS:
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

    donor_name: str | None = None
    donor_note: str | None = None
    payer_uid: int | None = None
    matched_order_no: str | None = None
    if order is not None and order.purpose == database.PURPOSE_DONATION:
        payer_uid = order.payer_user_id
        donor_name = "匿名好心人" if order.anonymous else order.donor_name
        donor_note = order.donor_note
        matched_order_no = order.order_no
    else:
        donor_name = mask_address(transfer.from_address)

    await _handle_donation(
        provider=transfer.provider,
        external_tx_id=transfer.external_tx_id,
        currency=transfer.currency,
        amount=amount_str,
        chain=transfer.chain,
        payer_user_id=payer_uid,
        source_id=transfer.from_address,
        donor_name=donor_name,
        donor_note=donor_note,
        tx_url=transfer.tx_url,
        order_no=matched_order_no,
        raw_meta={
            "tx_hash": transfer.tx_hash,
            "from": transfer.from_address,
            "block_or_ts": transfer.block_or_ts,
        },
    )
    return "donation"


async def poll_afdian_orders() -> int:
    """Periodic fallback poller for Afdian orders (only processes orders newer than cursor)."""
    if not app_config.payment_afdian_enabled:
        return 0
    if not (
        app_config.payment_afdian_user_id.strip()
        and app_config.payment_afdian_token.strip()
    ):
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
    orders = await afdian.query_orders(page=1)
    processed = 0
    newest_ts = poll_since
    for item in reversed(orders):
        try:
            create_ts = int(item.get("create_time") or 0)
        except (TypeError, ValueError):
            create_ts = 0
        if create_ts and create_ts < poll_since - 300:
            continue
        outcome = await process_afdian_order(item)
        if outcome not in ("duplicate", "not_paid", "missing_out_trade_no"):
            processed += 1
        if create_ts > newest_ts:
            newest_ts = create_ts

    if newest_ts > poll_since:
        await database.set_payment_cursor(cursor_key, str(newest_ts))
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

        now_mono = time.monotonic()
        if (
            app_config.payment_afdian_enabled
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

        if app_config.payment_crypto_enabled:
            transfers = await crypto.poll_all_crypto_transfers()
            for tx in transfers:
                try:
                    await process_crypto_transfer(tx)
                except Exception as e:
                    logger.warning(
                        f"payments: failed to process crypto tx {tx.external_tx_id}: "
                        f"{e.__class__.__name__}: {e}"
                    )


def format_evm_chain_label(chain_key: str) -> str:
    chain_obj = EVM_USDC_CHAINS.get(chain_key.lower())
    return chain_obj.display_name if chain_obj else chain_key.upper()


__all__ = [
    "ClaimResult",
    "claim_afdian_order_by_user",
    "create_credits_order",
    "create_donation_order",
    "format_evm_chain_label",
    "get_credit_plan",
    "handle_afdian_webhook",
    "owner_resolve_donation_review",
    "poll_afdian_orders",
    "poll_payments_tick",
    "process_afdian_order",
    "process_crypto_transfer",
]
