"""DM-only Greenhouse Flower Hunt (/garden) — 4x4 single-message push-your-luck minesweeper."""

from __future__ import annotations

import asyncio
import random
import secrets
import weakref
from typing import Any

from pyrogram import enums, errors, filters, types
from pyrogram.client import Client

from kmua import common, database
from kmua import enums as kmua_enums
from kmua.common import coin_guard
from kmua.config import app_config

GRID_SIZE = 4
TOTAL_CELLS = GRID_SIZE * GRID_SIZE
GHOST_COUNT = 3
SAFE_CELL_COUNT = TOTAL_CELLS - GHOST_COUNT

# Progressive per-safe-tile coin payout (13 safe tiles -> sum 455; full clear adds +80;
# hidden dew bloom adds +50). Zero entry fee: push-your-luck with deduction, not gambling.
STEP_REWARDS: tuple[int, ...] = (
    20,
    20,
    25,
    25,
    30,
    30,
    35,
    35,
    40,
    40,
    45,
    50,
    60,
)
GOLDEN_BONUS = 50
FULL_CLEAR_BONUS = 80
CONSOLATION_CAP = 30

_ROUND_KEY_PREFIX = "garden:round:"
_ACTIVE_KEY_PREFIX = "garden:active:"
_DAILY_KEY_FMT = "user:{user_id}:garden_plays:{day}"
_ROUND_TTL = 600

_DIGIT_EMOJI: dict[int, str] = {
    0: "🌸",
    1: "1️⃣",
    2: "2️⃣",
    3: "3️⃣",
    4: "4️⃣",
    5: "5️⃣",
    6: "6️⃣",
    7: "7️⃣",
    8: "8️⃣",
}

_SYSTEM_USER_IDS = frozenset(
    {
        kmua_enums.ChatID.ANONYMOUS_ADMIN,
        kmua_enums.ChatID.SERVICE_CHAT,
        kmua_enums.ChatID.FAKE_CHANNEL,
    }
)

_GARDEN_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[int, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _garden_lock(user_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _GARDEN_LOCKS.get(loop)
    if per_loop is None:
        per_loop = weakref.WeakValueDictionary()
        _GARDEN_LOCKS[loop] = per_loop
    lock = per_loop.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[user_id] = lock
    return lock


def _is_human_tg_user(user: types.User | None) -> bool:
    return bool(
        user is not None
        and not user.is_bot
        and user.id is not None
        and user.id > 0
        and user.id not in _SYSTEM_USER_IDS
    )


async def _safe_answer(
    callback_query: types.CallbackQuery,
    text: str = "",
    *,
    show_alert: bool = False,
) -> None:
    try:
        if text:
            await callback_query.answer(text, show_alert=show_alert)
        else:
            await callback_query.answer()
    except errors.BadRequest:
        pass


async def _safe_edit(
    callback_query: types.CallbackQuery,
    text: str,
    reply_markup: types.InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await callback_query.edit_message_text(
            text,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except (errors.MessageNotModified, errors.BadRequest, errors.FloodWait):
        pass


def _daily_quota_key(user_id: int) -> str:
    return _DAILY_KEY_FMT.format(user_id=user_id, day=coin_guard.utc_day_str())


def _adjacent_ghost_count(cell: int, ghosts: set[int]) -> int:
    r, c = divmod(cell, GRID_SIZE)
    count = 0
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            nr, nc = r + dr, c + dc
            if 0 <= nr < GRID_SIZE and 0 <= nc < GRID_SIZE:
                if nr * GRID_SIZE + nc in ghosts:
                    count += 1
    return count


async def _remaining_reward_plays(user_id: int) -> tuple[int, int]:
    limit = app_config.coin_garden_daily_limit
    if limit <= 0:
        return 0, 0
    used = await common.memttlcache.get(_daily_quota_key(user_id), 0)
    used_int = int(used) if isinstance(used, int) else 0
    return max(0, limit - used_int), limit


def _new_board_state(user_id: int, token: str) -> dict[str, Any]:
    return {
        "token": token,
        "owner_id": user_id,
        "started": False,
        "rewarded": None,
        "ghosts": [],
        "golden_cell": None,
        "revealed": [],
        "pot": 0,
        "golden_found": False,
        "status": "playing",  # playing | cashed_out | lost | cleared
        "hit_ghost": None,
        "final_payout": 0,
        "capped": False,
        "paid": False,
        "last_note": "",
    }


def _render_expired_board(user_id: int) -> tuple[str, types.InlineKeyboardMarkup]:
    text = "🌿 <b>温室寻花</b>\n\n这局花圃已经过期啦，点下方按钮重新开一局吧~"
    markup = types.InlineKeyboardMarkup(
        [
            [
                types.InlineKeyboardButton(
                    "🌱 再玩一局", callback_data=f"gd:{user_id}:new:0"
                ),
                types.InlineKeyboardButton(
                    "📋 返回日常", callback_data=f"gh:{user_id}:earn:0"
                ),
            ]
        ]
    )
    return text, markup


async def create_or_resume_board(user_id: int) -> dict[str, Any]:
    """Return the user's active playing board or create a fresh unstarted board."""
    async with _garden_lock(user_id):
        active_token = await common.memttlcache.get(f"{_ACTIVE_KEY_PREFIX}{user_id}")
        if isinstance(active_token, str) and active_token:
            existing = await common.memttlcache.get(f"{_ROUND_KEY_PREFIX}{active_token}")
            if (
                isinstance(existing, dict)
                and existing.get("owner_id") == user_id
                and existing.get("status") == "playing"
            ):
                return dict(existing)

        token = secrets.token_hex(5)
        board = _new_board_state(user_id, token)
        await common.memttlcache.set(
            f"{_ROUND_KEY_PREFIX}{token}", board, ttl=_ROUND_TTL
        )
        await common.memttlcache.set(
            f"{_ACTIVE_KEY_PREFIX}{user_id}", token, ttl=_ROUND_TTL
        )
        return dict(board)


async def render_board(
    user_id: int, board: dict[str, Any]
) -> tuple[str, types.InlineKeyboardMarkup]:
    """Render the 4x4 Greenhouse Flower Hunt message and inline keyboard."""
    token = str(board["token"])
    status = str(board["status"])
    started = bool(board["started"])
    rewarded = bool(board.get("rewarded"))
    revealed: set[int] = set(board.get("revealed") or [])
    ghosts: set[int] = set(board.get("ghosts") or [])
    pot = int(board.get("pot") or 0)
    hit_ghost = board.get("hit_ghost")
    final_payout = int(board.get("final_payout") or 0)
    capped = bool(board.get("capped"))
    last_note = str(board.get("last_note") or "")
    rem_plays, daily_limit = await _remaining_reward_plays(user_id)

    if daily_limit <= 0:
        mode_line = "纯娱乐模式"
    elif started:
        mode_line = (
            f"今日剩余奖励次数: <code>{rem_plays}/{daily_limit}</code>"
            if rewarded
            else "本局纯娱乐模式（今日奖励次数已用完）"
        )
    else:
        mode_line = (
            f"今日剩余奖励次数: <code>{rem_plays}/{daily_limit}</code>"
            if rem_plays > 0
            else "今日奖励次数已用完（可继续纯娱乐）"
        )

    lines = [
        "🌿 <b>温室寻花</b>",
        mode_line,
        "",
    ]

    if status == "playing":
        if not started:
            lines.append(
                f"4×4 花圃里藏着 <b>{GHOST_COUNT} 只小幽灵</b>，其余都是安全格（首格必安全）。"
            )
            lines.append(
                "数字表示周围 8 格里幽灵的数量，翻得越多收益越高，随时可点「收手」带走。"
            )
        else:
            pot_str = (
                f"篮中收益: <code>+{pot}</code> 币"
                if rewarded
                else f"本局得分: <code>{pot}</code>"
            )
            lines.append(
                f"已翻开 <b>{len(revealed)}/{SAFE_CELL_COUNT}</b> 格 · {pot_str}"
            )
            if last_note:
                lines.append(f"<i>{last_note}</i>")
    elif status == "cashed_out":
        if rewarded and final_payout > 0:
            cap_note = "（已达今日活跃币上限）" if capped else ""
            lines.append(
                f"🧺 <b>见好就收！</b>成功带走 <code>+{final_payout}</code> 币{cap_note}（翻开 {len(revealed)}/{SAFE_CELL_COUNT} 格）。"
            )
        elif rewarded and capped:
            lines.append(
                f"🧺 <b>见好就收！</b>翻开 {len(revealed)}/{SAFE_CELL_COUNT} 格（今日活跃币上限已满）。"
            )
        else:
            lines.append(
                f"🧺 <b>本局结束</b> · 翻开 {len(revealed)}/{SAFE_CELL_COUNT} 格（纯娱乐）。"
            )
    elif status == "cleared":
        if rewarded and final_payout > 0:
            cap_note = "，已达今日活跃币上限" if capped else f"，含全清 +{FULL_CLEAR_BONUS}"
            lines.append(
                f"🌺 <b>满园采摘！</b>避开所有小幽灵，共得 <code>+{final_payout}</code> 币（{cap_note.lstrip('，')}）！"
            )
        elif rewarded and capped:
            lines.append("🌺 <b>满园采摘！</b>避开了所有小幽灵（今日活跃币上限已满）！")
        else:
            lines.append("🌺 <b>满园采摘！</b>避开了所有小幽灵（纯娱乐）！")
    else:  # lost
        if rewarded and final_payout > 0:
            lines.append(
                f"👻 <b>踩到小幽灵啦！</b>花篮打翻了，只捡回 <code>+{final_payout}</code> 币安慰奖。"
            )
        elif rewarded and capped:
            lines.append(
                "👻 <b>踩到小幽灵啦！</b>花篮打翻了（今日活跃币上限已满）。"
            )
        else:
            lines.append("👻 <b>踩到小幽灵啦！</b>花篮打翻了，下局再来~")

    # Build 4x4 grid buttons
    rows: list[list[types.InlineKeyboardButton]] = []
    finished = status != "playing"
    for r in range(GRID_SIZE):
        row: list[types.InlineKeyboardButton] = []
        for c in range(GRID_SIZE):
            idx = r * GRID_SIZE + c
            if idx in revealed:
                adj = _adjacent_ghost_count(idx, ghosts)
                label = _DIGIT_EMOJI.get(adj, str(adj))
                cb = f"gd:{user_id}:noop:{token}"
            elif finished and idx in ghosts:
                label = "💥" if idx == hit_ghost else "👻"
                cb = f"gd:{user_id}:noop:{token}"
            else:
                label = "🌱"
                cb = (
                    f"gd:{user_id}:noop:{token}"
                    if finished
                    else f"gd:{user_id}:open:{token}:{idx}"
                )
            row.append(types.InlineKeyboardButton(label, callback_data=cb))
        rows.append(row)

    # Action row
    if not finished:
        action_row: list[types.InlineKeyboardButton] = []
        if started and len(revealed) >= 1:
            cash_label = (
                f"🧺 收手 (+{pot} 币)" if rewarded else "🧺 结束本局"
            )
            action_row.append(
                types.InlineKeyboardButton(
                    cash_label, callback_data=f"gd:{user_id}:cash:{token}"
                )
            )
        action_row.append(
            types.InlineKeyboardButton(
                "📋 返回日常", callback_data=f"gh:{user_id}:earn:0"
            )
        )
        rows.append(action_row)
    else:
        rows.append(
            [
                types.InlineKeyboardButton(
                    "🌱 再玩一局", callback_data=f"gd:{user_id}:new:0"
                ),
                types.InlineKeyboardButton(
                    "📋 返回日常", callback_data=f"gh:{user_id}:earn:0"
                ),
            ]
        )

    return "\n".join(lines), types.InlineKeyboardMarkup(rows)


async def reveal_cell(
    user_id: int,
    token: str,
    cell: int,
    *,
    rng: random.Random | None = None,
) -> tuple[dict[str, Any] | None, str, bool]:
    """Reveal a cell on the user's board.

    Returns `(updated_board, toast_text, show_alert)`. `updated_board` is None
    if the round expired or does not belong to `user_id`.
    """
    if not (0 <= cell < TOTAL_CELLS):
        return None, "无效的格子", False

    payout_to_grant = 0
    board_snapshot: dict[str, Any] | None = None
    toast = ""
    show_alert = False
    outcome = "playing"

    async with _garden_lock(user_id):
        key = f"{_ROUND_KEY_PREFIX}{token}"
        board = await common.memttlcache.get(key)
        if not isinstance(board, dict) or board.get("owner_id") != user_id:
            return None, "这局已经过期啦，重新开一局吧~", True
        if board.get("status") != "playing":
            return dict(board), "这局已经结束了哦", False

        revealed: list[int] = list(board.get("revealed") or [])
        if cell in revealed:
            return dict(board), "这格已经翻开啦", False

        # First reveal: place ghosts safely (excluding first cell) and reserve daily quota.
        if not board.get("started"):
            rand = rng or random
            other_cells = [i for i in range(TOTAL_CELLS) if i != cell]
            ghost_cells = sorted(rand.sample(other_cells, k=GHOST_COUNT))
            safe_others = [i for i in other_cells if i not in ghost_cells]
            golden_cell = rand.choice(safe_others)

            daily_limit = app_config.coin_garden_daily_limit
            if daily_limit > 0:
                rewarded = await coin_guard.reserve_daily_quota(
                    daily_key=_daily_quota_key(user_id),
                    daily_limit=daily_limit,
                )
            else:
                rewarded = False

            board["started"] = True
            board["ghosts"] = ghost_cells
            board["golden_cell"] = golden_cell
            board["rewarded"] = rewarded

        ghosts = set(board["ghosts"])
        rewarded = bool(board.get("rewarded"))

        if cell in ghosts:
            outcome = "lost"
            board["status"] = "lost"
            board["hit_ghost"] = cell
            pot = int(board.get("pot") or 0)
            consolation = (
                min(CONSOLATION_CAP, pot // 4)
                if (rewarded and len(revealed) >= 1 and pot > 0)
                else 0
            )
            board["final_payout"] = consolation
            board["last_note"] = ""
            if consolation > 0 and not board.get("paid"):
                board["paid"] = True
                payout_to_grant = consolation
            await common.memttlcache.set(key, board, ttl=_ROUND_TTL)
            await common.memttlcache.delete(f"{_ACTIVE_KEY_PREFIX}{user_id}")
            board_snapshot = dict(board)
            toast = "踩到小幽灵啦！"
            show_alert = False
        else:
            step_idx = min(len(revealed), len(STEP_REWARDS) - 1)
            step_gain = STEP_REWARDS[step_idx]
            revealed.append(cell)
            board["revealed"] = revealed
            pot = int(board.get("pot") or 0) + step_gain

            adj = _adjacent_ghost_count(cell, ghosts)
            if cell == board.get("golden_cell"):
                pot += GOLDEN_BONUS
                board["golden_found"] = True
                if rewarded:
                    note = f"✨ 采到晨露花！额外 +{GOLDEN_BONUS} 币（周围 {adj} 只幽灵）"
                    toast = f"✨ 晨露花！+{step_gain + GOLDEN_BONUS}"
                else:
                    note = f"✨ 采到晨露花！（周围 {adj} 只幽灵）"
                    toast = "✨ 晨露花！"
            else:
                note = (
                    "周围很安全，没有小幽灵。"
                    if adj == 0
                    else f"小心，周围 8 格里藏着 {adj} 只小幽灵。"
                )
                toast = f"+{step_gain}" if rewarded else "安全！"

            if len(revealed) >= SAFE_CELL_COUNT:
                outcome = "cleared"
                pot += FULL_CLEAR_BONUS
                board["pot"] = pot
                board["status"] = "cleared"
                board["last_note"] = ""
                payout = pot if rewarded else 0
                board["final_payout"] = payout
                if payout > 0 and not board.get("paid"):
                    board["paid"] = True
                    payout_to_grant = payout
                await common.memttlcache.delete(f"{_ACTIVE_KEY_PREFIX}{user_id}")
                toast = "🌺 满园采摘！"
                show_alert = True
            else:
                board["pot"] = pot
                board["last_note"] = note
                # Keep active_key TTL aligned with round_key while the board is still playing.
                await common.memttlcache.set(
                    f"{_ACTIVE_KEY_PREFIX}{user_id}", token, ttl=_ROUND_TTL
                )

            await common.memttlcache.set(key, board, ttl=_ROUND_TTL)
            board_snapshot = dict(board)

    if payout_to_grant > 0:
        granted = await coin_guard.grant_activity_coins(user_id, payout_to_grant)
        capped = granted < payout_to_grant
        async with _garden_lock(user_id):
            key = f"{_ROUND_KEY_PREFIX}{token}"
            stored = await common.memttlcache.get(key)
            if isinstance(stored, dict):
                stored["final_payout"] = granted
                stored["capped"] = capped
                await common.memttlcache.set(key, stored, ttl=_ROUND_TTL)
        if board_snapshot is not None:
            board_snapshot["final_payout"] = granted
            board_snapshot["capped"] = capped

        if outcome == "lost":
            if granted > 0:
                toast = f"踩到小幽灵啦！捡回 +{granted} 币"
            else:
                toast = "踩到小幽灵啦！（今日活跃币上限已满）"
        elif outcome == "cleared":
            if granted > 0:
                toast = f"🌺 满园采摘！+{granted} 币"
            else:
                toast = "🌺 满园采摘！（今日活跃币上限已满）"

    return board_snapshot, toast, show_alert


async def cash_out_board(
    user_id: int, token: str
) -> tuple[dict[str, Any] | None, str, bool]:
    """Cash out the current active board and pay out accumulated pot."""
    payout_to_grant = 0
    board_snapshot: dict[str, Any] | None = None
    toast = ""

    async with _garden_lock(user_id):
        key = f"{_ROUND_KEY_PREFIX}{token}"
        board = await common.memttlcache.get(key)
        if not isinstance(board, dict) or board.get("owner_id") != user_id:
            return None, "这局已经过期啦，重新开一局吧~", True
        if board.get("status") != "playing":
            return dict(board), "这局已经结束了哦", False
        if not board.get("started") or not board.get("revealed"):
            return dict(board), "至少翻开 1 格才能收手哦", False

        board["status"] = "cashed_out"
        board["last_note"] = ""
        pot = int(board.get("pot") or 0)
        payout = pot if bool(board.get("rewarded")) else 0
        board["final_payout"] = payout
        if payout > 0 and not board.get("paid"):
            board["paid"] = True
            payout_to_grant = payout
        await common.memttlcache.set(key, board, ttl=_ROUND_TTL)
        await common.memttlcache.delete(f"{_ACTIVE_KEY_PREFIX}{user_id}")
        board_snapshot = dict(board)
        toast = "🧺 本局已结束"

    if payout_to_grant > 0:
        granted = await coin_guard.grant_activity_coins(user_id, payout_to_grant)
        capped = granted < payout_to_grant
        async with _garden_lock(user_id):
            key = f"{_ROUND_KEY_PREFIX}{token}"
            stored = await common.memttlcache.get(key)
            if isinstance(stored, dict):
                stored["final_payout"] = granted
                stored["capped"] = capped
                await common.memttlcache.set(key, stored, ttl=_ROUND_TTL)
        if board_snapshot is not None:
            board_snapshot["final_payout"] = granted
            board_snapshot["capped"] = capped
        if granted > 0:
            toast = f"🧺 收手成功！获得 +{granted} 币"
        else:
            toast = "🧺 收手成功！（今日活跃币上限已满）"

    return board_snapshot, toast, False


@Client.on_message(filters.command("garden") & filters.private, group=1)
async def garden_command(client: Client, message: types.Message) -> None:
    del client
    user = message.from_user
    if (
        not _is_human_tg_user(user)
        or message.chat is None
        or message.chat.type != enums.ChatType.PRIVATE
    ):
        return
    assert user is not None and user.id is not None
    if not await database.get_user_by_id(user.id):
        await database.upsert_user(user)
    board = await create_or_resume_board(user.id)
    text, markup = await render_board(user.id, board)
    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=markup,
    )


@Client.on_callback_query(filters.regex(r"^gd:(\d+):(.+)$"), group=0)
async def handle_garden_callback(
    client: Client, callback_query: types.CallbackQuery
) -> None:
    del client
    user = callback_query.from_user
    if not _is_human_tg_user(user):
        return
    assert user is not None and user.id is not None

    cb_chat = getattr(getattr(callback_query, "message", None), "chat", None)
    if cb_chat is None or cb_chat.type != enums.ChatType.PRIVATE:
        await _safe_answer(callback_query, "温室寻花只能在私聊里玩哦", show_alert=True)
        return

    parts = str(callback_query.data or "").split(":")
    if len(parts) < 4:
        await _safe_answer(callback_query)
        return
    try:
        owner_id = int(parts[1])
    except ValueError:
        await _safe_answer(callback_query)
        return
    if user.id != owner_id:
        await _safe_answer(callback_query, "这不是你的花圃哦", show_alert=True)
        return

    if not await database.get_user_by_id(owner_id):
        await database.upsert_user(user)

    action = parts[2]
    if action == "noop":
        await _safe_answer(callback_query)
        return

    if action == "new":
        board = await create_or_resume_board(owner_id)
        text, markup = await render_board(owner_id, board)
        await _safe_edit(callback_query, text, markup)
        await _safe_answer(callback_query)
        return

    if action == "open" and len(parts) >= 5:
        token = parts[3]
        try:
            cell = int(parts[4])
        except ValueError:
            await _safe_answer(callback_query)
            return
        board, toast, show_alert = await reveal_cell(owner_id, token, cell)
        await _safe_answer(callback_query, toast, show_alert=show_alert)
        if board is not None:
            text, markup = await render_board(owner_id, board)
        else:
            text, markup = _render_expired_board(owner_id)
        await _safe_edit(callback_query, text, markup)
        return

    if action == "cash":
        token = parts[3]
        board, toast, show_alert = await cash_out_board(owner_id, token)
        await _safe_answer(callback_query, toast, show_alert=show_alert)
        if board is not None:
            text, markup = await render_board(owner_id, board)
        else:
            text, markup = _render_expired_board(owner_id)
        await _safe_edit(callback_query, text, markup)
        return

    await _safe_answer(callback_query)
