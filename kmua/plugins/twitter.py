"""Native Twitter/X parsing via the FxEmbed API.

Detects twitter.com/x.com status links and delivers the tweet as a rich
message: author, full text, quoted tweet, and media (photos/videos/gifs) as a
media group when present. Runs at group -1 so it wins over the keyword-reply
and agent handlers at group 0; those exclude twitter links explicitly.
"""

import asyncio
import io

import httpx
import pyrogram
import pyrogram.errors
from pyrogram.client import Client as PyrogramClient

from kmua import common, database, i18n
from kmua.common.download import DownloadTooLargeError, download_capped
from kmua.common.http import get_outbound_http_client
from kmua.common.utils import (
    GROUP_CHAT_TYPES,
    forum_thread_id,
    truncate_utf16,
    utf16_len,
)
from kmua.config import app_config
from kmua.logger import logger
from kmua.services import twitter as twitter_service
from kmua.services.twitter import TWITTER_URL_RE

_DOWNLOAD_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
_MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024  # 200MB per media item
_MEDIA_FILE_ID_TTL = 86400

_EXPECTED_SEND_RESTRICTIONS = (
    pyrogram.errors.TopicClosed,
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChatSendPlainForbidden,
    pyrogram.errors.ChatSendMediaForbidden,
)


@PyrogramClient.on_message(pyrogram.filters.regex(TWITTER_URL_RE.pattern), group=-1)
async def parse_tweet(client: PyrogramClient, message: pyrogram.types.Message):
    chat = message.chat
    user = message.from_user or message.sender_chat
    if not user or not user.id or not chat or not chat.id:
        return
    if chat.type in GROUP_CHAT_TYPES:
        chat_config = await database.get_chat_config(chat.id)
        # The same link-parsing switch as artwork parsing governs tweets.
        if not chat_config.parse_links_enabled or not chat_config.parse_artwork_enabled:
            return
        # Per-site switch: "twitter" is off for this chat.
        if not chat_config.parse_sites_enabled.get("twitter", True):
            return
        lang = chat_config.lang
    else:
        user_config = await database.get_user_config(user.id)
        lang = user_config.lang
    if not message.matches or not message.text:
        return
    tweet_url = message.matches[0].group()
    if not tweet_url:
        return
    if not tweet_url.startswith("http"):
        tweet_url = "https://" + tweet_url

    try:
        await message.reply_chat_action(pyrogram.enums.ChatAction.TYPING)
    except Exception:
        pass
    tweet = await twitter_service.fetch_tweet(tweet_url)
    if tweet is None:
        return
    if not tweet.text and not tweet.media:
        return

    try:
        if tweet.media:
            await _send_tweet_media(client, message, tweet, lang)
        else:
            await message.reply_text(
                twitter_service.build_tweet_text(tweet, lang),
                parse_mode=pyrogram.enums.ParseMode.HTML,
                link_preview_options=pyrogram.types.LinkPreviewOptions(
                    is_disabled=True
                ),
            )
    except _EXPECTED_SEND_RESTRICTIONS as e:
        logger.warning(
            f"twitter: send skipped in chat {chat.id}: {e.__class__.__name__}"
        )
    except Exception as e:
        logger.error(f"twitter: send failed: {e.__class__.__name__}: {e}")


async def _cache_sent_media(
    ready: list[tuple[twitter_service.TweetMedia, str | bytes]],
    sent_msgs: list[pyrogram.types.Message],
) -> None:
    ttl = getattr(app_config, "cachettl_artwork_pic_file_id", _MEDIA_FILE_ID_TTL)
    for (media, data), msg in zip(ready, sent_msgs):
        if isinstance(data, str):
            continue
        file_id = None
        if msg.video:
            file_id = msg.video.file_id
        elif msg.animation:
            file_id = msg.animation.file_id
        elif msg.photo:
            file_id = msg.photo.file_id
        if file_id:
            await common.memttlcache.set(
                f"twitter:media_file_id:{media.url}", file_id, ttl=ttl
            )


async def _send_tweet_media(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    tweet: twitter_service.TweetData,
    lang: str,
) -> None:
    """Download up to 10 media items and send them as a media group with the
    tweet text as caption. Oversized videos fall back to lower-bitrate MP4
    variants; if nothing downloads the tweet falls back to a text message.
    """
    chat = message.chat
    assert chat is not None and chat.id is not None
    thread_id = forum_thread_id(message)
    inputs: list[
        pyrogram.types.InputMediaPhoto
        | pyrogram.types.InputMediaVideo
        | pyrogram.types.InputMediaAudio
        | pyrogram.types.InputMediaDocument
    ] = []
    http_client = get_outbound_http_client(follow_redirects=True)
    sem = asyncio.Semaphore(4)
    media_slice = tweet.media[:10]
    had_oversize = False

    async def _fetch_one(
        idx: int, media: twitter_service.TweetMedia
    ) -> tuple[twitter_service.TweetMedia, str | bytes] | None:
        nonlocal had_oversize
        async with sem:
            try:
                data = await _download_media(http_client, media)
                return media, data
            except DownloadTooLargeError as e:
                had_oversize = True
                logger.info(
                    f"twitter: media {idx} exceeds size cap across all variants for "
                    f"{tweet.url}: {e}"
                )
                if media.thumbnail_url:
                    try:
                        thumb_bytes = await download_capped(
                            http_client,
                            media.thumbnail_url,
                            20 * 1024 * 1024,
                            timeout=_DOWNLOAD_TIMEOUT,
                        )
                        return (
                            twitter_service.TweetMedia(
                                url=media.thumbnail_url, kind="photo"
                            ),
                            thumb_bytes,
                        )
                    except Exception:
                        pass
                return None
            except Exception as e:
                logger.warning(
                    f"twitter: media {idx} download failed for {tweet.url}: "
                    f"{e.__class__.__name__}: {e}"
                )
                return None

    downloaded = await asyncio.gather(
        *(_fetch_one(idx, media) for idx, media in enumerate(media_slice))
    )
    ready: list[tuple[twitter_service.TweetMedia, str | bytes]] = [
        item for item in downloaded if item is not None
    ]
    oversize_notice = (
        i18n.t("bot.msg.twitter.video_too_large", locale=lang) if had_oversize else None
    )
    if not ready:
        await message.reply_text(
            twitter_service.build_tweet_text(tweet, lang, notice=oversize_notice),
            parse_mode=pyrogram.enums.ParseMode.HTML,
            link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
        )
        return

    caption = _build_caption(tweet, lang, notice=oversize_notice)
    send_extra: dict[str, object] = {}
    if thread_id is not None:
        send_extra["message_thread_id"] = thread_id

    # A lone Twitter GIF (silent MP4) renders best as a native looping Telegram
    # animation; Telegram media groups do not accept InputMediaAnimation, so
    # GIFs mixed with other media are sent as silent InputMediaVideo items.
    if len(ready) == 1 and ready[0][0].kind == "gif":
        media, data = ready[0]
        upload = _prepare_upload(data, "animation.mp4")
        sent = await client.send_animation(
            chat.id,
            animation=upload,
            caption=caption,
            parse_mode=pyrogram.enums.ParseMode.HTML,
            width=media.width or 0,
            height=media.height or 0,
            duration=media.duration or 0,
            file_name="animation.mp4" if not isinstance(upload, str) else None,
            reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
            show_caption_above_media=True,
            **send_extra,
        )
        if sent is not None:
            await _cache_sent_media(ready, [sent])
        return

    for media, data in ready:
        item_caption = caption if not inputs else ""
        if media.kind in ("video", "gif"):
            is_gif = media.kind == "gif"
            fname = "gif.mp4" if is_gif else "video.mp4"
            upload = _prepare_upload(data, fname)
            inputs.append(
                pyrogram.types.InputMediaVideo(
                    media=upload,
                    caption=item_caption,
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                    width=media.width or 0,
                    height=media.height or 0,
                    duration=media.duration or 0,
                    file_name=fname if not isinstance(upload, str) else None,
                    supports_streaming=True,
                    no_sound=True if is_gif else None,
                )
            )
        else:
            upload = _prepare_upload(data, "photo.jpg")
            inputs.append(
                pyrogram.types.InputMediaPhoto(
                    media=upload,
                    caption=item_caption,
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
            )
    sent_msgs = await client.send_media_group(
        chat.id,
        inputs,
        reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
        show_caption_above_media=True,
        **send_extra,
    )
    if sent_msgs:
        await _cache_sent_media(ready, sent_msgs)


def _prepare_upload(data: str | bytes, filename: str) -> str | io.BytesIO:
    if isinstance(data, str):
        return data
    buf = io.BytesIO(data)
    buf.name = filename
    return buf


async def _download_media(
    client: httpx.AsyncClient, media: twitter_service.TweetMedia
) -> str | bytes:
    """Return a cached file_id or downloaded bytes, falling back to lower-bitrate
    MP4 variants when the primary video exceeds `_MAX_DOWNLOAD_BYTES` or the CDN
    rejects an oversized response (e.g. HTTP 503 Response object too large)."""
    cached = await common.memttlcache.get(f"twitter:media_file_id:{media.url}")
    if cached:
        return cached
    candidates = [media.url, *media.fallback_urls]
    last_oversize: DownloadTooLargeError | None = None
    last_error: Exception | None = None
    for idx, url in enumerate(candidates):
        try:
            data = await download_capped(
                client, url, _MAX_DOWNLOAD_BYTES, timeout=_DOWNLOAD_TIMEOUT
            )
            if idx > 0:
                logger.info(
                    f"twitter: fell back to variant #{idx} for {media.url} "
                    f"({len(data)} bytes)"
                )
            return data
        except DownloadTooLargeError as e:
            last_oversize = e
            continue
        except httpx.HTTPStatusError as e:
            last_error = e
            status = e.response.status_code if e.response is not None else 0
            # CDN returns 503 "Response object too large" on huge video streams;
            # treat it as oversize even if every variant returns 503.
            if status == 503:
                last_oversize = DownloadTooLargeError(str(e))
                continue
            if idx + 1 < len(candidates):
                continue
            raise
    if last_oversize is not None:
        raise last_oversize
    if last_error is not None:
        raise last_error
    raise DownloadTooLargeError(f"{media.url}: no downloadable media variants")


def _build_caption(
    tweet: twitter_service.TweetData, lang: str, *, notice: str | None = None
) -> str:
    """Short HTML caption for the media group (<= 1024 rendered chars)."""
    import html as html_mod

    author_plain = ""
    author_html = ""
    if tweet.author_name:
        handle = f"@{tweet.author_screen_name}" if tweet.author_screen_name else ""
        author_plain = f"{tweet.author_name} {handle}".rstrip()
        author_html = (
            f"<b>{html_mod.escape(tweet.author_name)}</b> {html_mod.escape(handle)}".rstrip()
        )
    view_label = i18n.t("bot.msg.twitter.view_original", locale=lang)
    link_plain = f"🔗 {view_label}"
    link_html = (
        f'🔗 <a href="{html_mod.escape(tweet.url)}">{html_mod.escape(view_label)}</a>'
    )
    notice_plain = notice.strip() if notice else ""

    overhead = (
        utf16_len(author_plain)
        + utf16_len(link_plain)
        + (utf16_len(notice_plain) + 2 if notice_plain else 0)
        + 12
    )
    text_budget = max(0, min(300, 1024 - overhead))

    lines: list[str] = []
    if author_html:
        lines.append(author_html)
    if tweet.text and text_budget > 0:
        lines.append(
            f"<blockquote expandable=true>{html_mod.escape(truncate_utf16(tweet.text, text_budget))}</blockquote>"
        )
    if notice_plain:
        lines.append(html_mod.escape(notice_plain))
    lines.append(link_html)
    return "\n".join(lines)


__all__ = ["parse_tweet"]
