import pyrogram
from pyrogram.client import Client

from kmua import database
from kmua.common.utils import is_usable_button_url
from kmua.logger import logger


async def query_quote(
    client: Client,
    query: pyrogram.types.InlineQuery,
    chat_id: int | None = None,
    text: str = "",
):
    try:
        user = query.from_user
        results: list[pyrogram.types.InlineQueryResult] = []
        if chat_id is not None:
            if not await database.get_association(user.id, chat_id):
                return
            quotes = await database.get_chat_quotes(
                chat_id=chat_id,
                query=text,
                limit=50,
            )
        else:
            quotes = await database.take_quotes_user_can_see(user.id, text, 50)
        for quote in quotes:
            # button_text = (
            #     quote_db.user.full_name
            #     if len(quote_db.user.full_name) <= 16
            #     else quote_db.user.full_name[:16] + "..."
            #     if quote_db.user.full_name
            #     else str(quote_db.user_id)
            # )
            # markup = pyrogram.types.InlineKeyboardMarkup(
            #     [
            #         [
            #             pyrogram.types.InlineKeyboardButton(
            #                 text=button_text,
            #                 url=quote_db.link,
            #             )
            #         ]
            #     ]
            # )

            # https://github.com/krau/kmua-bot/issues/71
            # 空 url 会让按钮退化成纯文字按钮，Telegram 直接拒掉整批 inline
            # results（REPLY_MARKUP_INVALID）。普通群的消息链接形如
            # https://t.me/c/-123456789/42，Telegram 也不认（t.me/c/ 后面必须是
            # 正的超级群 id）。所以先校验，不合法就不带按钮。
            markup = None
            if is_usable_button_url(quote.link):
                markup = pyrogram.types.InlineKeyboardMarkup(
                    [[pyrogram.types.InlineKeyboardButton(text="↗️", url=quote.link)]]
                )
            if quote.img:
                results.append(
                    pyrogram.types.InlineQueryResultCachedPhoto(
                        quote.img,
                        title=quote.text or "",
                        reply_markup=markup,
                    )
                )
            results.append(
                pyrogram.types.InlineQueryResultArticle(
                    title=quote.text or quote.user.full_name,
                    input_message_content=pyrogram.types.InputTextMessageContent(
                        message_text=quote.text or "",
                    ),
                    description=quote.user.full_name,
                    reply_markup=markup,
                )
            )
            if len(results) >= 50:
                break
        await query.answer(results[:49], cache_time=5, is_personal=True)
    except Exception as e:
        logger.error(f"Error querying quote: {e}")
