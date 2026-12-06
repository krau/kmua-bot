import asyncio
import io
import unicodedata
from functools import lru_cache
from typing import Any

import pyrogram
from PIL import Image, ImageFont
from pilmoji import Pilmoji
from pyrogram.client import Client

from kmua import common, consts

_INVISIBLE_CHARS = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180e\u2800\u3164\uffa0"
)


def _is_invisible_char(ch: str) -> bool:
    return (
        ch.isspace()
        or ch in _INVISIBLE_CHARS
        or unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp", "Zs"}
    )


def _sanitize_button_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in text)
    start = 0
    end = len(cleaned)
    while start < end and _is_invisible_char(cleaned[start]):
        start += 1
    while end > start and _is_invisible_char(cleaned[end - 1]):
        end -= 1
    cleaned = cleaned[start:end]
    if not any(not _is_invisible_char(ch) for ch in cleaned):
        return ""
    return cleaned


def has_visible_text(text: str | None) -> bool:
    return bool(_sanitize_button_text(text))


def format_quote_button_text(user: Any, user_id: int) -> str:
    raw_name = getattr(user, "full_name", None) if user is not None else None
    name = _sanitize_button_text(raw_name)
    if not name:
        return str(user_id)
    if len(name) > 16:
        return name[:16].rstrip() + "..."
    return name


def build_quote_reply_markup(
    quote: Any,
    button_text: str | None = None,
) -> pyrogram.types.InlineKeyboardMarkup | None:
    link = getattr(quote, "link", None)
    if not common.is_valid_telegram_url(link):
        return None
    if button_text is not None:
        label = _sanitize_button_text(button_text) or "↗️"
    else:
        label = format_quote_button_text(
            getattr(quote, "user", None),
            getattr(quote, "user_id", 0),
        )
    return pyrogram.types.InlineKeyboardMarkup(
        [[pyrogram.types.InlineKeyboardButton(text=label, url=link)]]
    )


@lru_cache(maxsize=4)
def _get_quote_font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(consts.QUOTE_FONT_PATH, size)


@lru_cache(maxsize=1)
def _get_quote_base_img() -> Image.Image:
    with Image.open(consts.QUOTE_BASE_IMG_PATH) as img:
        return img.convert("RGBA")


async def send_quote(
    client: Client,
    chat_id: int,
    message: pyrogram.types.Message,
    user: pyrogram.types.User | pyrogram.types.Chat,
) -> str | None:
    """generate and send a quote message.

    Arguments:
        client -- pyrogram.Client
        chat_id -- chat id to send the quote
        message -- quote message
        user -- quote user

    Returns:
        the image file_id if sent successfully, otherwise None
    """
    if not message.text or len(message.text) > 200:
        return None
    assert user.id is not None
    avatar = await common.ChatAvatar(user.id).get_or_default_bytes(True)
    await client.send_chat_action(chat_id, pyrogram.enums.ChatAction.UPLOAD_PHOTO)
    quote_img = await gen_quote_img(
        avatar,
        message.text,
        (user.username or user.full_name or "")
        if isinstance(user, pyrogram.types.User)
        else (user.username or user.title or ""),
    )
    sent = await client.send_photo(chat_id=chat_id, photo=io.BytesIO(quote_img))
    if not sent or not sent.photo:
        return None
    return sent.photo.file_id


def _gen_quote_img(avatar: bytes, text: str, name: str) -> bytes:
    text = text.replace("\n", " ")

    img_width, img_height = 1200, 640
    font_size = 42
    name_font_size = 24

    font = _get_quote_font(font_size)
    name_font = _get_quote_font(name_font_size)
    base_img = _get_quote_base_img()
    avatar_img = Image.open(io.BytesIO(avatar))

    img = Image.new("RGBA", (img_width, img_height), (255, 255, 255, 0))
    img.paste(avatar_img, (0, 0))
    img.paste(base_img, (0, 0), base_img)

    text_list = [text[i : i + 18] for i in range(0, len(text), 18)]
    new_text_height = font_size * len(text_list)
    new_text_width = max(font.getbbox(x)[2] - font.getbbox(x)[0] for x in text_list)
    text_x = 540 + int((560 - new_text_width) / 2)
    text_y = int((img_height - new_text_height) / 2)

    left, top, right, bottom = name_font.getbbox(name)
    name_width = right - left
    name_height = bottom - top
    name_x = 600 + int((560 - name_width) / 2)
    name_y = int(img_height - name_height - 20)

    with Pilmoji(img) as pilmoji:
        for i, v in enumerate(text_list):
            pilmoji.text(
                (text_x, text_y + i * font_size),
                text=v,
                font=font,
                align="center",
            )
        pilmoji.text(
            (name_x, name_y),
            text=f"{name}",
            font=name_font,
            align="center",
        )

    img_byte_arr = io.BytesIO()
    img = img.convert("RGB")
    img.save(img_byte_arr, format="png")
    img_byte_arr.seek(0)
    return img_byte_arr.getvalue()


async def gen_quote_img(
    avatar: bytes,
    text: str,
    name: str,
) -> bytes:
    return await asyncio.to_thread(_gen_quote_img, avatar, text, name)
