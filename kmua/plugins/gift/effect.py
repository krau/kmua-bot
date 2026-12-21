"""Legacy `gift:{db_id}:{offset}` callback compatibility delegating to Greenhouse v2."""

from __future__ import annotations

from pyrogram import enums, filters, types
from pyrogram.client import Client

from kmua.gift.service import send_gift_to_bot
from kmua.plugins.gift.store import _render_bag, _translate_gift_error


@Client.on_callback_query(filters.regex(r"^gift:.+:.+$"), group=1)
async def handle_send_gift_callback(
    client: Client, callback_query: types.CallbackQuery
) -> None:
    del client
    data = str(callback_query.data or "")
    parts = data.split(":")
    if len(parts) != 3 or callback_query.from_user is None:
        return
    user_id = callback_query.from_user.id
    try:
        gift_db_id = int(parts[1])
    except ValueError:
        return
    try:
        offset = max(0, int(parts[2]))
    except ValueError:
        offset = 0
    try:
        result = await send_gift_to_bot(user_id, gift_db_id)
    except ValueError as e:
        await callback_query.answer(_translate_gift_error(str(e)), show_alert=True)
        return
    if result.detail and callback_query.message:
        await callback_query.message.reply_text(result.detail)
    await callback_query.answer(
        f"成功送出 {result.rarity_name}·{result.emoji}{result.display_name} *1",
        show_alert=True,
    )
    text, markup = await _render_bag(user_id, offset=offset)
    await callback_query.edit_message_text(
        text,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=markup,
    )
