"""Telegram commands & inline flows for paid credits (/buy, /claim) and donations (/donate)."""

from __future__ import annotations

import html
import re

from pyrogram import filters
from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from kmua import database
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.payments import afdian as payment_afdian
from kmua.payments import chains as payment_chains
from kmua.payments import service as payment_service


async def _safe_edit_text(message: Message, text: str, **kwargs) -> None:
    try:
        await message.edit_text(text, **kwargs)
    except MessageNotModified:
        pass

_NEG_INT_RE = re.compile(r"^-\d+$")


def _parse_negative_int(raw: str) -> int | None:
    if not _NEG_INT_RE.fullmatch(raw):
        return None
    val = int(raw)
    return val if val < 0 else None


def _has_any_payment_channel() -> bool:
    return payment_service.has_any_buy_channel()


async def _target_label(scope: str, target_id: int) -> str:
    if scope == database.SCOPE_CHAT:
        db_chat = await database.get_chat_by_id(target_id)
        title = db_chat.title if db_chat is not None and db_chat.title else str(target_id)
        return f"群聊「{title}」共享额度池"
    return "个人 AI 额度账户"


async def render_buy_menu(
    *,
    payer_user_id: int,
    target_scope: str,
    target_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
    target_desc = await _target_label(target_scope, target_id)
    lines = [
        "💳 <b>购买 AI 额度（Credits）</b>",
        f"• 充值账户：{html.escape(target_desc)}",
        "• 支付后自动秒到账，请选择杯型：",
        "",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for plan in payment_service.available_credit_plans():
        price_parts: list[str] = []
        if payment_service.is_plan_afdian_ready(plan):
            price_parts.append(f"¥{plan.cny_price}")
        if payment_service.is_plan_crypto_ready(plan):
            price_parts.append(f"${plan.usd_price}")
        price_str = " / ".join(price_parts)
        lines.append(
            f"• <b>{html.escape(plan.name)}</b> — <code>{plan.credits:,}</code> Credits（{html.escape(price_str)}）"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"{plan.name} · {plan.credits:,} Credits ({price_str})",
                    callback_data=f"pay_plan:{target_scope}:{target_id}:{plan.id}",
                )
            ]
        )

    if target_scope == database.SCOPE_CHAT:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔄 切换为给自己充值",
                    callback_data=f"pay_menu:{database.SCOPE_USER}:{payer_user_id}",
                )
            ]
        )

    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show_buy_menu(
    client: Client,
    message: Message,
    *,
    target_scope: str = database.SCOPE_USER,
    target_id: int | None = None,
) -> None:
    if not message.from_user:
        return
    if not _has_any_payment_channel():
        await message.reply_text("额度自助购买暂未开启。")
        return

    payer_id = message.from_user.id
    eff_scope = target_scope
    eff_target_id = target_id if target_id is not None else payer_id

    if eff_scope == database.SCOPE_CHAT:
        db_chat = await database.get_chat_by_id(eff_target_id)
        if db_chat is None:
            await message.reply_text("未找到目标群聊记录，请从目标群内重新点击充值按钮。")
            return

    text, markup = await render_buy_menu(
        payer_user_id=payer_id,
        target_scope=eff_scope,
        target_id=eff_target_id,
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def show_donate_info(client: Client, message: Message) -> None:
    if not payment_service.has_any_donate_channel():
        await message.reply_text("自助赞助渠道暂未开启。")
        return

    lines = [
        "💝 <b>无偿赞助 kmua</b>",
        "无偿赞助与付费买额度相互独立——无论金额大小（非垃圾广告/刷屏），到账后 kmua 都会在官方频道自动发一条专属鸣谢！",
        "",
    ]
    buttons: list[list[InlineKeyboardButton]] = []

    if (
        payment_service.is_afdian_ready()
        and app_config.payment_afdian_profile_url.strip()
    ):
        afdian_url = app_config.payment_afdian_profile_url.strip()
        lines.append(
            "• <b>爱发电</b>：前往爱发电主页任意金额发电（非购买杯型额度商品），留言备注会自动作为鸣谢寄语。"
        )
        buttons.append([InlineKeyboardButton("⚡ 前往爱发电赞助", url=afdian_url)])

    if payment_service.is_crypto_ready():
        trc20 = app_config.payment_trc20_address.strip()
        evm = app_config.payment_evm_address.strip()
        evm_chains = payment_chains.enabled_evm_chains()
        if trc20:
            lines.append(f"• <b>USDT-TRC20</b>（Tron）：<code>{html.escape(trc20)}</code>")
        if evm and evm_chains:
            chain_names = " / ".join(c.display_name for c in evm_chains)
            lines.append(
                f"• <b>USDC-EVM</b>（{html.escape(chain_names)}）：<code>{html.escape(evm)}</code>"
            )
        if trc20 or (evm and evm_chains):
            lines.append(
                "\n链上直接向上述地址转账（不通过 /buy 下单）会自动识别为无偿赞助并在确认后发频道鸣谢。"
            )

    await message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


@Client.on_message(filters.command("buy"), group=0)
async def buy_command(client: Client, message: Message) -> None:
    if not message.from_user or not message.chat:
        return
    if not _has_any_payment_channel():
        await message.reply_text("额度自助购买暂未开启。")
        return

    if message.chat.type in GROUP_CHAT_TYPES:
        bot_username = client.me.username if client.me else None
        if not bot_username:
            await message.reply_text("请私聊我发送 /buy 购买 AI 额度。")
            return
        chat_id = message.chat.id
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "💳 给本群共享额度池充值",
                        url=f"https://t.me/{bot_username}?start=buy_chat_{chat_id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "👤 给自己个人账户充值",
                        url=f"https://t.me/{bot_username}?start=buy",
                    )
                ],
            ]
        )
        await message.reply_text(
            "为保护订单与付款信息隐私，请点击下方按钮前往私聊完成充值：",
            reply_markup=markup,
        )
        return

    await show_buy_menu(client, message)


@Client.on_message(filters.command("donate"), group=0)
async def donate_command(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    await show_donate_info(client, message)


@Client.on_message(filters.command("claim") & filters.private, group=0)
async def claim_command(client: Client, message: Message) -> None:
    if not message.from_user:
        return
    if not payment_service.is_afdian_ready():
        await message.reply_text("额度自助认领暂未开启。")
        return
    args = (message.text or "").split()[1:]
    if not args:
        await message.reply_text(
            "用法：<code>/claim &lt;爱发电订单号&gt; [群ID]</code>\n"
            "如果你没有通过 /buy 下单而直接在爱发电购买了额度商品，可凭爱发电订单号在此提交认领（需管理员确认后发放）；"
            "加上群 ID（如 <code>-100123456</code>）可直接充进对应群聊共享池。",
            parse_mode=ParseMode.HTML,
        )
        return

    trade_no = args[0].strip()
    target_scope = database.SCOPE_USER
    target_id = message.from_user.id
    if len(args) >= 2:
        raw_target = args[1].strip()
        parsed_tid = _parse_negative_int(raw_target)
        if parsed_tid is None:
            await message.reply_text("第二个参数必须是有效的群聊 ID（负数，例如 -100...）。")
            return
        target_id = parsed_tid
        db_chat = await database.get_chat_by_id(target_id)
        if db_chat is None:
            await message.reply_text("未找到该群聊记录，请确认 Bot 在该群内且群 ID 正确。")
            return
        target_scope = database.SCOPE_CHAT

    res = await payment_service.claim_afdian_order_by_user(
        out_trade_no=trade_no,
        payer_user_id=message.from_user.id,
        target_scope=target_scope,
        target_id=target_id,
    )
    # Success also replies here: the DM receipt may fail if the user blocked the bot.
    await message.reply_text(res.message)


async def _validate_buy_callback(
    cq: CallbackQuery, scope: str, target_id: int
) -> bool:
    if not _has_any_payment_channel():
        await cq.answer("额度自助购买暂未开启。", show_alert=True)
        return False
    if scope == database.SCOPE_USER and target_id != cq.from_user.id:
        await cq.answer("只能操作自己的充值菜单。", show_alert=True)
        return False
    if scope == database.SCOPE_CHAT:
        if target_id >= 0 or await database.get_chat_by_id(target_id) is None:
            await cq.answer("未找到目标群聊记录，请从目标群内重新点击充值按钮。", show_alert=True)
            return False
    return True


@Client.on_callback_query(filters.regex(r"^pay_menu:(user|chat):(-?\d+)$"))
async def cb_pay_menu(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    _, scope, raw_tid = cq.data.split(":")
    target_id = int(raw_tid)
    if not await _validate_buy_callback(cq, scope, target_id):
        return
    text, markup = await render_buy_menu(
        payer_user_id=cq.from_user.id, target_scope=scope, target_id=target_id
    )
    await _safe_edit_text(cq.message, text, parse_mode=ParseMode.HTML, reply_markup=markup)
    await cq.answer()


@Client.on_callback_query(filters.regex(r"^pay_plan:(user|chat):(-?\d+):([A-Za-z0-9_-]+)$"))
async def cb_pay_plan(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    _, scope, raw_tid, plan_id = cq.data.split(":")
    target_id = int(raw_tid)
    if not await _validate_buy_callback(cq, scope, target_id):
        return
    plan = payment_service.get_credit_plan(plan_id)
    if plan is None:
        await cq.answer("该档位不存在或已下架。", show_alert=True)
        return

    target_desc = await _target_label(scope, target_id)
    rows: list[list[InlineKeyboardButton]] = []
    price_parts: list[str] = []
    if payment_service.is_plan_afdian_ready(plan):
        price_parts.append(f"¥{plan.cny_price}")
        rows.append(
            [
                InlineKeyboardButton(
                    f"⚡ 爱发电（¥{plan.cny_price}）",
                    callback_data=f"pay_go:{scope}:{target_id}:{plan.id}:afdian:-",
                )
            ]
        )
    if payment_service.is_plan_crypto_ready(plan):
        price_parts.append(f"${plan.usd_price}")
        if app_config.payment_trc20_address.strip():
            rows.append(
                [
                    InlineKeyboardButton(
                        f"💎 USDT-TRC20（${plan.usd_price}）",
                        callback_data=f"pay_go:{scope}:{target_id}:{plan.id}:trc20_usdt:tron",
                    )
                ]
            )
        evm_chains = payment_chains.enabled_evm_chains()
        if evm_chains:
            row: list[InlineKeyboardButton] = []
            for ch in evm_chains:
                row.append(
                    InlineKeyboardButton(
                        f"🔵 USDC-{ch.display_name}",
                        callback_data=f"pay_go:{scope}:{target_id}:{plan.id}:evm_usdc:{ch.key}",
                    )
                )
                if len(row) == 2:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)

    if not rows:
        await cq.answer("该档位暂无可用支付方式。", show_alert=True)
        return

    rows.append(
        [
            InlineKeyboardButton(
                "⬅️ 返回选择杯型",
                callback_data=f"pay_menu:{scope}:{target_id}",
            )
        ]
    )
    price_line = f"• 价格：<code>{html.escape(' / '.join(price_parts))}</code>\n" if price_parts else ""
    text = (
        f"💳 <b>确认购买：{html.escape(plan.name)}</b>\n"
        f"• 额度：<code>+{plan.credits:,}</code> Credits\n"
        f"{price_line}"
        f"• 充值账户：{html.escape(target_desc)}\n\n"
        "请选择支付方式："
    )
    await _safe_edit_text(
        cq.message, text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows)
    )
    await cq.answer()


@Client.on_callback_query(
    filters.regex(
        r"^pay_go:(user|chat):(-?\d+):([A-Za-z0-9_-]+):(afdian|trc20_usdt|evm_usdc):([A-Za-z0-9_-]+)$"
    )
)
async def cb_pay_go(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    _, scope, raw_tid, plan_id, provider, chain_arg = cq.data.split(":")
    target_id = int(raw_tid)
    if not await _validate_buy_callback(cq, scope, target_id):
        return
    chain = None if chain_arg == "-" else chain_arg
    try:
        order, checkout_url = await payment_service.create_credits_order(
            plan_id=plan_id,
            provider=provider,
            payer_user_id=cq.from_user.id,
            target_scope=scope,
            target_id=target_id,
            chain=chain,
        )
    except ValueError as e:
        # `create_credits_order` raises ValueError with user-facing copy only.
        await cq.answer(str(e)[:180], show_alert=True)
        return
    except Exception as e:
        logger.warning(
            f"payments: create_credits_order failed for user {cq.from_user.id}: "
            f"{e.__class__.__name__}: {e}"
        )
        await cq.answer("创建订单失败，请稍后再试。", show_alert=True)
        return

    plan = payment_service.get_credit_plan(plan_id)
    plan_name = plan.name if plan is not None else plan_id
    target_desc = await _target_label(scope, target_id)

    if provider == database.PROVIDER_AFDIAN:
        has_direct_binding = payment_afdian.checkout_url_has_order_binding(checkout_url)
        lines = [
            f"⚡ <b>爱发电订单已创建</b>（{html.escape(plan_name)} · +{order.credits:,} Credits）",
            f"• 订单编号：<code>{order.order_no}</code>",
            f"• 充值账户：{html.escape(target_desc)}",
            f"• 金额：<code>¥{html.escape(order.expected_amount)}</code>",
            "",
        ]
        if has_direct_binding:
            lines.append(
                "点击下方按钮前往爱发电支付，付款后自动到账（若延迟未到账可发 <code>/claim &lt;爱发电订单号&gt;</code> 补领）。"
            )
        else:
            lines.append(
                f"请前往爱发电购买对应档位，并在备注填写 <code>{order.order_no}</code>；付款后若未自动到账，可发送 <code>/claim &lt;爱发电订单号&gt;</code> 自助领取。"
            )
        buttons: list[list[InlineKeyboardButton]] = []
        if checkout_url:
            buttons.append([InlineKeyboardButton("⚡ 前往爱发电支付", url=checkout_url)])
        buttons.append(
            [
                InlineKeyboardButton(
                    "❌ 取消订单", callback_data=f"pay_cancel:{order.order_no}"
                )
            ]
        )
        await _safe_edit_text(
            cq.message,
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        await cq.answer("订单已创建")
        return

    chain_label = (
        "Tron (TRC20)"
        if provider == database.PROVIDER_TRC20_USDT
        else f"{payment_service.format_evm_chain_label(chain or '')} (ERC20)"
    )
    lines = [
        f"💎 <b>链上支付订单已创建</b>（{html.escape(plan_name)} · +{order.credits:,} Credits）",
        f"• 订单编号：<code>{order.order_no}</code>",
        f"• 充值账户：{html.escape(target_desc)}",
        f"• 网络与币种：<b>{html.escape(order.currency)} · {html.escape(chain_label)}</b>",
        f"• <b>精确转账金额</b>（点击复制）：<code>{html.escape(order.expected_amount)}</code> {html.escape(order.currency)}",
        f"• <b>收款地址</b>（点击复制）：<code>{html.escape(order.pay_address or '')}</code>",
        "",
        f"⚠️ 请务必在 <b>{app_config.payment_order_ttl_minutes} 分钟内</b>、按上述<b>完整 4 位小数金额</b>转入对应网络，链上确认后自动秒到账。",
    ]
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "❌ 取消订单", callback_data=f"pay_cancel:{order.order_no}"
                )
            ]
        ]
    )
    await _safe_edit_text(
        cq.message, "\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=markup
    )
    await cq.answer("订单已创建")


@Client.on_callback_query(filters.regex(r"^pay_cancel:(KM[0-9A-F]{10})$"))
async def cb_pay_cancel(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    order_no = cq.data.split(":", 1)[1]
    cancelled = await database.cancel_payment_order(order_no, cq.from_user.id)
    if cancelled:
        await _safe_edit_text(
            cq.message, f"已取消订单 <code>{order_no}</code>。", parse_mode=ParseMode.HTML
        )
        await cq.answer("已取消")
    else:
        await cq.answer("订单已结束或无法取消。", show_alert=True)


@Client.on_callback_query(filters.regex(r"^pay_credit:(approve|reject):(\d+)$"))
async def cb_pay_credit_review(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    if cq.from_user.id not in app_config.owners:
        await cq.answer("仅 Owner 可操作。", show_alert=True)
        return
    _, action, raw_id = cq.data.split(":")
    record_id = int(raw_id)
    try:
        result = await payment_service.owner_resolve_credits_review(record_id, action)
    except Exception as e:
        logger.warning(
            f"payments: owner credits review {action} on #{record_id} failed: "
            f"{e.__class__.__name__}: {e}"
        )
        await cq.answer(f"处理失败: {e.__class__.__name__}", show_alert=True)
        return
    if result.ok or result.finalized:
        prefix = "✅" if result.ok else "ℹ️"
        await _safe_edit_text(
            cq.message,
            f"{cq.message.text or ''}\n\n—\n{prefix} 处理结果：{result.message}",
            reply_markup=None,
        )
        await cq.answer(result.message[:180])
    else:
        await cq.answer(result.message[:180], show_alert=True)


@Client.on_callback_query(
    filters.regex(r"^pay_review:(approve|approve_no_note|ignore):(\d+)$")
)
async def cb_pay_review(client: Client, cq: CallbackQuery) -> None:
    if not cq.from_user or not cq.message or not cq.data:
        return
    if cq.from_user.id not in app_config.owners:
        await cq.answer("仅 Owner 可操作。", show_alert=True)
        return
    _, action, raw_id = cq.data.split(":")
    record_id = int(raw_id)
    try:
        result = await payment_service.owner_resolve_donation_review(record_id, action)
    except Exception as e:
        logger.warning(
            f"payments: owner review action {action} on #{record_id} failed: "
            f"{e.__class__.__name__}: {e}"
        )
        await cq.answer(f"处理失败: {e.__class__.__name__}", show_alert=True)
        return
    if result.ok or result.finalized:
        prefix = "✅" if result.ok else "ℹ️"
        await _safe_edit_text(
            cq.message,
            f"{cq.message.text or ''}\n\n—\n{prefix} 处理结果：{result.message}",
            reply_markup=None,
        )
        await cq.answer(result.message[:180])
    else:
        await cq.answer(result.message[:180], show_alert=True)
