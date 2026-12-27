"""Group-only Quote Author Guessing Quiz (/qquiz) — opt-in active coin earning."""

from __future__ import annotations

import asyncio
import html
import random
import secrets
import weakref

from pyrogram import enums, errors, filters, types
from pyrogram.client import Client as PyrogramClient

from kmua import common, database
from kmua import enums as kmua_enums
from kmua.common import coin_guard
from kmua.config import app_config
from kmua.economy import service as economy_service

from . import utils

_QUIZ_ROUND_PREFIX = "qquiz:round:"
_QUIZ_CHAT_CD_PREFIX = "qquiz:chat_cd:"
_QUIZ_DAILY_FMT = "user:{user_id}:qquiz_coins:{day}"
_QUIZ_ROUND_TTL = 120
_QUIZ_GROUP_COOLDOWN = 15
_OPTION_LETTERS = ("A", "B", "C", "D")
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

_QUIZ_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _quiz_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _QUIZ_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _QUIZ_LOCKS[loop] = lock
    return lock


def _option_label(user_data) -> str:
    name = utils.format_quote_button_text(user_data, getattr(user_data, "id", 0))
    return name


def _build_quiz_markup(
    token: str, options: list[dict[str, object]]
) -> types.InlineKeyboardMarkup:
    rows: list[list[types.InlineKeyboardButton]] = []
    row: list[types.InlineKeyboardButton] = []
    for idx, opt in enumerate(options):
        letter = _OPTION_LETTERS[idx] if idx < len(_OPTION_LETTERS) else str(idx + 1)
        row.append(
            types.InlineKeyboardButton(
                f"{letter}. {opt['name']}",
                callback_data=f"qquiz:{token}:{idx}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return types.InlineKeyboardMarkup(rows)


async def _grant_qquiz_reward(user_id: int, source_chat_id: int) -> int:
    """Grant /qquiz coin reward if group and daily cap allow; returns coins granted."""
    reward = app_config.coin_qquiz_reward
    daily_limit = app_config.coin_qquiz_daily_limit
    if reward <= 0 or daily_limit <= 0 or user_id <= 0:
        return 0
    if not await coin_guard.is_group_eligible_for_coins(source_chat_id):
        return 0
    daily_key = _QUIZ_DAILY_FMT.format(
        user_id=user_id, day=coin_guard.utc_day_str()
    )
    if not await coin_guard.reserve_daily_quota(
        daily_key=daily_key, daily_limit=daily_limit
    ):
        return 0
    return await coin_guard.grant_activity_coins(user_id, reward)


@PyrogramClient.on_message(filters.command("qquiz") & filters.group, group=0)
async def start_quote_quiz(client: PyrogramClient, message: types.Message) -> None:
    del client
    user = message.from_user
    chat = message.chat
    if not _is_human_tg_user(user) or chat is None or chat.id is None:
        return
    if chat.type == enums.ChatType.PRIVATE:
        return
    assert user is not None and user.id is not None

    cd_key = f"{_QUIZ_CHAT_CD_PREFIX}{chat.id}"
    if not await coin_guard.reserve_once_key(cd_key, _QUIZ_GROUP_COOLDOWN):
        await message.reply_text("本群刚开过一局语录猜猜，稍等几秒再开新题~")
        return
    candidate = await database.get_chat_quote_quiz_candidates(chat.id)
    if candidate is None:
        await common.memttlcache.delete(cd_key)
        await message.reply_text(
            "本群文字语录还不够玩猜作者（至少需要 4 位不同群友的文字语录）哦，先用 /q 多收集几条吧！"
        )
        return

    quote, authors = candidate
    assert quote.text is not None
    author_id = quote.user_id

    options = [{"id": a.id, "name": _option_label(a)} for a in authors]
    random.shuffle(options)
    correct_idx = next(i for i, o in enumerate(options) if o["id"] == author_id)
    correct_name = str(options[correct_idx]["name"])

    token = secrets.token_hex(6)
    round_data = {
        "chat_id": quote.chat_id,
        "quote_text": quote.text,
        "quote_link": quote.link,
        "author_id": author_id,
        "correct_idx": correct_idx,
        "correct_name": correct_name,
        "options": options,
        "solved": False,
        "guessed_users": [],
        "initiator_id": user.id,
    }
    await common.memttlcache.set(
        f"{_QUIZ_ROUND_PREFIX}{token}", round_data, ttl=_QUIZ_ROUND_TTL
    )

    group_eligible = await coin_guard.is_group_eligible_for_coins(quote.chat_id)
    if (
        group_eligible
        and app_config.coin_qquiz_reward > 0
        and app_config.coin_qquiz_daily_limit > 0
    ):
        reward_hint = f"猜对 +{app_config.coin_qquiz_reward} 币"
    else:
        reward_hint = "纯娱乐模式"
    text = (
        "🎯 <b>语录猜猜看</b>\n"
        f"<blockquote>{html.escape(quote.text)}</blockquote>\n"
        "这句话是谁说的？每人限猜 1 次，先答对者胜出。\n"
        f"<i>{reward_hint}</i>"
    )
    await message.reply_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=_build_quiz_markup(token, options),
    )


@PyrogramClient.on_callback_query(
    filters.regex(r"^qquiz:([0-9a-f]+):(\d+)$"), group=0
)
async def handle_quote_quiz_answer(
    client: PyrogramClient, callback_query: types.CallbackQuery
) -> None:
    del client
    user = callback_query.from_user
    if not _is_human_tg_user(user):
        return
    assert user is not None and user.id is not None
    data = str(callback_query.data or "")
    parts = data.split(":")
    if len(parts) != 3:
        return
    token = parts[1]
    try:
        choice_idx = int(parts[2])
    except ValueError:
        return

    cb_chat = getattr(getattr(callback_query, "message", None), "chat", None)
    if cb_chat is None or cb_chat.type == enums.ChatType.PRIVATE:
        try:
            await callback_query.answer("语录猜猜看只能在群里玩哦", show_alert=True)
        except errors.BadRequest:
            pass
        return

    round_key = f"{_QUIZ_ROUND_PREFIX}{token}"
    reject_toast: tuple[str, bool] | None = None
    is_correct = False
    round_snapshot: dict[str, object] = {}

    # Keep only fast state read/update under the lock; never await Telegram RPCs inside it.
    async with _quiz_lock():
        round_data = await common.memttlcache.get(round_key)
        if not isinstance(round_data, dict):
            reject_toast = ("这局语录猜猜已过期，发 /qquiz 再开一局吧~", True)
        elif round_data.get("solved"):
            reject_toast = ("这题已经揭晓答案啦~", False)
        elif cb_chat.id != round_data.get("chat_id"):
            reject_toast = ("请在原群聊中参与答题哦", True)
        else:
            guessed: list[int] = list(round_data.get("guessed_users") or [])
            if user.id in guessed:
                reject_toast = ("这题你已经猜过啦，等下一局吧~", True)
            else:
                guessed.append(user.id)
                round_data["guessed_users"] = guessed
                is_correct = choice_idx == int(round_data.get("correct_idx", -1))
                if is_correct:
                    round_data["solved"] = True
                await common.memttlcache.set(
                    round_key, round_data, ttl=_QUIZ_ROUND_TTL
                )
                round_snapshot = dict(round_data)

    if reject_toast is not None:
        try:
            await callback_query.answer(reject_toast[0], show_alert=reject_toast[1])
        except errors.BadRequest:
            pass
        return

    correct_name = html.escape(str(round_snapshot.get("correct_name") or "未知"))
    quote_text = html.escape(str(round_snapshot.get("quote_text") or ""))
    quote_link = str(round_snapshot.get("quote_link") or "")
    link_markup = (
        types.InlineKeyboardMarkup(
            [[types.InlineKeyboardButton("↗️ 查看原消息", url=quote_link)]]
        )
        if common.is_valid_telegram_url(quote_link)
        else None
    )

    if not is_correct:
        try:
            await callback_query.answer("❌ 猜错啦！这句不是 ta 说的~", show_alert=False)
        except errors.BadRequest:
            pass
        return

    # Ensure winner is persisted before granting coins/quests/milestones.
    if not await database.get_user_by_id(user.id):
        await database.upsert_user(user)

    # Winner! Only count towards coins, quest, and milestone in coin-eligible groups.
    source_chat_id = int(round_snapshot.get("chat_id") or 0)
    group_eligible = await coin_guard.is_group_eligible_for_coins(source_chat_id)
    coins_granted = (
        await _grant_qquiz_reward(user.id, source_chat_id) if group_eligible else 0
    )
    if group_eligible:
        await economy_service.record_quest_progress(user.id, "qquiz_win")
        await economy_service.unlock_milestone(user.id, "first_qquiz")

    winner_name = html.escape(user.first_name or str(user.id))
    if coins_granted > 0:
        reward_line = f" <code>+{coins_granted}</code> 币"
        toast = f"猜对啦！+{coins_granted} 币"
    else:
        reward_line = ""
        toast = "猜对啦！"

    try:
        await callback_query.answer(toast, show_alert=False)
    except errors.BadRequest:
        pass
    try:
        await callback_query.edit_message_text(
            f"🎉 <b>{winner_name} 猜对啦！</b>{reward_line}\n"
            f"<blockquote>{quote_text}</blockquote>\n"
            f"语录作者：<b>{correct_name}</b>",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=link_markup,
        )
    except (errors.MessageNotModified, errors.BadRequest):
        pass
