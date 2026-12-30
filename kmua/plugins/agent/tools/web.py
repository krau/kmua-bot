import asyncio
import mimetypes
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp
from pydantic_ai import ModelRetry, RunContext
from pyrogram.errors import ChannelInvalid, ChannelPrivate, MessageIdsEmpty
from pyrogram.types import Message

from kmua.common.safe_http import (
    UnsafeUrlError,
    is_safe_web_url,
    safe_download,
)
from kmua.common.utils import is_explicit_reply
from kmua.config import app_config
from kmua.database import get_chat_by_id
from kmua.logger import logger

from .. import datatype

MAX_CONTENT_LENGTH = 64000


@dataclass
class WebFetchResult:
    success: bool
    url: str
    content: str | None = None
    error: str | None = None
    binary: bytes | None = None
    media_type: str | None = None


def _truncate(text: str) -> str:
    if len(text) > MAX_CONTENT_LENGTH:
        return (
            text[:MAX_CONTENT_LENGTH]
            + f"\n\n[Content truncated at {MAX_CONTENT_LENGTH} characters]"
        )
    return text


def _looks_like_text(raw: bytes) -> bool:
    if not raw:
        return True
    if b"\x00" in raw:
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    controls = sum(1 for char in text if ord(char) < 32 and char not in "\n\r\t\f")
    return controls <= max(1, len(text) // 100)


def _is_text_media_type(media_type: str | None) -> bool:
    if not media_type:
        return False
    base = media_type.split(";", 1)[0].strip().lower()
    return base.startswith("text/") or base in {
        "application/json",
        "application/javascript",
        "application/ld+json",
        "application/xml",
        "application/xhtml+xml",
        "application/yaml",
        "application/toml",
        "application/x-www-form-urlencoded",
    }


def _guess_direct_media_type(url: str) -> str | None:
    """Return MIME type when URL path clearly points to a direct media/binary file."""
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    guessed, _ = mimetypes.guess_type(path)
    if guessed and not _is_text_media_type(guessed):
        return guessed.lower()
    return None


def _can_inspect_media(
    ctx: RunContext[datatype.ContextDeps] | None, media_type: str
) -> bool:
    """Whether the current agent run can inspect a binary payload of *media_type*."""
    if not app_config.agent_multimodal:
        return False
    if app_config.agent_multimodal_mode == "transcribe":
        if media_type.startswith("image/"):
            return "photo" in app_config.agent_multimodal_inputs
        if media_type.startswith("video/"):
            return "video" in app_config.agent_multimodal_inputs
        if media_type.startswith("audio/"):
            return "audio" in app_config.agent_multimodal_inputs
        return media_type in app_config.agent_multimodal_inputs
    if ctx is None:
        return False
    from .io.media import _run_model_accepts_media

    return _run_model_accepts_media(ctx, media_type)


def _extract_html_metadata(soup: Any) -> str:
    """Fallback metadata summary when a JS-heavy page yields empty visible text."""
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    og_title = ""
    desc = ""
    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").strip().lower()
        content = (meta.get("content") or "").strip()
        if not content:
            continue
        if prop in ("og:title", "twitter:title") and not og_title:
            og_title = content
        elif prop in ("description", "og:description", "twitter:description") and not desc:
            desc = content
    parts: list[str] = []
    heading = og_title or title
    if heading:
        parts.append(heading)
    if desc and desc != heading:
        parts.append(desc)
    return "\n\n".join(parts)


def _response_text(raw: bytes | str) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw, "html.parser")
        meta_fallback = _extract_html_metadata(soup)
        for tag in soup(["script", "style", "nav", "footer", "aside", "noscript"]):
            tag.decompose()
        target = soup.body if soup.body is not None else soup
        body = target.get_text("\n", strip=True)
        if body:
            return body
        return meta_fallback
    except Exception:
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return raw


async def _fetch_twitter_url(url: str) -> WebFetchResult | None:
    """Resolve Twitter/X status or profile URLs via FxEmbed API."""
    from kmua.services import twitter as twitter_service

    if twitter_service.extract_any_tweet_id(url) is not None:
        tweet = await twitter_service.fetch_tweet(url)
        if tweet is not None:
            content = twitter_service.format_tweet_markdown(tweet)
            if content:
                return WebFetchResult(success=True, url=url, content=_truncate(content))
        return WebFetchResult(
            success=False,
            url=url,
            error="Tweet could not be fetched (it may be deleted, private, or unavailable)",
        )

    handle = twitter_service.extract_twitter_profile(url)
    if handle is not None:
        profile = await twitter_service.fetch_twitter_profile(handle)
        if profile is not None:
            content = twitter_service.format_profile_markdown(profile)
            if content:
                return WebFetchResult(success=True, url=url, content=_truncate(content))
        return WebFetchResult(
            success=False,
            url=url,
            error=f"Twitter/X profile @{handle} could not be fetched",
        )
    return None


async def _fetch_http(url: str) -> WebFetchResult:
    timeout = app_config.agent_webfetch_timeout or 30
    try:
        downloaded = await safe_download(url, timeout=float(timeout))
    except UnsafeUrlError as e:
        return WebFetchResult(success=False, url=url, error=str(e))
    except TimeoutError:
        logger.warning(f"webfetch timed out for {url}")
        return WebFetchResult(
            success=False,
            url=url,
            error="Fetch timed out",
        )
    except Exception as e:
        logger.error(f"webfetch error for {url}: {e.__class__.__name__}: {e}")
        return WebFetchResult(
            success=False,
            url=url,
            error=f"{e.__class__.__name__}: {e}",
        )
    media_type = downloaded.media_type
    guessed, _ = mimetypes.guess_type(urlparse(url).path)
    guessed_is_binary = bool(guessed and not _is_text_media_type(guessed))
    is_text = (
        False
        if guessed_is_binary or (media_type and not _is_text_media_type(media_type))
        else await asyncio.to_thread(_looks_like_text, downloaded.data)
    )
    is_binary = not is_text
    if is_binary:
        return WebFetchResult(
            success=True,
            url=url,
            binary=downloaded.data,
            media_type=media_type or "application/octet-stream",
        )
    text = await asyncio.to_thread(_response_text, downloaded.data)
    if not text.strip():
        return WebFetchResult(
            success=False,
            url=url,
            error="Page returned empty content",
        )
    return WebFetchResult(success=True, url=url, content=_truncate(text))


def _resolve_crawl_proxy() -> str | None:
    """Return explicit Crawl4AI per-request proxy, if configured.

    Do not fall back to ``outbound_proxy``: Crawl4AI >= 0.9 forbids
    ``browser_config.proxy_config`` in REST request bodies (400) and expects
    server-side ``CRAWL4AI_UPSTREAM_PROXY`` / ``HTTP_PROXY`` instead.
    """
    raw = getattr(app_config, "agent_crawl_api_proxy", None)
    if raw:
        stripped = str(raw).strip()
        if stripped:
            return stripped
    return None


def _build_crawl_proxy_config(proxy_url: str) -> dict[str, str]:
    """Convert an HTTP/SOCKS5 proxy URL into Crawl4AI's `browser_config.proxy_config`."""
    parsed = urlparse(proxy_url)
    host = parsed.hostname or ""
    if not host:
        raise ValueError("Invalid proxy URL: missing host")
    scheme = (parsed.scheme or "http").lower()
    if scheme == "socks5h":
        # Chromium resolves DNS remotely over socks5:// and rejects socks5h://.
        scheme = "socks5"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server = f"{scheme}://{host}"
    if parsed.port is not None:
        server = f"{server}:{parsed.port}"
    cfg: dict[str, str] = {"server": server}
    if parsed.username is not None:
        cfg["username"] = unquote(parsed.username)
    if parsed.password is not None:
        cfg["password"] = unquote(parsed.password)
    return cfg


async def _fetch_crawl_api(url: str) -> WebFetchResult:
    from kmua.common.http import resolve_outbound_proxy

    crawl_proxy = _resolve_crawl_proxy()
    if (
        getattr(app_config, "outbound_proxy_required", False)
        and not crawl_proxy
        and not resolve_outbound_proxy()
    ):
        return WebFetchResult(
            success=False,
            url=url,
            error="External web fetch is disabled because no outbound proxy is configured",
        )
    if not await asyncio.to_thread(is_safe_web_url, url):
        return WebFetchResult(
            success=False, url=url, error="URL is not a public internet address"
        )
    api_url = app_config.agent_crawl_api_url
    if not api_url:
        raise ValueError("Crawl API URL is not configured")
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if app_config.agent_crawl_api_token:
        headers["Authorization"] = f"Bearer {app_config.agent_crawl_api_token}"

    browser_config: dict[str, Any] = {"headless": True}
    if crawl_proxy:
        try:
            browser_config["proxy_config"] = _build_crawl_proxy_config(crawl_proxy)
        except ValueError:
            return WebFetchResult(
                success=False,
                url=url,
                error="External web fetch is unavailable due to an invalid proxy configuration",
            )

    payload: dict[str, Any] = {
        "urls": [url],
        "browser_config": browser_config,
        "crawler_config": {
            "word_count_threshold": 10,
            "excluded_tags": ["nav", "footer", "aside", "script", "style"],
        },
    }

    timeout = aiohttp.ClientTimeout(total=app_config.agent_crawl_api_timeout)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{api_url.rstrip('/')}/crawl",
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status == 408:
                    return WebFetchResult(
                        success=False,
                        url=url,
                        error="Crawl API timed out",
                    )
                if resp.status in (401, 403):
                    return WebFetchResult(
                        success=False,
                        url=url,
                        error=(f"Crawl API rejected the request (HTTP {resp.status})"),
                    )
                resp.raise_for_status()
                data: dict[str, Any] = await resp.json()
    except TimeoutError:
        return WebFetchResult(
            success=False,
            url=url,
            error=(
                "Crawl API timed out after "
                f"{app_config.agent_crawl_api_timeout}s (agent_crawl_api_timeout)"
            ),
        )
    except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as e:
        return WebFetchResult(
            success=False,
            url=url,
            error=await _crawl_api_error(api_url, e),
        )

    if not data.get("success"):
        results = data.get("results") or []
        err = results[0].get("error_message") if results else None
        return WebFetchResult(
            success=False,
            url=url,
            error=err or "Crawl API returned failure",
        )

    results = data.get("results") or []
    if not results:
        return WebFetchResult(
            success=False,
            url=url,
            error="Crawl API returned no results",
        )

    md = results[0].get("markdown") or {}
    if isinstance(md, dict):
        text: str = (md.get("raw_markdown") or md.get("fit_markdown") or "").strip()
    else:
        text = str(md).strip()
    if not text:
        raw_html = results[0].get("cleaned_html") or results[0].get("html") or ""
        if isinstance(raw_html, str) and raw_html.strip():
            text = (await asyncio.to_thread(_response_text, raw_html)).strip()
    if not text:
        return WebFetchResult(
            success=False,
            url=url,
            error="Page returned empty content",
        )
    return WebFetchResult(success=True, url=url, content=_truncate(text))


async def _crawl_api_error(api_url: str, error: Exception) -> str:
    """Explain a crawl API connection failure from the one endpoint needing no token.

    Since 0.9 the server serves an authenticated API only: without
    `CRAWL4AI_API_TOKEN` it binds the container's own loopback, and a published port
    then accepts and resets every request. `/health` stays public, so probing it
    tells "nothing is serving that address" apart from "the server dropped this
    request".
    """
    base = api_url.rstrip("/")
    status: int | None = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
            async with s.get(f"{base}/health") as resp:
                status = resp.status
    except Exception:
        status = None

    if status is None:
        return (
            f"Crawl API at {base} dropped the connection ({error.__class__.__name__})."
        )
    return (
        f"Crawl API at {base} answered /health with HTTP {status} but dropped the "
        f"crawl request ({error.__class__.__name__})"
    )


def _is_telegram_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.netloc.lower() in ("t.me", "telegram.me")
    except Exception:
        return False


def _parse_telegram_message_url(url: str) -> tuple[str | None, int | None, int | None]:
    """Parse a Telegram message URL into (username_or_chat_id, message_id, comment_id).

    For private chats (t.me/c/xxx), username_or_chat_id is the chat id as a
    string without the -100 prefix; for public chats (t.me/username) it is the
    username. comment_id is only present for comments section URLs.
    """
    if not _is_telegram_url(url):
        return (None, None, None)

    patterns = [
        r"https?://t\.me/c/(\d+)/(\d+)",
        r"https?://t\.me/([a-zA-Z0-9_]{5,32})/(\d+)(?:\?comment=(\d+))?",
    ]

    for pattern in patterns:
        match = re.match(pattern, url)
        if match:
            groups = match.groups()
            if len(groups) >= 2:
                username_or_id = groups[0]
                message_id = int(groups[1])
                comment_id = int(groups[2]) if len(groups) > 2 and groups[2] else None
                return (username_or_id, message_id, comment_id)

    return (None, None, None)


async def _fetch_telegram_message(
    ctx: RunContext[datatype.ContextDeps], url: str
) -> WebFetchResult | None:
    """Fetch Telegram message using client if allowed by privacy settings.

    Only fetches messages from:
    1. Public groups/channels (have username)
    2. Current chat

    Returns None if URL is not a Telegram message link or access is not allowed.
    """
    parsed = _parse_telegram_message_url(url)
    username_or_id, message_id, comment_id = parsed

    if username_or_id is None or message_id is None:
        return None

    client = ctx.deps.client
    current_chat_id = ctx.deps.chat_id

    try:
        if username_or_id.isdigit():
            # t.me/c/...: convert to the full -100xxxxxxxxx chat id
            target_chat_id = int(f"-100{username_or_id}")

            if target_chat_id != current_chat_id:
                return WebFetchResult(
                    success=False,
                    url=url,
                    error="This is a Telegram message link but you cannot access private group/channel messages from other chats for privacy reasons",
                )
        else:
            current_chat_data = await get_chat_by_id(current_chat_id)
            if (
                current_chat_data
                and current_chat_data.username
                and current_chat_data.username.lower() == username_or_id.lower()
            ):
                target_chat_id = current_chat_id
            else:
                target_chat_id = username_or_id

        if comment_id:
            # The comment lives in the linked discussion group; fetch the
            # original post first.
            try:
                original_msg = await client.get_messages(target_chat_id, message_id)
                if not original_msg:
                    return WebFetchResult(
                        success=False,
                        url=url,
                        error="Original message not found",
                    )

                if original_msg.link:
                    comment_msg = await client.get_messages(target_chat_id, comment_id)
                    if comment_msg:
                        return _format_telegram_message(
                            comment_msg, url, is_comment=True
                        )
            except Exception as e:
                logger.warning(f"Failed to fetch comment from {url}: {e}")
                # Fallback: try to fetch at least the original message
                pass

        message = await client.get_messages(target_chat_id, message_id)
        if not message:
            return WebFetchResult(
                success=False,
                url=url,
                error="Message not found or access denied",
            )

        return _format_telegram_message(message, url)

    except (ChannelInvalid, ChannelPrivate):
        return WebFetchResult(
            success=False,
            url=url,
            error="Cannot access this chat - it may be private or you are not a member",
        )
    except MessageIdsEmpty:
        return WebFetchResult(
            success=False,
            url=url,
            error="Message not found",
        )
    except Exception as e:
        logger.warning(f"Failed to fetch Telegram message from {url}: {e}")
        return None


def _format_telegram_message(
    message: Message, url: str, is_comment: bool = False
) -> WebFetchResult:
    parts = []

    if is_comment:
        parts.append("[This is a comment/reply message]")

    sender_name = "Unknown"
    if message.from_user:
        sender_name = message.from_user.first_name or ""
        if message.from_user.last_name:
            sender_name += f" {message.from_user.last_name}"
        if message.from_user.username:
            sender_name += f" (@{message.from_user.username})"
    elif message.sender_chat:
        sender_name = message.sender_chat.title or "Channel"

    parts.append(f"From: {sender_name}")

    if message.date:
        parts.append(f"Date: {message.date.isoformat()}")

    content_parts: list[str] = []

    if message.text:
        content_parts.append(message.text)

    if message.caption:
        content_parts.append(f"[Caption]: {message.caption}")

    if message.photo:
        content_parts.append("[Contains photo]")
    elif message.video:
        content_parts.append("[Contains video]")
    elif message.audio:
        content_parts.append(f"[Contains audio: {message.audio.title or 'Unknown'}]")
    elif message.voice:
        content_parts.append("[Contains voice message]")
    elif message.document:
        content_parts.append(
            f"[Contains document: {message.document.file_name or 'Unknown'}]"
        )
    elif message.sticker:
        content_parts.append(f"[Contains sticker: {message.sticker.emoji or ''}]")
    elif message.poll:
        content_parts.append(f"[Contains poll: {message.poll.question}]")

    if message.forward_from or message.forward_from_chat:
        if message.forward_from_chat:
            fwd_name = message.forward_from_chat.title or "Unknown channel"
            if message.forward_from_message_id:
                fwd_name += f" (message {message.forward_from_message_id})"
        else:
            fwd_name = (
                message.forward_from.first_name if message.forward_from else "Unknown"
            )
        parts.append(f"Forwarded from: {fwd_name}")

    if is_explicit_reply(message) and message.reply_to_message:
        parts.append(f"[This is a reply to message {message.reply_to_message.id}]")

    if content_parts:
        parts.append("\n--- Content ---\n" + "\n".join(content_parts))

    content = "\n".join(parts)
    return WebFetchResult(success=True, url=url, content=_truncate(content))


async def fetch_web_page(
    ctx: RunContext[datatype.ContextDeps], url: str
) -> WebFetchResult:
    """Fetch a web page and return its content as Markdown.

    Internal helper backing the http(s):// branch of the agent's read tool.
    """
    if not url.startswith(("http://", "https://")):
        raise ModelRetry("URL must start with http:// or https://")
    if not await asyncio.to_thread(is_safe_web_url, url):
        raise ModelRetry("URL is not a public internet address")

    if _is_telegram_url(url):
        tg_result = await _fetch_telegram_message(ctx, url)
        if tg_result is not None:
            return tg_result

    twitter_result = await _fetch_twitter_url(url)
    if twitter_result is not None:
        return twitter_result

    direct_media_type = _guess_direct_media_type(url)
    if direct_media_type is not None:
        if not _can_inspect_media(ctx, direct_media_type):
            return WebFetchResult(
                success=True,
                url=url,
                content=(
                    f"{url} points to binary/media content ({direct_media_type}). "
                    "The current model cannot inspect this media, so it was not downloaded."
                ),
            )
        return await _fetch_http(url)

    try:
        if app_config.agent_crawl_api_url:
            crawl_result = await _fetch_crawl_api(url)
            if crawl_result.success:
                return crawl_result
            if crawl_result.error == "Page returned empty content":
                http_fallback = await _fetch_http(url)
                if http_fallback.success:
                    return http_fallback
                return WebFetchResult(
                    success=False,
                    url=url,
                    error=(
                        "Page returned empty content "
                        "(site may require login, JavaScript, or block automated access)"
                    ),
                )
            return crawl_result
        return await _fetch_http(url)
    except TimeoutError:
        logger.warning(f"webfetch timed out for {url}")
        return WebFetchResult(
            success=False,
            url=url,
            error="Fetch timed out",
        )
    except Exception as e:
        logger.error(f"webfetch error for {url}: {e.__class__.__name__}: {e}")
        return WebFetchResult(
            success=False,
            url=url,
            error=f"{e.__class__.__name__}: {e}",
        )


__all__ = ["fetch_web_page"]
