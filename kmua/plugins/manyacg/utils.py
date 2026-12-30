import asyncio
import html
import io
import re
from typing import BinaryIO

import aiofiles
import httpx
from PIL import Image

from kmua import common, i18n
from kmua.common.download import download_capped
from kmua.common.utils import truncate_utf16, utf16_len
from kmua.config import app_config
from kmua.logger import logger
from kmua.services.manyacg import FetchedArtwork, FetchedPicture, FetchedVideo

_max_size = 2560
_MAX_PICTURE_BYTES = 100 * 1024 * 1024
_MAX_VIDEO_BYTES = 1024 * 1024 * 1024
_BILI_OPUS_BARE_RE = re.compile(r"^(https?://)bilibili\.com(/opus/\d+)", re.IGNORECASE)


def normalize_artwork_url(artwork_url: str) -> str:
    """Ensure scheme and canonical host expected by ManyACG's fetch endpoint."""
    url = artwork_url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return _BILI_OPUS_BARE_RE.sub(r"\1www.bilibili.com\2", url)


def build_setu_caption(source_url: str, title: str) -> str:
    """HTML caption for /setu and send_anime_photo, guaranteed <= 1024 UTF-16 units."""
    clean_title = truncate_utf16((title or "Artwork").strip(), 900)
    return f"<a href='{html.escape(source_url, quote=True)}'>{html.escape(clean_title)}</a>"


def build_artwork_caption(
    artwork: FetchedArtwork, media_count: int, lang: str
) -> str:
    """HTML caption for parse_artwork, budgeted to stay within Telegram's 1024 UTF-16 cap."""
    title_plain = truncate_utf16((artwork.title or "Artwork").strip(), 200)
    suffix_plain = ""
    suffix_html = ""
    if media_count > 10:
        count_text = i18n.t(
            "bot.msg.manyacg.artwork_pictures_count",
            locale=lang,
        ).format(count=media_count)
        suffix_plain += count_text
        suffix_html += count_text
        if artwork.cache_id:
            see_full = i18n.t("bot.msg.manyacg.seefull", locale=lang)
            suffix_plain += f" {see_full}"
            suffix_html += (
                f" <a href='https://t.me/{app_config.manyacg_bot}/?start=info_{artwork.cache_id}'>"
                f"{html.escape(see_full)}</a>"
            )

    # Budget rendered (plain-text) length <= 1024 UTF-16 code units.
    overhead = utf16_len(title_plain) + utf16_len(suffix_plain) + 12
    desc_budget = max(0, 1024 - overhead)
    desc_plain = truncate_utf16((artwork.description or "").strip(), desc_budget)

    parts = [
        f"<a href='{html.escape(artwork.source_url, quote=True)}'>{html.escape(title_plain)}</a>"
    ]
    if desc_plain:
        parts.append(f"<blockquote expandable=true>{html.escape(desc_plain)}</blockquote>")
    caption = "\n".join(parts)
    if suffix_html:
        caption += suffix_html
    return caption


async def _stream_video_capped(
    client: httpx.AsyncClient, url: str, save_path: str
) -> None:
    """Stream a video to disk, aborting past the byte cap (the declared
    Content-Length can be missing or wrong). Removes the partial file."""
    written = 0
    try:
        async with aiofiles.open(save_path, "wb") as f:
            async with client.stream("GET", url, timeout=120) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes():
                    written += len(chunk)
                    if written > _MAX_VIDEO_BYTES:
                        raise ValueError("Video file too large")
                    await f.write(chunk)
    except BaseException:
        import pathlib

        pathlib.Path(save_path).unlink(missing_ok=True)
        raise


def _to_rgb_on_white(image: Image.Image) -> Image.Image:
    """Convert any PIL image to RGB, compositing transparent pixels onto white."""
    if image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    if image.mode == "RGB":
        return image
    return image.convert("RGB")


def _resize_image(pic_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(pic_bytes)) as image:
        ratio = _max_size / max(image.width, image.height)

        if ratio < 1:
            new_size = (int(image.width * ratio), int(image.height * ratio))
            image = image.resize(new_size, Image.Resampling.LANCZOS)

        output = io.BytesIO()
        _to_rgb_on_white(image).save(output, format="JPEG", quality=90)
        processed_bytes = output.getvalue()
        output.close()
        return processed_bytes


def _ensure_telegram_photo_bytes(pic_bytes: bytes) -> tuple[bytes, str]:
    """Convert WebP/AVIF or oversized images to Telegram-compatible JPEG.

    Returns ``(image_bytes, file_extension)``.
    """
    with Image.open(io.BytesIO(pic_bytes)) as image:
        fmt = (image.format or "").upper()
        needs_convert = (
            fmt not in ("JPEG", "PNG")
            or len(pic_bytes) >= 1024 * 1024 * 10
            or image.width + image.height >= 10000
        )
        if not needs_convert:
            return pic_bytes, ("png" if fmt == "PNG" else "jpg")
        ratio = _max_size / max(image.width, image.height)
        if ratio < 1:
            new_size = (int(image.width * ratio), int(image.height * ratio))
            image = image.resize(new_size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        _to_rgb_on_white(image).save(output, format="JPEG", quality=90)
        return output.getvalue(), "jpg"


async def download_setu_photo(
    client: httpx.AsyncClient,
    regular_url: str,
    picture_id: str | None = None,
) -> io.BytesIO:
    """Download a ManyACG picture and normalize it to a Telegram-safe upload."""
    candidates: list[str] = []
    if regular_url:
        candidates.append(regular_url)
    if picture_id and app_config.manyacg_api_url:
        file_url = f"{app_config.manyacg_api_url.rstrip('/')}/picture/file/{picture_id}"
        if file_url not in candidates:
            candidates.append(file_url)
    last_err: Exception | None = None
    for url in candidates:
        try:
            raw = await download_capped(client, url, _MAX_PICTURE_BYTES, timeout=30)
            converted, ext = await asyncio.to_thread(_ensure_telegram_photo_bytes, raw)
            buf = io.BytesIO(converted)
            buf.name = f"setu.{ext}"
            return buf
        except Exception as e:
            last_err = e
            continue
    assert last_err is not None
    raise last_err


async def prepare_media(
    client: httpx.AsyncClient,
    media: FetchedPicture | FetchedVideo,
    save_path: str | None = None,
) -> str | BinaryIO:
    media_url = ""
    if isinstance(media, FetchedPicture):
        media_url = media.original
    elif isinstance(media, FetchedVideo):
        media_url = media.url
    if media_url == "":
        raise ValueError("Unsupported media type")
    cache: str | None = await common.memttlcache.get(
        f"artwork:media_file_id:{media_url}"
    )
    if cache is not None:
        return cache
    if isinstance(media, FetchedPicture):
        urls = [media.original]
        if media.thumbnail and media.thumbnail != media.original:
            urls.append(media.thumbnail)
        last_status_err: httpx.HTTPStatusError | None = None
        fallback_403_url: str | None = None
        for candidate in urls:
            try:
                media_bytes: bytes = await download_capped(
                    client, candidate, _MAX_PICTURE_BYTES, timeout=60
                )
                if (
                    len(media_bytes) >= 1024 * 1024 * 10
                    or media.width + media.height >= 10000
                ):
                    media_bytes = await asyncio.to_thread(_resize_image, media_bytes)
                buf = io.BytesIO(media_bytes)
                buf.name = media.file_name or "artwork.jpg"
                return buf
            except httpx.HTTPStatusError as e:
                last_status_err = e
                if (
                    fallback_403_url is None
                    and e.response is not None
                    and e.response.status_code == 403
                ):
                    fallback_403_url = candidate
                continue
        # When upstream CDN blocks our server IP (e.g. Cloudflare 403 on cdn.donmai.us),
        # hand only the URL that actually returned 403 to Telegram's server-side fetcher.
        if fallback_403_url is not None:
            logger.warning(
                f"manyacg: direct download 403 for {fallback_403_url}; "
                "falling back to Telegram URL fetch"
            )
            return fallback_403_url
        if last_status_err is not None:
            raise last_status_err
    if isinstance(media, FetchedVideo):
        if save_path is not None:
            try:
                await _stream_video_capped(client, media.url, save_path)
                return save_path
            except httpx.HTTPStatusError as e:
                if e.response is not None and e.response.status_code == 403:
                    logger.warning(
                        f"manyacg: direct video download 403 for {media.url}; "
                        "falling back to Telegram URL fetch"
                    )
                    return media.url
                raise
        video_bytes: bytes = await download_capped(
            client, media.url, _MAX_VIDEO_BYTES, timeout=120
        )
        buf = io.BytesIO(video_bytes)
        buf.name = "video.mp4"
        return buf
    raise ValueError("Unsupported media type")
