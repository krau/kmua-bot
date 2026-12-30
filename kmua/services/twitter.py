"""Twitter/X article parsing via the FxEmbed (FxTwitter) API.

Fetches tweet data from a FxEmbed-compatible instance (default public
``https://api.fxtwitter.com``) and normalizes it for delivery: full text,
author, timestamp and media (photos, videos, gifs) in document order. Pure
parsing functions are separated from network I/O for testability.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from kmua import common
from kmua.config import app_config
from kmua.logger import logger

# Fetched tweets are cached per tweet id for 30 minutes. Tweets can be
# edited/deleted, so keep the stale window short; media file ids are cached
# separately per URL (see plugins/twitter.py).
_TWEET_CACHE_TTL = 1800

# twitter.com/<handle>/status/<id> or x.com/... (no scheme, substring match)
TWITTER_URL_RE = re.compile(r"(?:twitter|x)\.com/([^/]+)/status/(\d+)", re.IGNORECASE)

# Extended status matcher for agent `read` (also matches fx/vx mirrors).
_ANY_TWITTER_STATUS_RE = re.compile(
    r"(?:(?:www|mobile)\.)?(?:twitter|x|fxtwitter|vxtwitter|fixupx|fixvx)\.com/([^/?#]+)/status/(\d+)",
    re.IGNORECASE,
)

# Profile URL matcher: https://x.com/<screen_name> (excluding reserved paths)
_TWITTER_PROFILE_RE = re.compile(
    r"^https?://(?:(?:www|mobile)\.)?(?:twitter|x|fxtwitter|vxtwitter|fixupx|fixvx)\.com/([A-Za-z0-9_]{1,15})/?(?:\?.*)?$",
    re.IGNORECASE,
)
_TWITTER_RESERVED_PATHS = frozenset(
    {
        "home",
        "explore",
        "search",
        "notifications",
        "messages",
        "i",
        "settings",
        "compose",
        "login",
        "logout",
        "signup",
        "intent",
        "hashtag",
        "share",
        "tos",
        "privacy",
    }
)

_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_MAX_TEXT_CHARS = 3400
_MAX_MEDIA = 10


@dataclass(slots=True)
class TweetMedia:
    url: str
    kind: str  # "photo" | "video" | "gif"
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    thumbnail_url: str | None = None
    fallback_urls: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TwitterProfile:
    screen_name: str
    name: str
    url: str
    description: str = ""
    followers: int | None = None
    following: int | None = None
    tweets: int | None = None
    likes: int | None = None
    location: str = ""
    joined: str = ""


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


@dataclass(slots=True)
class TweetData:
    url: str
    tweet_id: str
    text: str
    author_name: str
    author_screen_name: str
    created_timestamp: int | None = None
    media: list[TweetMedia] = field(default_factory=list)
    quote_text: str | None = None


def extract_tweet_id(text: str) -> str | None:
    """Extract the numeric tweet id from a twitter/x.com status URL."""
    match = TWITTER_URL_RE.search(text)
    if not match:
        return None
    return match.group(2)


def extract_any_tweet_id(url: str) -> str | None:
    """Extract numeric tweet id from twitter/x/fxtwitter/vxtwitter status URLs."""
    match = _ANY_TWITTER_STATUS_RE.search(url)
    if not match:
        return None
    return match.group(2)


def extract_twitter_profile(url: str) -> str | None:
    """Extract screen_name from a Twitter/X profile URL, or None if not a profile."""
    match = _TWITTER_PROFILE_RE.match(url.strip())
    if not match:
        return None
    handle = match.group(1)
    if handle.lower() in _TWITTER_RESERVED_PATHS:
        return None
    return handle


def _extract_mp4_fallbacks(item: dict[str, Any], primary_url: str) -> list[str]:
    """Collect lower-bitrate MP4 variants from FxEmbed `formats`, highest first."""
    formats = item.get("formats")
    if not isinstance(formats, list):
        return []
    candidates: list[tuple[int, str]] = []
    seen = {primary_url}
    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        f_url = fmt.get("url")
        if not isinstance(f_url, str) or not f_url.startswith("http") or f_url in seen:
            continue
        container = str(fmt.get("container") or "").lower()
        if container != "mp4" and ".mp4" not in f_url.lower():
            continue
        bitrate = _opt_int(fmt.get("bitrate")) or 0
        seen.add(f_url)
        candidates.append((bitrate, f_url))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [f_url for _, f_url in candidates]


def parse_tweet_response(data: dict[str, Any], tweet_url: str) -> TweetData | None:
    """Normalize a FxEmbed v2 response into TweetData.

    Pure function. Returns None when the response carries no status (deleted,
    private, rate-limited).
    """
    raw_status = data.get("status")
    if not isinstance(raw_status, dict):
        return None
    status: dict[str, Any] = raw_status
    tweet_id = str(status.get("id", ""))
    if not tweet_id:
        return None
    raw_author = data.get("author")
    author: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
    media = status.get("media")
    media_items: list[TweetMedia] = []
    if isinstance(media, dict):
        for item in media.get("all") or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            kind = item.get("type")
            if kind == "animated_gif":
                kind = "gif"
            if (
                isinstance(url, str)
                and url.startswith("http")
                and kind
                in (
                    "photo",
                    "video",
                    "gif",
                )
            ):
                thumb = item.get("thumbnail_url")
                fallback_urls = (
                    _extract_mp4_fallbacks(item, url) if kind == "video" else []
                )
                media_items.append(
                    TweetMedia(
                        url=url,
                        kind=kind,
                        width=_opt_int(item.get("width")),
                        height=_opt_int(item.get("height")),
                        duration=_opt_int(item.get("duration")),
                        thumbnail_url=(
                            thumb
                            if isinstance(thumb, str) and thumb.startswith("http")
                            else None
                        ),
                        fallback_urls=fallback_urls,
                    )
                )
    quote = status.get("quote")
    quote_text = None
    if isinstance(quote, dict):
        quote_text = (quote.get("text") or "").strip() or None
    return TweetData(
        url=tweet_url,
        tweet_id=tweet_id,
        text=(status.get("text") or "").strip(),
        author_name=(author.get("name") or "").strip(),
        author_screen_name=(author.get("screen_name") or "").strip(),
        created_timestamp=status.get("created_timestamp"),
        media=media_items[:_MAX_MEDIA],
        quote_text=quote_text,
    )


def parse_profile_response(data: dict[str, Any]) -> TwitterProfile | None:
    """Normalize a FxEmbed `/2/profile/<handle>` response into TwitterProfile."""
    raw_user = data.get("user")
    if not isinstance(raw_user, dict):
        return None
    screen_name = str(raw_user.get("screen_name") or "").strip()
    if not screen_name:
        return None
    return TwitterProfile(
        screen_name=screen_name,
        name=str(raw_user.get("name") or "").strip(),
        url=str(raw_user.get("url") or f"https://x.com/{screen_name}").strip(),
        description=str(raw_user.get("description") or "").strip(),
        followers=_opt_int(raw_user.get("followers")),
        following=_opt_int(raw_user.get("following")),
        tweets=_opt_int(raw_user.get("statuses") or raw_user.get("tweets")),
        likes=_opt_int(raw_user.get("likes")),
        location=str(raw_user.get("location") or "").strip(),
        joined=str(raw_user.get("joined") or "").strip(),
    )


async def fetch_tweet(url: str) -> TweetData | None:
    """Fetch one tweet from the FxEmbed API. None on any failure (404 etc.).

    Raises nothing: a failed fetch must not break message handling, the caller
    logs and moves on.
    """
    tweet_id = extract_any_tweet_id(url)
    if not tweet_id:
        return None
    # Cache by tweet id so x.com/... and twitter.com/... variants share one
    # entry; a repeated share of the same tweet costs no API request.
    cache_key = f"twitter:tweet:{tweet_id}"
    cached = await common.memttlcache.get(cache_key)
    if cached is not None:
        return cached
    from kmua.common.http import get_external_http_client

    api_url = f"{app_config.fxembed_api_url.rstrip('/')}/2/status/{tweet_id}"
    try:
        client = get_external_http_client(api_url)
        resp = await client.get(
            api_url,
            timeout=_TIMEOUT,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0 Safari/537.36"
                )
            },
        )
        if resp.status_code != 200:
            logger.debug(f"twitter: api {resp.status_code} for tweet {tweet_id}")
            return None
        data = resp.json()
    except Exception as e:
        logger.warning(f"twitter: fetch failed for {url}: {e.__class__.__name__}: {e}")
        return None
    tweet = parse_tweet_response(data, url)
    if tweet is None:
        logger.debug(f"twitter: no status in api response for {tweet_id}")
    else:
        await common.memttlcache.set(cache_key, tweet, ttl=_TWEET_CACHE_TTL)
    return tweet


async def fetch_twitter_profile(screen_name: str) -> TwitterProfile | None:
    """Fetch one Twitter/X user profile from the FxEmbed API."""
    clean_name = screen_name.strip().lstrip("@")
    if not clean_name:
        return None
    cache_key = f"twitter:profile:{clean_name.lower()}"
    cached = await common.memttlcache.get(cache_key)
    if cached is not None:
        return cached
    from kmua.common.http import get_external_http_client

    api_url = f"{app_config.fxembed_api_url.rstrip('/')}/2/profile/{clean_name}"
    try:
        client = get_external_http_client(api_url)
        resp = await client.get(
            api_url,
            timeout=_TIMEOUT,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0 Safari/537.36"
                )
            },
        )
        if resp.status_code != 200:
            logger.debug(f"twitter: profile api {resp.status_code} for @{clean_name}")
            return None
        data = resp.json()
    except Exception as e:
        logger.warning(
            f"twitter: profile fetch failed for @{clean_name}: {e.__class__.__name__}: {e}"
        )
        return None
    profile = parse_profile_response(data)
    if profile is not None:
        await common.memttlcache.set(cache_key, profile, ttl=_TWEET_CACHE_TTL)
    return profile


def truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def build_tweet_text(
    tweet: TweetData, lang: str = "zh-CN", *, notice: str | None = None
) -> str:
    """Rich HTML body for a media-less tweet (author, text, quote, link).

    Pure function. Every dynamic value is escaped for Telegram's HTML mode and
    budgeted so rendered plain text stays within Telegram's 4096-char cap.
    """
    import html as html_mod

    from kmua import i18n

    author_plain = ""
    author_html = ""
    if tweet.author_name:
        handle = f"@{tweet.author_screen_name}" if tweet.author_screen_name else ""
        author_plain = f"{tweet.author_name} {handle}".rstrip()
        author_html = (
            f"<b>{html_mod.escape(tweet.author_name)}</b> {html_mod.escape(handle)}".rstrip()
        )

    meta_plain_parts: list[str] = []
    meta_html_parts: list[str] = []
    if tweet.created_timestamp:
        from datetime import datetime

        date_str = datetime.fromtimestamp(tweet.created_timestamp).strftime("%Y-%m-%d")
        meta_plain_parts.append(date_str)
        meta_html_parts.append(html_mod.escape(date_str))
    view_label = i18n.t("bot.msg.twitter.view_original", locale=lang)
    meta_plain_parts.append(view_label)
    meta_html_parts.append(
        f'<a href="{html_mod.escape(tweet.url)}">{html_mod.escape(view_label)}</a>'
    )
    meta_plain = " · ".join(meta_plain_parts)
    meta_html = " · ".join(meta_html_parts)

    quote_plain = truncate(tweet.quote_text, 500) if tweet.quote_text else ""
    notice_plain = notice.strip() if notice else ""

    # Telegram enforces a 4096-char limit on the rendered (entity-parsed) text.
    overhead = (
        len(author_plain)
        + len(meta_plain)
        + (len(quote_plain) + 4 if quote_plain else 0)
        + (len(notice_plain) + 2 if notice_plain else 0)
        + 16
    )
    text_budget = max(0, min(_MAX_TEXT_CHARS, 4096 - overhead))

    lines: list[str] = []
    if author_html:
        lines.append(author_html)
    if tweet.text and text_budget > 0:
        lines.append(
            f"<blockquote expandable=true>{html_mod.escape(truncate(tweet.text, text_budget))}</blockquote>"
        )
    if quote_plain:
        lines.append(
            f"<blockquote expandable=true>🔁 {html_mod.escape(quote_plain)}</blockquote>"
        )
    if notice_plain:
        lines.append(html_mod.escape(notice_plain))
    lines.append(meta_html)
    return "\n".join(lines)


def format_tweet_markdown(tweet: TweetData) -> str:
    """Format a TweetData as readable Markdown for the agent's `read` tool."""
    from datetime import UTC, datetime

    lines: list[str] = []
    if tweet.author_name or tweet.author_screen_name:
        handle = f" (@{tweet.author_screen_name})" if tweet.author_screen_name else ""
        lines.append(f"**{tweet.author_name or tweet.author_screen_name}**{handle}")
    if tweet.created_timestamp:
        dt = datetime.fromtimestamp(tweet.created_timestamp, tz=UTC).strftime(
            "%Y-%m-%d %H:%M UTC"
        )
        lines.append(f"Date: {dt}")
    lines.append(f"URL: {tweet.url}")
    if tweet.text:
        lines.append("")
        lines.append(tweet.text)
    if tweet.quote_text:
        lines.append("")
        lines.append("Quoted tweet:")
        lines.extend(f"> {line}" for line in tweet.quote_text.splitlines())
    if tweet.media:
        lines.append("")
        lines.append(f"Media ({len(tweet.media)}):")
        for idx, item in enumerate(tweet.media, 1):
            meta_bits: list[str] = [item.kind]
            if item.width and item.height:
                meta_bits.append(f"{item.width}x{item.height}")
            if item.duration:
                meta_bits.append(f"{item.duration}s")
            lines.append(f"- [{idx}] ({', '.join(meta_bits)}) {item.url}")
    return "\n".join(lines).strip()


def format_profile_markdown(profile: TwitterProfile) -> str:
    """Format a TwitterProfile as readable Markdown for the agent's `read` tool."""
    lines = [f"**{profile.name or profile.screen_name}** (@{profile.screen_name})"]
    lines.append(f"URL: {profile.url}")
    stats: list[str] = []
    if profile.followers is not None:
        stats.append(f"Followers: {profile.followers}")
    if profile.following is not None:
        stats.append(f"Following: {profile.following}")
    if profile.tweets is not None:
        stats.append(f"Posts: {profile.tweets}")
    if stats:
        lines.append(" | ".join(stats))
    if profile.location:
        lines.append(f"Location: {profile.location}")
    if profile.joined:
        lines.append(f"Joined: {profile.joined}")
    if profile.description:
        lines.append("")
        lines.append(profile.description)
    return "\n".join(lines).strip()


__all__ = [
    "TweetData",
    "TweetMedia",
    "TwitterProfile",
    "TWITTER_URL_RE",
    "build_tweet_text",
    "extract_any_tweet_id",
    "extract_tweet_id",
    "extract_twitter_profile",
    "fetch_tweet",
    "fetch_twitter_profile",
    "format_profile_markdown",
    "format_tweet_markdown",
    "parse_profile_response",
    "parse_tweet_response",
    "truncate",
]
