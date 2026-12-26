"""Telegram Bot interactive Greenhouse UI: Shop, Bag, Crafting, Herbarium, Buffs & Group Gifting."""

from __future__ import annotations

import html

from pyrogram import enums, errors, filters, types
from pyrogram.client import Client

from kmua import database, gift
from kmua import enums as kmua_enums
from kmua.config import app_config
from kmua.economy import service as economy_service
from kmua.gift import service as gift_service

_BAG_PAGE_SIZE = 5
_SYSTEM_USER_IDS = frozenset(
    {
        kmua_enums.ChatID.ANONYMOUS_ADMIN,
        kmua_enums.ChatID.SERVICE_CHAT,
        kmua_enums.ChatID.FAKE_CHANNEL,
    }
)


def _is_human_tg_user(user: types.User | None) -> bool:
    return bool(
        user is not None
        and not user.is_bot
        and user.id is not None
        and user.id > 0
        and user.id not in _SYSTEM_USER_IDS
    )


async def _safe_edit(
    callback_query: types.CallbackQuery,
    text: str,
    reply_markup: types.InlineKeyboardMarkup | None = None,
) -> None:
    """Edit callback message, ignoring MessageNotModified on repeated taps."""
    try:
        await callback_query.edit_message_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except errors.MessageNotModified:
        pass


def _nav_rows(user_id: int, active: str) -> list[list[types.InlineKeyboardButton]]:
    tabs = [
        ("shop", "🛒 商店"),
        ("bag", "🎒 背包"),
        ("craft", "⚗️ 合成"),
        ("book", "📖 图鉴"),
        ("buffs", "✨ 效果"),
    ]
    row1 = [
        types.InlineKeyboardButton(
            f"·{label}·" if key == active else label,
            callback_data=f"gh:{user_id}:{key}:0",
        )
        for key, label in tabs
    ]
    row2 = [
        types.InlineKeyboardButton(
            "·🪙 赚币·" if active == "earn" else "🪙 赚币",
            callback_data=f"gh:{user_id}:earn:0",
        ),
        types.InlineKeyboardButton(
            "·🏆 成就·" if active == "miles" else "🏆 成就",
            callback_data=f"gh:{user_id}:miles:0",
        ),
        types.InlineKeyboardButton(
            "离开", callback_data="delete_callback_query_message"
        ),
    ]
    return [row1, row2]


async def _render_shop(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    cfg = await database.get_user_config(user_id)
    pity = await gift_service.get_pity_count(user_id)
    coins = cfg.coins
    base_aff = int(cfg.affection)
    discount_rate, discount_label = gift.get_shop_discount(base_aff)
    shop_items = gift.list_shop_gifts()

    lines = [
        "🛒 <b>礼物商店</b>",
        f"硬币余额: <code>{coins}</code> | 高阶保底: <code>{pity}/{gift.PITY_HARD_CAP + 1}</code>（满 8 必出仪花及以上）",
    ]
    if discount_label:
        lines.append(f"🏷️ 当前享 <b>{discount_label}</b>")
    lines.append("")
    for item in shop_items:
        eff_price = gift.compute_gift_price(item, base_aff)
        can_buy = "✅" if coins >= eff_price else "🔒"
        cat = gift.CATEGORY_DISPLAY_NAMES.get(item.category, "")
        price_str = (
            f"<s>{item.price}</s> <code>{eff_price}</code> 币"
            if discount_rate < 1.0
            else f"<code>{eff_price}</code> 币"
        )
        lines.append(
            f"{can_buy} {item.emoji} <b>{gift.get_display_name(item.id)}</b> "
            f"[{cat}] — {price_str}"
        )
    lines.append("\n点下面按钮看详情和效果：")

    buttons: list[list[types.InlineKeyboardButton]] = []
    row: list[types.InlineKeyboardButton] = []
    for item in shop_items:
        row.append(
            types.InlineKeyboardButton(
                f"{item.emoji} {gift.get_display_name(item.id)}",
                callback_data=f"gh:{user_id}:view:{item.id}",
            )
        )
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.extend(_nav_rows(user_id, "shop"))
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_shop_detail(
    user_id: int, gift_id: gift.GiftID
) -> tuple[str, types.InlineKeyboardMarkup]:
    item = gift.get_gift_by_id(gift_id)
    cfg = await database.get_user_config(user_id)
    coins = cfg.coins
    base_aff = int(cfg.affection)
    eff_price = gift.compute_gift_price(item, base_aff)
    discount_rate, discount_label = gift.get_shop_discount(base_aff)
    name = gift.get_display_name(gift_id)
    cat = gift.CATEGORY_DISPLAY_NAMES.get(item.category, "")
    affordable = coins >= eff_price
    after_coins = coins - eff_price

    lines = [
        f"{item.emoji} <b>{name}</b>  [{cat}]",
        f"<i>{html.escape(item.description)}</i>",
        "",
        f"• 效果: {html.escape(item.comment)}",
    ]
    if item.effect_scaling:
        lines.append(f"• 品阶加成: {html.escape(item.effect_scaling)}")
    if discount_rate < 1.0 and discount_label:
        lines.append(
            f"• 价格: <s>{item.price}</s> <code>{eff_price}</code> 币"
            f"（{discount_label} | 当前余额: <code>{coins}</code>）"
        )
    else:
        lines.append(f"• 价格: <code>{eff_price}</code> 币（当前余额: <code>{coins}</code>）")
    if affordable:
        lines.append(f"• 购后余额: <code>{after_coins}</code> 币，品质随机（🌱凡芽～🌺禁华）")
    else:
        lines.append(f"• 还差 <code>{eff_price - coins}</code> 币")

    action_row: list[types.InlineKeyboardButton] = []
    if affordable and item.purchasable:
        action_row.append(
            types.InlineKeyboardButton(
                f"确认购买 ({eff_price} 币)",
                callback_data=f"gh:{user_id}:buy:{gift_id}",
            )
        )
    action_row.append(
        types.InlineKeyboardButton("返回商店", callback_data=f"gh:{user_id}:shop:0")
    )
    buttons = [action_row, *_nav_rows(user_id, "shop")]
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_bag(
    user_id: int, offset: int = 0
) -> tuple[str, types.InlineKeyboardMarkup]:
    offset = max(0, offset)
    total = await database.count_user_gifts(user_id, sent=False)
    if total > 0 and offset >= total:
        offset = max(0, ((total - 1) // _BAG_PAGE_SIZE) * _BAG_PAGE_SIZE)
    items = await database.get_user_gifts(
        user_id, sent=False, offset=offset, limit=_BAG_PAGE_SIZE
    )

    lines = [f"🎒 <b>我的礼物背包</b>（共 {total} 件未送出）"]
    buttons: list[list[types.InlineKeyboardButton]] = []
    if not items:
        lines.append("\n背包里还没有礼物，去「🛒 商店」挑一件吧。")
    else:
        lines.append("点击「送出」送给咱触发效果，或点击「♻️ 回收」折价换回硬币：\n")
        pick_row: list[types.InlineKeyboardButton] = []
        recycle_row: list[types.InlineKeyboardButton] = []
        source_badge = {
            "craft": " [升阶]",
            "hybrid": " [合成]",
            "transfer": " [获赠]",
            "waifu": " [今日老婆]",
            "bottle": " [漂流瓶]",
            "bot_gift": " [回礼]",
            "checkin": " [连签]",
        }
        for idx, g in enumerate(items, start=offset + 1):
            label = gift_service.format_gift_label(g.gift_id, g.rarity)
            tag = source_badge.get(getattr(g, "source", "shop"), "")
            refund = gift_service.compute_recycle_value(g)
            lines.append(f"<b>{idx}.</b> {label}{tag}（回收 +{refund} 币）")
            pick_row.append(
                types.InlineKeyboardButton(
                    f"送出 {idx}",
                    callback_data=f"gh:{user_id}:send:{g.id}:{offset}",
                )
            )
            recycle_row.append(
                types.InlineKeyboardButton(
                    f"♻️ {idx}",
                    callback_data=f"gh:{user_id}:rc:{g.id}:{offset}",
                )
            )
        buttons.append(pick_row)
        buttons.append(recycle_row)
        if total > _BAG_PAGE_SIZE:
            nav_page: list[types.InlineKeyboardButton] = []
            if offset > 0:
                nav_page.append(
                    types.InlineKeyboardButton(
                        "⬅️ 上一页",
                        callback_data=f"gh:{user_id}:bag:{max(0, offset - _BAG_PAGE_SIZE)}",
                    )
                )
            if offset + _BAG_PAGE_SIZE < total:
                nav_page.append(
                    types.InlineKeyboardButton(
                        "下一页 ➡️",
                        callback_data=f"gh:{user_id}:bag:{offset + _BAG_PAGE_SIZE}",
                    )
                )
            if nav_page:
                buttons.append(nav_page)

    buttons.extend(_nav_rows(user_id, "bag"))
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_recycle_confirm(
    user_id: int, gift_db_id: int, offset: int
) -> tuple[str, types.InlineKeyboardMarkup]:
    g = await database.get_gift_by_db_id(gift_db_id)
    if g is None or g.owner_id != user_id or g.sent_to_bot:
        return await _render_bag(user_id, offset=offset)
    label = gift_service.format_gift_label(g.gift_id, g.rarity)
    refund = gift_service.compute_recycle_value(g)
    text = (
        "♻️ <b>确认回收礼物？</b>\n\n"
        f"• 物品：{label}\n"
        f"• 回收可得：<code>+{refund}</code> 硬币\n\n"
        "<i>回收后该礼物将从背包移除（已解锁的图鉴记录保留）。</i>"
    )
    buttons = [
        [
            types.InlineKeyboardButton(
                f"✅ 确认回收 (+{refund} 币)",
                callback_data=f"gh:{user_id}:rcok:{g.id}:{offset}",
            ),
            types.InlineKeyboardButton(
                "取消",
                callback_data=f"gh:{user_id}:bag:{offset}",
            ),
        ],
        *_nav_rows(user_id, "bag"),
    ]
    return text, types.InlineKeyboardMarkup(buttons)


async def _render_craft(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    upgrades, hybrids = await gift_service.list_craft_options(user_id)
    lines = [
        "⚗️ <b>礼物合成</b>",
        "• <b>3 合 1 升阶</b>：3 件同种同品质礼物 → 1 件更高品质（最高🌺禁华）",
        "• <b>稀有合成</b>：2 件仪花及以上指定礼物 → 合成限定✨夜光花（25% 概率多升 1 阶）",
        "",
    ]
    buttons: list[list[types.InlineKeyboardButton]] = []

    if upgrades:
        lines.append("<b>可升阶的礼物：</b>")
        for opt in upgrades[:6]:
            lines.append(
                f"• {opt.emoji} {opt.display_name}：{opt.from_rarity_name}×3 → "
                f"<b>{opt.to_rarity_name}</b>（现有 {opt.owned_count}）"
            )
            buttons.append(
                [
                    types.InlineKeyboardButton(
                        f"⬆️ 升阶 {opt.emoji}{opt.display_name} ({opt.from_rarity_name}→{opt.to_rarity_name})",
                        callback_data=f"gh:{user_id}:up:{opt.gift_id}:{opt.from_rarity}",
                    )
                ]
            )
    else:
        lines.append("<i>暂时没有凑齐 3 件相同的礼物可以升阶。</i>")

    lines.append("\n<b>稀有合成配方：</b>")
    for h in hybrids:
        status = "✅ 可合成" if h.craftable else "⏳ 缺少仪花+材料"
        lines.append(
            f"• <b>{h.recipe.name}</b>（{h.ingredient_a_name} + {h.ingredient_b_name} → "
            f"{h.result_emoji}{h.result_display_name}）{status}"
        )
        if h.craftable:
            buttons.append(
                [
                    types.InlineKeyboardButton(
                        f"✨ 合成 {h.result_display_name}（{h.recipe.name}）",
                        callback_data=f"gh:{user_id}:hyb:{h.recipe.id}",
                    )
                ]
            )

    buttons.extend(_nav_rows(user_id, "craft"))
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_herbarium(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    entries = await gift_service.get_herbarium(user_id)
    unlocked = sum(1 for e in entries if e.unlocked)
    lines = [f"📖 <b>礼物图鉴</b>（已收集 {unlocked}/{len(entries)}）\n"]
    for e in entries:
        if e.unlocked:
            badge = f"{gift.get_rarity_emoji(e.max_rarity)}{e.max_rarity_name}"
            lines.append(
                f"{e.emoji} <b>{e.display_name}</b> | 最高: {badge} | "
                f"背包 {e.in_bag} · 已送 {e.sent_count}"
            )
        else:
            hint = "（合成限定）" if not e.purchasable else f"（商店 {e.price} 币）"
            lines.append(f"❔ <b>？？？</b> {hint}")
    buttons = _nav_rows(user_id, "book")
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_earn(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    ov = await economy_service.get_earn_overview(user_id)
    checkin_line = (
        f"✅ 今日已打卡（当前连签 <b>{ov.streak}/7</b> 天，明天可得 <code>+{ov.next_checkin_reward}</code> 币）"
        if ov.checked_in_today
        else f"📅 今日未打卡（点击立即领 <code>+{ov.next_checkin_reward}</code> 币，满 7 天额外送小礼物！）"
    )
    lines = [
        f"🪙 <b>赚币中心</b>（当前余额: <code>{ov.coins}</code> 币）",
        "",
        "<b>一、每日主动打卡</b>",
        checkin_line,
        "",
        f"<b>二、今日轻任务</b>（完成任意 {economy_service.FULL_CLEAR_REQUIRED} 项即可领全勤加赠 <code>+{economy_service.FULL_CLEAR_BONUS}</code> 币）",
    ]
    for qs in ov.quests:
        if qs.claimed:
            icon = "☑️"
            tail = "已领取"
        elif qs.completed:
            icon = "✅"
            tail = f"<b>可领 +{qs.quest.reward} 币</b>"
        else:
            icon = "▫️"
            tail = f"{qs.progress}/{qs.quest.target}（+{qs.quest.reward} 币）"
        lines.append(f"{icon} {qs.quest.title} — {tail}")
        if not qs.completed:
            lines.append(f"    <i>{qs.quest.hint}</i>")

    fc_text = (
        "☑️ 全勤加赠已领取"
        if ov.full_clear_claimed
        else (
            f"✅ 全勤加赠可领 <code>+{economy_service.FULL_CLEAR_BONUS}</code> 币！"
            if ov.full_clear_ready
            else f"▫️ 全勤加赠：{ov.completed_quest_count}/{economy_service.FULL_CLEAR_REQUIRED}（+{economy_service.FULL_CLEAR_BONUS} 币）"
        )
    )
    lines.append(fc_text)
    qquiz_tip = (
        f"群里或私聊发 <code>/qquiz</code> 玩「语录猜作者」（每日最多领奖 {app_config.coin_qquiz_daily_limit} 次）；"
        if app_config.coin_qquiz_reward > 0 and app_config.coin_qquiz_daily_limit > 0
        else "群里或私聊发 <code>/qquiz</code> 玩「语录猜作者」；"
    )
    lines.append(
        f"\n💡 <b>其他主动赚币</b>：{qquiz_tip}"
        "或在「🎒 背包」回收不需要的礼物换回硬币。"
    )
    if ov.claimable_milestone_count > 0:
        lines.append(
            f"🏆 你有 <b>{ov.claimable_milestone_count}</b> 项一次性成就可领（共 <code>+{ov.claimable_milestone_coins}</code> 币）！"
        )

    buttons: list[list[types.InlineKeyboardButton]] = []
    action_row: list[types.InlineKeyboardButton] = []
    if not ov.checked_in_today:
        action_row.append(
            types.InlineKeyboardButton(
                f"📅 今日打卡 (+{ov.next_checkin_reward} 币)",
                callback_data=f"gh:{user_id}:checkin:0",
            )
        )
    if ov.claimable_quest_coins > 0:
        action_row.append(
            types.InlineKeyboardButton(
                f"🎁 领任务奖 (+{ov.claimable_quest_coins} 币)",
                callback_data=f"gh:{user_id}:qclaim:0",
            )
        )
    if action_row:
        buttons.append(action_row)
    if ov.claimable_milestone_coins > 0:
        buttons.append(
            [
                types.InlineKeyboardButton(
                    f"🏆 领成就赏金 (+{ov.claimable_milestone_coins} 币)",
                    callback_data=f"gh:{user_id}:mclaim:0",
                )
            ]
        )
    buttons.extend(_nav_rows(user_id, "earn"))
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_milestones(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    statuses = await economy_service.get_milestones_status(user_id)
    claimed_cnt = sum(1 for s in statuses if s.claimed)
    claimable = [s for s in statuses if s.unlocked and not s.claimed]
    claimable_coins = sum(s.milestone.reward for s in claimable)

    lines = [
        f"🏆 <b>图鉴与玩法成就</b>（已领取 {claimed_cnt}/{len(statuses)}）",
        "每项成就每账号永久仅可领取一次：\n",
    ]
    for s in statuses:
        m = s.milestone
        if s.claimed:
            icon = "☑️"
            tail = "已领取"
        elif s.unlocked:
            icon = "🎁"
            tail = f"<b>可领 +{m.reward} 币</b>"
        else:
            icon = "🔒"
            tail = f"+{m.reward} 币"
        lines.append(f"{icon} <b>{m.title}</b>（{m.description}）— {tail}")

    buttons: list[list[types.InlineKeyboardButton]] = []
    if claimable_coins > 0:
        buttons.append(
            [
                types.InlineKeyboardButton(
                    f"🎉 一键领取全部成就 (+{claimable_coins} 币)",
                    callback_data=f"gh:{user_id}:mclaim:1",
                )
            ]
        )
    buttons.extend(_nav_rows(user_id, "miles"))
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_buffs(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    overview = await gift_service.get_gift_overview(user_id)
    lines = ["✨ <b>当前生效的效果</b>\n"]
    if overview.active_buffs:
        for b in overview.active_buffs:
            mins = max(1, b.remaining_seconds // 60)
            lines.append(f"• <b>{html.escape(b.name)}</b>：{html.escape(b.summary)}（剩余约 {mins} 分钟）")
    else:
        lines.append("<i>当前没有生效中的礼物效果。</i>")

    if overview.recent_gift is not None:
        rg = overview.recent_gift
        lines.append(
            f"\n🎁 <b>最近送给咱的礼物</b>：{rg.rarity_name}·{rg.emoji}{rg.display_name}"
        )

    lines.append(
        f"\n📊 余额: <code>{overview.coins}</code> 币 | "
        f"图鉴: <code>{overview.unlocked_count}/{overview.total_species}</code> | "
        f"保底: <code>{overview.pity_count}/{overview.pity_hard_cap}</code>"
    )
    buttons = _nav_rows(user_id, "buffs")
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


async def _render_transfer_panel(
    from_user_id: int, to_user_id: int, to_name: str, offset: int = 0
) -> tuple[str, types.InlineKeyboardMarkup]:
    offset = max(0, offset)
    total = await database.count_user_gifts(from_user_id, sent=False)
    if total > 0 and offset >= total:
        offset = max(0, ((total - 1) // _BAG_PAGE_SIZE) * _BAG_PAGE_SIZE)
    items = await database.get_user_gifts(
        from_user_id, sent=False, offset=offset, limit=_BAG_PAGE_SIZE
    )
    lines = [
        f"🎁 <b>送礼物给 {html.escape(to_name)}</b>",
        "选一件背包里的礼物送给对方（送出 🦋双生花 时双方各得硬币奖励）：\n",
    ]
    buttons: list[list[types.InlineKeyboardButton]] = []
    if not items:
        lines.append("<i>背包里没有可转赠的礼物，先去私聊 /buygift 买一件吧。</i>")
    else:
        pick_row: list[types.InlineKeyboardButton] = []
        for idx, g in enumerate(items, start=offset + 1):
            label = gift_service.format_gift_label(g.gift_id, g.rarity)
            lines.append(f"<b>{idx}.</b> {label}")
            pick_row.append(
                types.InlineKeyboardButton(
                    f"赠出 {idx}",
                    callback_data=f"gh:{from_user_id}:xfer:{g.id}:{to_user_id}",
                )
            )
        buttons.append(pick_row)
        if total > _BAG_PAGE_SIZE:
            nav_page: list[types.InlineKeyboardButton] = []
            if offset > 0:
                nav_page.append(
                    types.InlineKeyboardButton(
                        "⬅️ 上一页",
                        callback_data=f"gh:{from_user_id}:xpage:{to_user_id}:{max(0, offset - _BAG_PAGE_SIZE)}",
                    )
                )
            if offset + _BAG_PAGE_SIZE < total:
                nav_page.append(
                    types.InlineKeyboardButton(
                        "下一页 ➡️",
                        callback_data=f"gh:{from_user_id}:xpage:{to_user_id}:{offset + _BAG_PAGE_SIZE}",
                    )
                )
            if nav_page:
                buttons.append(nav_page)

    buttons.append(
        [
            types.InlineKeyboardButton(
                "取消", callback_data="delete_callback_query_message"
            )
        ]
    )
    return "\n".join(lines), types.InlineKeyboardMarkup(buttons)


@Client.on_message(filters.command(["checkin", "tasks"]), group=1)
async def checkin_command(client: Client, message: types.Message) -> None:
    user = message.from_user
    if not _is_human_tg_user(user) or message.chat is None:
        return
    assert user is not None and user.id is not None
    if not await database.get_user_by_id(user.id):
        await database.upsert_user(user)

    cmd = (message.command[0].lower() if message.command else "checkin")
    if message.chat.type == enums.ChatType.PRIVATE:
        notice = ""
        if cmd == "checkin":
            res = await economy_service.daily_checkin(user.id)
            if not res.already_checked_in:
                gift_line = ""
                if res.bonus_gift is not None:
                    label = gift_service.format_gift_label(
                        res.bonus_gift.gift_id, res.bonus_gift.rarity
                    )
                    gift_line = f"\n🎁 满 7 天连签加赠：{label}（已放入背包）！"
                notice = (
                    f"🎉 <b>打卡成功！</b>连签 <b>{res.streak}/7</b> 天，"
                    f"获得 <code>+{res.coins_granted}</code> 硬币！{gift_line}\n\n"
                )
        text, markup = await _render_earn(user.id)
        await message.reply_text(
            f"{notice}{text}",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=markup,
        )
        return

    # Group chat: keep reply concise and link to DM for full earn/quest panel.
    if cmd == "tasks":
        ov = await economy_service.get_earn_overview(user.id)
        reply_text = (
            f"🪙 今日任务进度：已完成 <b>{ov.completed_quest_count}/{len(ov.quests)}</b> 项"
            f"（余额 <code>{ov.coins}</code> 币）。\n"
            "点击下方按钮前往私聊查看详情并一键领奖~"
        )
    else:
        res = await economy_service.daily_checkin(user.id)
        if res.already_checked_in:
            reply_text = (
                f"📅 你今天已经打过卡啦（当前连签 <b>{res.streak}/7</b> 天，余额 <code>{res.new_balance}</code> 币）。\n"
                "私聊发 /tasks 或 /gift 可查看每日轻任务和成就赏金~"
            )
        else:
            gift_line = ""
            if res.bonus_gift is not None:
                label = gift_service.format_gift_label(
                    res.bonus_gift.gift_id, res.bonus_gift.rarity
                )
                gift_line = f"\n🎁 满 7 天连签加赠：<b>{label}</b>（已放入背包）！"
            reply_text = (
                f"🎉 打卡成功！连签 <b>{res.streak}/7</b> 天，获得 <code>+{res.coins_granted}</code> 硬币"
                f"（当前余额 <code>{res.new_balance}</code> 币）！{gift_line}"
            )
    bot_username = client.me.username if client.me else None
    markup = (
        types.InlineKeyboardMarkup(
            [
                [
                    types.InlineKeyboardButton(
                        "🪙 打开私聊赚币中心",
                        url=f"https://t.me/{bot_username}?start=earn",
                    )
                ]
            ]
        )
        if bot_username
        else None
    )
    await message.reply_text(
        reply_text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=markup,
    )


@Client.on_message(filters.command("buygift") & filters.private, group=1)
async def buy_gift_command(client: Client, message: types.Message) -> None:
    del client
    user = message.from_user
    if user is None:
        return
    if not await database.get_user_by_id(user.id):
        return
    text, markup = await _render_shop(user.id)
    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=markup,
    )


@Client.on_message(filters.command("gift"), group=1)
async def gift_command(client: Client, message: types.Message) -> None:
    del client
    user = message.from_user
    if user is None or message.chat is None:
        return
    if not await database.get_user_by_id(user.id):
        return

    # Private chat -> open full Greenhouse panel.
    if message.chat.type == enums.ChatType.PRIVATE:
        text, markup = await _render_bag(user.id, offset=0)
        await message.reply_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=markup,
        )
        return

    # Group chat -> reply to another member to gift them a flower.
    replied = message.reply_to_message
    target = replied.from_user if replied and replied.from_user else None
    if target is None or target.is_bot or target.id == user.id:
        await message.reply_text(
            "在群里请<b>回复</b>想送礼的好友消息再发 /gift；\n"
            "要送给咱或买礼物，请私聊发 /gift 或 /buygift。",
            parse_mode=enums.ParseMode.HTML,
        )
        return
    target_db = await database.get_user_by_id(target.id)
    if target_db is None:
        await database.upsert_user(target)
    to_name = target.first_name or str(target.id)
    text, markup = await _render_transfer_panel(user.id, target.id, to_name, offset=0)
    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=markup,
    )


@Client.on_callback_query(filters.regex(r"^gh:(\d+):(.+)$"), group=0)
async def handle_greenhouse_callback(
    client: Client, callback_query: types.CallbackQuery
) -> None:
    data = str(callback_query.data or "")
    parts = data.split(":")
    if len(parts) < 4:
        return
    try:
        owner_id = int(parts[1])
    except ValueError:
        return
    if callback_query.from_user is None or callback_query.from_user.id != owner_id:
        await callback_query.answer("这不是你的礼物面板哦", show_alert=True)
        return

    action = parts[2]
    try:
        match action:
            case "shop":
                text, markup = await _render_shop(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "view":
                gid = gift.GiftID(parts[3])
                text, markup = await _render_shop_detail(owner_id, gid)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "buy":
                gid = gift.GiftID(parts[3])
                res = await gift_service.buy_gift(owner_id, gid)
                pity_tag = "（保底触发！）" if res.pity_triggered else ""
                await callback_query.answer(
                    f"获得 {gift.get_rarity_emoji(res.rarity)} {res.rarity_name}·"
                    f"{res.emoji}{res.display_name}{pity_tag}",
                    show_alert=True,
                )
                text, markup = await _render_shop_detail(owner_id, gid)
                await _safe_edit(callback_query, text, markup)
            case "bag":
                offset = int(parts[3]) if len(parts) > 3 else 0
                text, markup = await _render_bag(owner_id, offset=offset)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "send":
                gift_db_id = int(parts[3])
                offset = int(parts[4]) if len(parts) > 4 else 0
                res = await gift_service.send_gift_to_bot(owner_id, gift_db_id)
                await callback_query.answer(
                    f"已赠出 {res.rarity_name}·{res.emoji}{res.display_name}",
                    show_alert=False,
                )
                if res.detail and callback_query.message:
                    await callback_query.message.reply_text(res.detail)
                text, markup = await _render_bag(owner_id, offset=offset)
                await _safe_edit(callback_query, text, markup)
            case "craft":
                text, markup = await _render_craft(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "up":
                gid = gift.GiftID(parts[3])
                from_rarity = int(parts[4])
                minted = await gift_service.craft_upgrade(owner_id, gid, from_rarity)
                label = gift_service.format_gift_label(minted.gift_id, minted.rarity)
                await callback_query.answer(f"升阶成功！获得 {label}", show_alert=True)
                text, markup = await _render_craft(owner_id)
                await _safe_edit(callback_query, text, markup)
            case "hyb":
                recipe_id = parts[3]
                minted = await gift_service.craft_hybrid(owner_id, recipe_id)
                label = gift_service.format_gift_label(minted.gift_id, minted.rarity)
                await callback_query.answer(
                    f"合成成功！获得 {label}", show_alert=True
                )
                text, markup = await _render_craft(owner_id)
                await _safe_edit(callback_query, text, markup)
            case "book":
                text, markup = await _render_herbarium(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "buffs":
                text, markup = await _render_buffs(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "earn":
                text, markup = await _render_earn(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "miles":
                text, markup = await _render_milestones(owner_id)
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "checkin":
                res = await economy_service.daily_checkin(owner_id)
                if res.already_checked_in:
                    await callback_query.answer("今天已经打过卡啦~", show_alert=False)
                else:
                    extra = " + 满7天小礼物！" if res.bonus_gift is not None else ""
                    await callback_query.answer(
                        f"打卡成功！连签 {res.streak}/7 天，+{res.coins_granted} 币{extra}",
                        show_alert=True,
                    )
                text, markup = await _render_earn(owner_id)
                await _safe_edit(callback_query, text, markup)
            case "qclaim":
                qres = await economy_service.claim_all_completed_quests(owner_id)
                if qres.coins_granted > 0:
                    fc = "（含全勤加赠）" if qres.full_clear_claimed else ""
                    await callback_query.answer(
                        f"领取成功！获得 +{qres.coins_granted} 币{fc}",
                        show_alert=True,
                    )
                else:
                    await callback_query.answer("暂时没有可领取的已完成任务哦", show_alert=False)
                text, markup = await _render_earn(owner_id)
                await _safe_edit(callback_query, text, markup)
            case "mclaim":
                from_miles = len(parts) > 3 and parts[3] == "1"
                mres = await economy_service.claim_all_milestones(owner_id)
                if mres.coins_granted > 0:
                    await callback_query.answer(
                        f"解锁成就赏金！获得 +{mres.coins_granted} 币（{len(mres.claimed_titles)} 项）",
                        show_alert=True,
                    )
                else:
                    await callback_query.answer("暂时没有可领取的新成就哦", show_alert=False)
                text, markup = (
                    await _render_milestones(owner_id)
                    if from_miles
                    else await _render_earn(owner_id)
                )
                await _safe_edit(callback_query, text, markup)
            case "rc":
                gift_db_id = int(parts[3])
                offset = int(parts[4]) if len(parts) > 4 else 0
                text, markup = await _render_recycle_confirm(
                    owner_id, gift_db_id, offset
                )
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "rcok":
                gift_db_id = int(parts[3])
                offset = int(parts[4]) if len(parts) > 4 else 0
                rres = await gift_service.recycle_gift(owner_id, gift_db_id)
                await callback_query.answer(
                    f"已回收 {rres.rarity_name}·{rres.emoji}{rres.display_name}，获得 +{rres.coins_refunded} 币",
                    show_alert=True,
                )
                text, markup = await _render_bag(owner_id, offset=offset)
                await _safe_edit(callback_query, text, markup)
            case "xpage":
                to_user_id = int(parts[3])
                offset = int(parts[4])
                target_db = await database.get_user_by_id(to_user_id)
                to_name = target_db.full_name if target_db else str(to_user_id)
                text, markup = await _render_transfer_panel(
                    owner_id, to_user_id, to_name, offset=offset
                )
                await _safe_edit(callback_query, text, markup)
                await callback_query.answer()
            case "xfer":
                gift_db_id = int(parts[3])
                to_user_id = int(parts[4])
                res = await gift_service.transfer_gift(
                    owner_id, to_user_id, gift_db_id
                )
                sender_name = html.escape(
                    callback_query.from_user.first_name or str(owner_id)
                )
                target_db = await database.get_user_by_id(to_user_id)
                target_name = html.escape(
                    target_db.full_name if target_db else str(to_user_id)
                )
                label = gift_service.format_gift_label(res.gift.gift_id, res.rarity)
                if res.bonus_coins_each > 0:
                    bonus_line = f"\n🦋 双生花奖励：双方各得 <code>+{res.bonus_coins_each}</code> 硬币！"
                elif (
                    res.already_transferred
                    and res.gift.gift_id == str(gift.GiftID.MIRROR_BUTTERFLY)
                ):
                    bonus_line = "\n（该双生花已领取过首次转赠奖励，本次仅转赠）"
                else:
                    bonus_line = ""
                await callback_query.answer("送出成功！", show_alert=False)
                await _safe_edit(
                    callback_query,
                    f"🎁 <a href='tg://user?id={owner_id}'>{sender_name}</a> 送了 "
                    f"<a href='tg://user?id={to_user_id}'>{target_name}</a> 一件 "
                    f"<b>{label}</b>！{bonus_line}",
                )
                # Best-effort DM notice to recipient
                try:
                    await client.send_message(
                        to_user_id,
                        f"🎁 {sender_name} 在群里送了你一件 <b>{label}</b>，已放入你的背包！{bonus_line}",
                        parse_mode=enums.ParseMode.HTML,
                    )
                except Exception:
                    pass
            case _:
                await callback_query.answer("未知操作", show_alert=True)
    except ValueError as e:
        await callback_query.answer(_translate_gift_error(str(e)), show_alert=True)


def _translate_gift_error(message: str) -> str:
    mapping = {
        "Gift not found": "礼物未找到",
        "Gift is not purchasable": "该礼物无法直接购买，需要合成获得",
        "Not enough coins to buy gift": "硬币余额不足哦",
        "This is not your gift": "这不是你的礼物哦",
        "Gift was already sent": "这件礼物已经送过了哦",
        "Gift was already used or removed": "这件礼物已经被使用或回收啦",
        "User not found": "用户信息异常，请稍后再试",
        "Unknown gift": "收到了一件奇怪的礼物呢",
        "Cannot transfer a gift to yourself": "不能把礼物转赠给自己哦",
        "Daily gift transfer limit reached": "今天转赠或接收礼物次数已达上限，明天再来吧",
        "Recipient user not found": "对方还没有在系统里登记过",
        "This rarity cannot be upgraded further": "已经达到最高品质，无法继续升阶",
        "Missing required high-rarity flowers for hybridization": "缺少所需的仪花及以上材料",
    }
    if message in mapping:
        return mapping[message]
    if "Weekly credit" in message or "Daily credit" in message:
        return "本周 AI 额度兑换已达上限，下周再来吧"
    if "Daily gift permanent affection" in message:
        return "今天通过礼物获得的好感度已达上限，明天再送吧"
    if "Dawn bell herb cooldown" in message:
        return f"晓钟之草每天限用 1 次，冷却中 {message.split('active', 1)[-1].strip()}"
    if "currently disabled" in message:
        return "当前未开启礼物兑换 AI 额度功能"
    if "identical gifts" in message:
        return "需要 3 件同种同品质的礼物才能升阶"
    return message


# Legacy callback compatibility for pre-refactor messages still sitting in chats.
@Client.on_callback_query(filters.regex(r"^buygift:(\d+):(.+):(.+)$"), group=0)
async def handle_legacy_buygift_callback(
    client: Client, callback_query: types.CallbackQuery
) -> None:
    del client
    parts = str(callback_query.data or "").split(":")
    if len(parts) != 4:
        return
    try:
        owner_id = int(parts[1])
    except ValueError:
        return
    if callback_query.from_user is None or callback_query.from_user.id != owner_id:
        await callback_query.answer("这不是你的购买请求哦", show_alert=True)
        return
    text, markup = await _render_shop(owner_id)
    await _safe_edit(callback_query, text, markup)
    await callback_query.answer("礼物商店已更新！")


@Client.on_callback_query(filters.regex(r"^sendgift_page:.+$"), group=0)
async def handle_legacy_sendgift_page_callback(
    client: Client, callback_query: types.CallbackQuery
) -> None:
    del client
    if callback_query.from_user is None:
        return
    parts = str(callback_query.data or "").split(":")
    try:
        offset = max(0, int(parts[1])) if len(parts) == 2 else 0
    except ValueError:
        offset = 0
    text, markup = await _render_bag(callback_query.from_user.id, offset=offset)
    await _safe_edit(callback_query, text, markup)
    await callback_query.answer()
