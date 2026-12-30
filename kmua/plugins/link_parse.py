"""Unified link parsing plugin: WeChat articles, Coolapk and Tieba posts.

One entry point detects every supported link (group -1, ahead of the agent
and keyword handlers), shows the typing action, parses with a per-URL cache
and re-sends the content: WeChat as a rich message with inline images, the
social platforms as a media group (or formatted text). Per-chat gating uses
the existing ``parse_wechat_enabled`` / ``parse_sites_enabled`` configs.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import io
import re
from typing import Any

import httpx
import pyrogram
import pyrogram.errors
from pyrogram import filters
from pyrogram.client import Client
from pyrogram.client import Client as PyrogramClient
from pyrogram.enums import ParseMode
from pyrogram.raw.functions.messages.upload_media import (
    UploadMedia as _RawUploadMedia,
)
from pyrogram.raw.types.input_media_uploaded_photo import (
    InputMediaUploadedPhoto as _RawInputMediaUploadedPhoto,
)
from pyrogram.raw.types.input_photo import InputPhoto as _RawInputPhoto
from pyrogram.raw.types.input_rich_message import (
    InputRichMessage as _RawInputRichMessage,
)
from pyrogram.types import Message

from kmua import database, i18n
from kmua.common.download import download_capped
from kmua.common.http import get_outbound_http_client
from kmua.common.rich_message import send_rich_message
from kmua.common.utils import (
    GROUP_CHAT_TYPES,
    forum_thread_id,
    truncate_utf16,
    utf16_len,
)
from kmua.logger import logger
from kmua.services import link_parse
from kmua.services import wechat as wechat_service

_MAX_IMAGES = 5
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_RICH_DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=10.0)

_COMBINED_RE = re.compile(
    r"(?:"
    + link_parse.SOCIAL_URL_RE.pattern
    + r"|"
    + wechat_service.WECHAT_URL_RE.pattern
    + r")"
)

_SOURCE_LABELS = {
    "coolapk": "酷安",
    "tieba": "贴吧",
}

_EXPECTED_SEND_RESTRICTIONS = (
    pyrogram.errors.TopicClosed,
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChatSendPlainForbidden,
    pyrogram.errors.ChatSendMediaForbidden,
)


@Client.on_message(filters.regex(_COMBINED_RE), group=-1)
async def parse_social_link(client: Client, message: Message):
    chat = message.chat
    if chat is None or chat.id is None:
        return
    user = message.from_user or message.sender_chat
    if not user or not user.id:
        return
    if not message.text or not message.matches:
        return
    url = message.matches[0].group()
    if not url:
        return
    if not url.startswith("http"):
        url = "https://" + url

    is_wechat = wechat_service.is_wechat_url(url)
    source = ""
    clean_url = ""
    if chat.type in GROUP_CHAT_TYPES:
        chat_config = await database.get_chat_config(chat.id)
        lang = chat_config.lang
    else:
        chat_config = None
        user_config = await database.get_user_config(user.id)
        lang = user_config.lang
    if is_wechat:
        if chat_config is not None and (
            not chat_config.parse_links_enabled
            or not chat_config.parse_sites_enabled.get(
                "wechat", chat_config.parse_wechat_enabled
            )
        ):
            return
    else:
        matched = link_parse.match_social_url(url)
        if matched is None:
            return
        source, clean_url = matched
        if chat_config is not None and (
            not chat_config.parse_links_enabled
            or not chat_config.parse_sites_enabled.get(source, True)
        ):
            return

    # Chat actions are decorative: a slow/hung send must never stall the
    # whole parse, so bound it and continue on failure.
    try:
        await asyncio.wait_for(
            message.reply_chat_action(pyrogram.enums.ChatAction.TYPING), timeout=8
        )
    except Exception:
        pass

    if is_wechat:
        await _send_wechat_article(client, message, url, lang)
        return
    await _send_social_post(client, message, source, clean_url, lang)


async def _send_wechat_article(
    client: PyrogramClient,
    message: Message,
    article_url: str,
    lang: str,
) -> None:
    """Fetch a WeChat article and re-send it as a rich message.

    Images are uploaded first and referenced as InputPhoto ids inside the
    rich blocks (the native MTProto equivalent of Bot API 10.2 media
    support). Falls back to a media group, then a rich text-only message.
    """
    try:
        article = await wechat_service.fetch_article(article_url)
    except Exception as e:
        logger.error(
            f"link_parse: wechat fetch failed for {article_url}: "
            f"{e.__class__.__name__}: {e}"
        )
        return
    if not article.title and not article.paragraphs:
        return
    chat = message.chat
    assert chat is not None and chat.id is not None
    chat_id = chat.id
    thread_id = forum_thread_id(message)
    try:
        photo_ids = await _upload_rich_photos(client, chat_id, article)
        await _send_rich_reply(
            client,
            chat_id,
            wechat_service.build_rich_blocks(article, lang, photo_ids),
            photo_ids,
            message.id,
            message_thread_id=thread_id,
        )
    except _EXPECTED_SEND_RESTRICTIONS as e:
        logger.warning(
            f"link_parse: wechat send skipped in chat {chat_id}: {e.__class__.__name__}"
        )
    except Exception as e:
        logger.warning(
            f"link_parse: wechat rich send failed for {article.url}: "
            f"{e.__class__.__name__}: {e}"
        )
        try:
            if article.images:
                await _send_wechat_media_group(client, message, article, lang)
            else:
                raise
        except _EXPECTED_SEND_RESTRICTIONS as e2:
            logger.warning(
                f"link_parse: wechat send skipped in chat {chat_id}: {e2.__class__.__name__}"
            )
        except Exception as e2:
            logger.error(
                f"link_parse: wechat send failed: {e2.__class__.__name__}: {e2}"
            )


async def _send_social_post(
    client: Client,
    message: Message,
    source: str,
    url: str,
    lang: str,
) -> None:
    """Fetch a Coolapk/Tieba post and re-send it as a media group or text."""
    chat = message.chat
    assert chat is not None and chat.id is not None
    post = await link_parse.fetch_social_post(url)
    if post is None:
        return
    if not post.text and not post.images and post.video_url is None:
        return

    caption = _build_caption(post, lang)
    images = await _download_images(post.images)
    thread_id = forum_thread_id(message)
    send_extra: dict[str, Any] = {}
    if thread_id is not None:
        send_extra["message_thread_id"] = thread_id
    try:
        if images:
            await asyncio.wait_for(
                client.send_media_group(
                    chat.id,
                    [
                        pyrogram.types.InputMediaPhoto(
                            media=io.BytesIO(data),
                            caption=caption if i == 0 else "",
                            parse_mode=ParseMode.HTML,
                        )
                        for i, data in enumerate(images)
                    ],
                    reply_parameters=pyrogram.types.ReplyParameters(
                        message_id=message.id
                    ),
                    show_caption_above_media=True,
                    **send_extra,
                ),
                timeout=30,
            )
        else:
            await asyncio.wait_for(
                message.reply_text(
                    caption,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=pyrogram.types.LinkPreviewOptions(
                        is_disabled=False,
                        url=post.url,
                        prefer_large_media=True,
                    ),
                ),
                timeout=30,
            )
    except _EXPECTED_SEND_RESTRICTIONS as e:
        logger.warning(
            f"link_parse: send skipped in chat {chat.id}: {e.__class__.__name__}"
        )
    except Exception as e:
        logger.warning(
            f"link_parse: send failed for {post.url}: {e.__class__.__name__}: {e}"
        )
        try:
            await asyncio.wait_for(
                message.reply_text(
                    caption,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=pyrogram.types.LinkPreviewOptions(
                        is_disabled=False,
                        url=post.url,
                        prefer_large_media=True,
                    ),
                ),
                timeout=30,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# WeChat rich-message sending helpers


async def _send_rich_reply(
    client: PyrogramClient,
    chat_id: int,
    blocks: list[Any],
    photos: list[Any],
    reply_to_message_id: int,
    *,
    message_thread_id: int | None = None,
) -> None:
    """Send one rich message replying to the source message.

    ``blocks`` is a raw PageBlock list and ``photos`` the InputPhoto list they
    reference. Sending goes through kmua.common.rich_message, whose raw
    ``messages.SendMessage`` avoids the broken response parsing of
    ``client.send_rich_message`` for channel peers.
    """
    await send_rich_message(
        client,
        chat_id,
        _RawInputRichMessage(
            blocks=blocks,
            photos=[p for p in photos if p is not None] or None,
        ),
        reply_parameters=pyrogram.types.ReplyParameters(message_id=reply_to_message_id),
        message_thread_id=message_thread_id,
    )


async def _upload_rich_photos(
    client: PyrogramClient,
    chat_id: int,
    article: wechat_service.WechatArticle,
) -> list[Any]:
    """Upload the article's images, returning InputPhoto objects in
    image-block order (None where a photo failed to download/validate/upload,
    so the rich builder drops that image).
    """
    image_urls = [block.content for block in article.blocks if block.kind == "image"]
    if not image_urls:
        return []
    peer = await client.resolve_peer(chat_id)
    assert peer is not None
    http_client = get_outbound_http_client(follow_redirects=True)
    sem = asyncio.Semaphore(4)

    async def _upload_one(idx: int, image_url: str) -> Any:
        async with sem:
            try:
                data = await wechat_service.download_image(http_client, image_url)
                uploaded = await client.save_file(io.BytesIO(data))
                assert uploaded is not None
                media = await client.invoke(
                    _RawUploadMedia(
                        peer=peer,
                        media=_RawInputMediaUploadedPhoto(file=uploaded),
                    )
                )
                photo = getattr(media, "photo", None)
                if photo is None or not getattr(photo, "id", None):
                    raise ValueError("upload returned no photo")
                return _RawInputPhoto(
                    id=photo.id,
                    access_hash=photo.access_hash,
                    file_reference=photo.file_reference,
                )
            except Exception as e:
                logger.warning(
                    f"link_parse: wechat rich photo {idx} upload failed for "
                    f"{article.url}: {e.__class__.__name__}: {e}"
                )
                return None

    return list(
        await asyncio.gather(
            *(_upload_one(idx, url) for idx, url in enumerate(image_urls))
        )
    )


async def _send_wechat_media_group(
    client: PyrogramClient,
    message: Message,
    article: wechat_service.WechatArticle,
    lang: str,
) -> bool:
    """Download up to 10 images and send them as a media group.

    The caption (title/author/excerpt/link) is shown above the media using
    show_caption_above_media. Failed downloads are skipped; the rest still go
    out. Returns True when the group was sent; on total failure a rich text
    fallback is sent and False is returned.
    """
    caption = wechat_service.build_media_caption(article, lang)
    chat = message.chat
    assert chat is not None and chat.id is not None
    inputs: list[
        pyrogram.types.InputMediaPhoto
        | pyrogram.types.InputMediaVideo
        | pyrogram.types.InputMediaAudio
        | pyrogram.types.InputMediaDocument
    ] = []
    http_client = get_outbound_http_client(follow_redirects=True)
    sem = asyncio.Semaphore(4)

    async def _download_one(idx: int, image_url: str) -> bytes | None:
        async with sem:
            try:
                return await wechat_service.download_image(http_client, image_url)
            except Exception as e:
                logger.warning(
                    f"link_parse: wechat image {idx} download failed for "
                    f"{article.url}: {e.__class__.__name__}: {e}"
                )
                return None

    downloaded = await asyncio.gather(
        *(_download_one(idx, url) for idx, url in enumerate(article.images[:10]))
    )
    for data in downloaded:
        if data is None:
            continue
        inputs.append(
            pyrogram.types.InputMediaPhoto(
                media=io.BytesIO(data),
                caption=caption if not inputs else "",
                parse_mode=ParseMode.HTML,
            )
        )
    thread_id = forum_thread_id(message)
    send_extra: dict[str, Any] = {}
    if thread_id is not None:
        send_extra["message_thread_id"] = thread_id
    if not inputs:
        # All downloads failed: fall back to a rich text message.
        await _send_rich_reply(
            client,
            chat.id,
            wechat_service.build_rich_blocks(article, lang),
            [],
            message.id,
            message_thread_id=thread_id,
        )
        return False
    try:
        await client.send_media_group(
            chat.id,
            inputs,
            reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
            # Telegram's caption-above-media layout for the media group.
            show_caption_above_media=True,
            **send_extra,
        )
        return True
    except _EXPECTED_SEND_RESTRICTIONS:
        raise
    except Exception as e:
        # Telegram rejected the media group (e.g. PhotoInvalidDimensions):
        # still deliver the article as a rich text message.
        logger.warning(
            f"link_parse: wechat media group rejected for {article.url}: "
            f"{e.__class__.__name__}: {e}"
        )
        await _send_rich_reply(
            client,
            chat.id,
            wechat_service.build_rich_blocks(article, lang),
            [],
            message.id,
            message_thread_id=thread_id,
        )
        return False


# ---------------------------------------------------------------------------
# Social post sending helpers


async def _download_images(urls: list[str]) -> list[bytes]:
    """Download up to _MAX_IMAGES images concurrently; failed downloads are skipped."""
    http_client = get_outbound_http_client(follow_redirects=True)
    sem = asyncio.Semaphore(4)

    async def _fetch_one(url: str) -> bytes | None:
        async with sem:
            try:
                return await download_capped(
                    http_client, url, _MAX_DOWNLOAD_BYTES, timeout=_DOWNLOAD_TIMEOUT
                )
            except Exception:
                return None

    fetched = await asyncio.gather(*(_fetch_one(u) for u in urls[:_MAX_IMAGES]))
    return [data for data in fetched if data is not None]


def _build_caption(post: link_parse.SocialPost, lang: str) -> str:
    source_label = _SOURCE_LABELS.get(post.source, post.source)
    header_plain = f"[{source_label}]"
    title_plain = truncate_utf16(post.title, 200) if post.title else ""
    video_label = i18n.t("bot.msg.link_parse.video", locale=lang)
    video_plain = f"🎬 {video_label}" if post.video_url else ""
    view_label = i18n.t("bot.msg.link_parse.view_original", locale=lang)
    link_plain = f"🔗 {view_label}"
    overhead = (
        utf16_len(header_plain)
        + utf16_len(title_plain)
        + utf16_len(video_plain)
        + utf16_len(link_plain)
        + 16
    )
    text_budget = max(0, min(500, 1024 - overhead))

    lines: list[str] = [f"<b>{html_mod.escape(header_plain)}</b>"]
    if title_plain:
        lines.append(f"<b>{html_mod.escape(title_plain)}</b>")
    if post.text and text_budget > 0:
        lines.append(
            f"<blockquote expandable=true>{html_mod.escape(truncate_utf16(post.text, text_budget))}</blockquote>"
        )
    if post.video_url:
        lines.append(
            f'🎬 <a href="{html_mod.escape(post.video_url)}">{html_mod.escape(video_label)}</a>'
        )
    lines.append(
        f'🔗 <a href="{html_mod.escape(post.url)}">{html_mod.escape(view_label)}</a>'
    )
    return "\n".join(lines)


__all__ = ["parse_social_link"]
