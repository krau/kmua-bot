from __future__ import annotations

import html
import io
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pyrogram
import pyrogram.errors
import pytest
from PIL import Image
from pyrogram.enums import ChatMemberStatus, ChatType

from kmua import common, database
from kmua.common.download import DownloadTooLargeError
from kmua.plugins import bottle as bottle_plugin
from kmua.plugins import twitter as twitter_plugin
from kmua.plugins.agent.tools import tg_ops, web
from kmua.plugins.groupmanage import greeting as greeting_plugin
from kmua.plugins.groupmanage import service_delete as service_delete_plugin
from kmua.plugins.manyacg import utils as manyacg_utils
from kmua.plugins.verify import session as verify_session
from kmua.plugins.verify import verify as verify_plugin
from kmua.services import link_parse as link_parse_service
from kmua.services import twitter as twitter_service
from kmua.services.manyacg import FetchedArtwork, FetchedPicture


def _strip_html(raw: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", raw))


# ---------------------------------------------------------------------------
# 1. Twitter video variant fallback & safe HTML truncation


def test_parse_tweet_extracts_sorted_mp4_fallbacks() -> None:
    payload = {
        "status": {
            "id": "2134806837262266792",
            "text": "hello video",
            "media": {
                "all": [
                    {
                        "type": "video",
                        "url": "https://video.twimg.com/1080.mp4",
                        "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                        "width": 1920,
                        "height": 1080,
                        "duration": 547.8,
                        "formats": [
                            {"url": "https://video.twimg.com/p.m3u8", "container": "m3u8"},
                            {"url": "https://video.twimg.com/270.mp4", "bitrate": 256000, "container": "mp4"},
                            {"url": "https://video.twimg.com/720.mp4", "bitrate": 2176000, "container": "mp4"},
                            {"url": "https://video.twimg.com/360.mp4", "bitrate": 832000, "container": "mp4"},
                            {"url": "https://video.twimg.com/1080.mp4", "bitrate": 10368000, "container": "mp4"},
                        ],
                    }
                ]
            },
        },
        "author": {"name": "Alice", "screen_name": "alice"},
    }
    tweet = twitter_service.parse_tweet_response(
        payload, "https://x.com/alice/status/2134806837262266792"
    )
    assert tweet is not None
    assert len(tweet.media) == 1
    assert tweet.media[0].fallback_urls == [
        "https://video.twimg.com/720.mp4",
        "https://video.twimg.com/360.mp4",
        "https://video.twimg.com/270.mp4",
    ]


async def test_twitter_download_falls_back_to_smaller_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[str] = []

    async def fake_download_capped(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        attempted.append(url)
        if url.endswith("1080.mp4"):
            raise DownloadTooLargeError("too large")
        if url.endswith("720.mp4"):
            req = httpx.Request("GET", url)
            resp = httpx.Response(503, request=req)
            raise httpx.HTTPStatusError("503 Response object too large", request=req, response=resp)
        return b"video-360-bytes"

    monkeypatch.setattr(twitter_plugin, "download_capped", fake_download_capped)
    media = twitter_service.TweetMedia(
        url="https://video.twimg.com/1080.mp4",
        kind="video",
        fallback_urls=[
            "https://video.twimg.com/720.mp4",
            "https://video.twimg.com/360.mp4",
        ],
    )
    await common.memttlcache.delete(f"twitter:media_file_id:{media.url}")
    data = await twitter_plugin._download_media(None, media)  # type: ignore[arg-type]
    assert data == b"video-360-bytes"
    assert attempted == [
        "https://video.twimg.com/1080.mp4",
        "https://video.twimg.com/720.mp4",
        "https://video.twimg.com/360.mp4",
    ]


def test_twitter_text_and_caption_never_exceed_limits_or_break_html() -> None:
    long_text = "a<b>&" * 2000
    tweet = twitter_service.TweetData(
        url="https://x.com/alice/status/123456",
        tweet_id="123456",
        text=long_text,
        author_name="Alice " * 10,
        author_screen_name="alice",
        quote_text="quoted " * 200,
    )
    body = twitter_service.build_tweet_text(tweet, "zh-CN")
    assert len(_strip_html(body)) <= 4096
    assert body.count("<blockquote expandable=true>") == body.count("</blockquote>")

    # Emoji-heavy text stays within UTF-16 code-unit caps too.
    emoji_tweet = twitter_service.TweetData(
        url="https://x.com/alice/status/123456",
        tweet_id="123456",
        text="🎉" * 3000,
        author_name="Alice",
        author_screen_name="alice",
    )
    emoji_body = twitter_service.build_tweet_text(emoji_tweet, "en")
    assert common.utils.utf16_len(_strip_html(emoji_body)) <= 4096
    emoji_caption = twitter_plugin._build_caption(emoji_tweet, "en")
    assert common.utils.utf16_len(_strip_html(emoji_caption)) <= 1024


async def test_twitter_download_all_503_raises_download_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_download_capped(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        req = httpx.Request("GET", url)
        resp = httpx.Response(503, request=req)
        raise httpx.HTTPStatusError("503 Response object too large", request=req, response=resp)

    monkeypatch.setattr(twitter_plugin, "download_capped", fake_download_capped)
    media = twitter_service.TweetMedia(
        url="https://video.twimg.com/1080.mp4",
        kind="video",
        fallback_urls=["https://video.twimg.com/720.mp4"],
    )
    await common.memttlcache.delete(f"twitter:media_file_id:{media.url}")
    with pytest.raises(DownloadTooLargeError):
        await twitter_plugin._download_media(None, media)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Agent web.fetch_web_page routing (Twitter/X, direct media, empty fallback)


async def test_webfetch_routes_twitter_status_and_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web, "is_safe_web_url", lambda url: True)
    crawl_called = False

    async def fail_crawl(url: str) -> web.WebFetchResult:
        nonlocal crawl_called
        crawl_called = True
        return web.WebFetchResult(success=False, url=url, error="should not run")

    monkeypatch.setattr(web, "_fetch_crawl_api", fail_crawl)
    monkeypatch.setattr(
        twitter_service,
        "fetch_tweet",
        AsyncMock(
            return_value=twitter_service.TweetData(
                url="https://x.com/foo/status/12345",
                tweet_id="12345",
                text="Hello from X",
                author_name="Foo",
                author_screen_name="foo",
            )
        ),
    )
    monkeypatch.setattr(
        twitter_service,
        "fetch_twitter_profile",
        AsyncMock(
            return_value=twitter_service.TwitterProfile(
                screen_name="foo",
                name="Foo Bar",
                url="https://x.com/foo",
                description="Bio text",
                followers=42,
            )
        ),
    )

    res_status = await web.fetch_web_page(None, "https://fxtwitter.com/foo/status/12345")  # type: ignore[arg-type]
    assert res_status.success
    assert res_status.content is not None and "Hello from X" in res_status.content

    res_profile = await web.fetch_web_page(None, "https://X.com/foo")  # type: ignore[arg-type]
    assert res_profile.success
    assert res_profile.content is not None and "Bio text" in res_profile.content
    assert not crawl_called


async def test_webfetch_routes_direct_media_to_http_and_falls_back_on_empty_crawl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web, "is_safe_web_url", lambda url: True)
    monkeypatch.setattr(web.app_config, "agent_crawl_api_url", "http://crawl.local")

    http_calls: list[str] = []

    async def fake_http(url: str) -> web.WebFetchResult:
        http_calls.append(url)
        if url.endswith(".mp4"):
            return web.WebFetchResult(
                success=True, url=url, binary=b"\x00\x00mp4", media_type="video/mp4"
            )
        return web.WebFetchResult(success=True, url=url, content="OG Title\n\nSummary")

    async def fake_crawl(url: str) -> web.WebFetchResult:
        return web.WebFetchResult(
            success=False, url=url, error="Page returned empty content"
        )

    monkeypatch.setattr(web, "_fetch_http", fake_http)
    monkeypatch.setattr(web, "_fetch_crawl_api", fake_crawl)

    # Model cannot inspect video -> skip download and return clean guidance.
    monkeypatch.setattr(web, "_can_inspect_media", lambda ctx, mt: False)
    skipped_res = await web.fetch_web_page(
        None, "https://video.twimg.com/tweet_video/abc.mp4"  # type: ignore[arg-type]
    )
    assert skipped_res.success
    assert skipped_res.binary is None
    assert skipped_res.content is not None and "not downloaded" in skipped_res.content
    assert http_calls == []

    # Model can inspect video -> download via _fetch_http, bypassing Crawl4AI.
    monkeypatch.setattr(web, "_can_inspect_media", lambda ctx, mt: True)
    media_res = await web.fetch_web_page(
        None, "https://video.twimg.com/tweet_video/abc.mp4"  # type: ignore[arg-type]
    )
    assert media_res.success and media_res.binary == b"\x00\x00mp4"

    page_res = await web.fetch_web_page(None, "https://www.deezer.com/track/3267608")  # type: ignore[arg-type]
    assert page_res.success and page_res.content == "OG Title\n\nSummary"
    assert http_calls == [
        "https://video.twimg.com/tweet_video/abc.mp4",
        "https://www.deezer.com/track/3267608",
    ]


def test_response_text_uses_meta_fallback_when_body_empty() -> None:
    raw = (
        b"<html><head><title>Track</title>"
        b'<meta property="og:title" content="Song Name"/>'
        b'<meta property="og:description" content="Listen on Deezer"/>'
        b"</head><body><script>window.__APP__={}</script></body></html>"
    )
    out = web._response_text(raw)
    assert "Song Name" in out
    assert "Listen on Deezer" in out


# ---------------------------------------------------------------------------
# 3. Coolapk WAF 567 handling


async def test_coolapk_waf_567_returns_none_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClient:
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(567, text="<html>567</html>")

    monkeypatch.setattr(
        "kmua.common.http.get_external_http_client", lambda url, **kw: FakeClient()
    )
    await common.memttlcache.delete("link_parse:waf_warned:coolapk:567")
    post = await link_parse_service._fetch_coolapk("https://www.coolapk.com/feed/12345")
    assert post is None
    assert await common.memttlcache.get("link_parse:waf_warned:coolapk:567") is True


# ---------------------------------------------------------------------------
# 4. ManyACG & /setu fixes


def test_manyacg_normalize_url_and_caption_cap() -> None:
    assert (
        manyacg_utils.normalize_artwork_url("bilibili.com/opus/1285495003169161252")
        == "https://www.bilibili.com/opus/1285495003169161252"
    )
    artwork = FetchedArtwork(
        cache_id="abc",
        title="Long Title " * 40,
        description="Very long description <tag> & more " * 200,
        tags=[],
        source_url="https://www.pixiv.net/artworks/123",
        artist=None,
        source_type="pixiv",
        r18=False,
    )
    caption = manyacg_utils.build_artwork_caption(artwork, media_count=15, lang="zh-CN")
    assert common.utils.utf16_len(_strip_html(caption)) <= 1024
    assert caption.count("<blockquote expandable=true>") == caption.count("</blockquote>")

    # Emoji-heavy description also respects 1024 UTF-16 code units.
    emoji_artwork = FetchedArtwork(
        cache_id="abc",
        title="Title",
        description="🔥" * 1000,
        tags=[],
        source_url="https://www.pixiv.net/artworks/123",
        artist=None,
        source_type="pixiv",
        r18=False,
    )
    emoji_cap = manyacg_utils.build_artwork_caption(emoji_artwork, media_count=1, lang="en")
    assert common.utils.utf16_len(_strip_html(emoji_cap)) <= 1024


async def test_manyacg_download_setu_converts_webp_on_white_and_keeps_png_ext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fully transparent WebP should composite onto white, not black.
    img = Image.new("RGBA", (32, 32), (255, 0, 0, 0))
    webp_buf = io.BytesIO()
    img.save(webp_buf, format="WEBP")
    webp_bytes = webp_buf.getvalue()

    async def fake_download_webp(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        return webp_bytes

    monkeypatch.setattr(manyacg_utils, "download_capped", fake_download_webp)
    result = await manyacg_utils.download_setu_photo(
        None, "https://cdn.manyacg.top/pic_regular.webp", "pic1"  # type: ignore[arg-type]
    )
    assert result.name == "setu.jpg"
    with Image.open(result) as converted:
        assert converted.format == "JPEG"
        px = converted.getpixel((0, 0))
        assert isinstance(px, tuple) and px[0] > 240 and px[1] > 240 and px[2] > 240

    # Small valid PNG stays PNG with .png filename.
    png_img = Image.new("RGBA", (16, 16), (0, 128, 255, 255))
    png_buf = io.BytesIO()
    png_img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    async def fake_download_png(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        return png_bytes

    monkeypatch.setattr(manyacg_utils, "download_capped", fake_download_png)
    png_result = await manyacg_utils.download_setu_photo(
        None, "https://cdn.manyacg.top/pic.png", "pic2"  # type: ignore[arg-type]
    )
    assert png_result.name == "setu.png"


async def test_manyacg_prepare_media_403_fallback_tracks_exact_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: original=403, thumbnail=404 -> still falls back to original.
    async def fake_403_then_404(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        req = httpx.Request("GET", url)
        code = 403 if "original" in url else 404
        raise httpx.HTTPStatusError(f"{code}", request=req, response=httpx.Response(code, request=req))

    monkeypatch.setattr(manyacg_utils, "download_capped", fake_403_then_404)
    pic = FetchedPicture(
        index=0,
        width=600,
        height=700,
        thumbnail="https://cdn.donmai.us/sample/a.jpg",
        original="https://cdn.donmai.us/original/a.jpg",
        file_name="a.jpg",
    )
    await common.memttlcache.delete(f"artwork:media_file_id:{pic.original}")
    assert await manyacg_utils.prepare_media(None, pic) == pic.original  # type: ignore[arg-type]

    # Case 2: original=404, thumbnail=403 -> falls back to thumbnail, NOT the 404 original.
    async def fake_404_then_403(
        client: Any, url: str, max_bytes: int, **kwargs: Any
    ) -> bytes:
        req = httpx.Request("GET", url)
        code = 404 if "original" in url else 403
        raise httpx.HTTPStatusError(f"{code}", request=req, response=httpx.Response(code, request=req))

    monkeypatch.setattr(manyacg_utils, "download_capped", fake_404_then_403)
    assert await manyacg_utils.prepare_media(None, pic) == pic.thumbnail  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Drift bottle reachability


async def test_bottle_unreachable_sender_checked_before_reply_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender_id = 777001
    await bottle_plugin.clear_sender_unreachable(sender_id)
    await common.memttlcache.delete(
        f"{bottle_plugin._REACHABLE_SENDER_PREFIX}{sender_id}"
    )

    client = SimpleNamespace(
        me=SimpleNamespace(username="kmuabot"),
        get_users=AsyncMock(return_value=SimpleNamespace(id=sender_id, is_deleted=True)),
    )
    reachable, reason = await bottle_plugin._check_sender_reachable(
        client, sender_id  # type: ignore[arg-type]
    )
    assert reachable is False
    assert reason == "deactivated"

    # Cached result avoids redundant get_users call.
    reachable2, reason2 = await bottle_plugin._check_sender_reachable(
        client, sender_id  # type: ignore[arg-type]
    )
    assert reachable2 is False and reason2 == "deactivated"
    assert client.get_users.await_count == 1

    # Clearing on /start makes sender checkable again.
    await bottle_plugin.clear_sender_unreachable(sender_id)
    assert (
        await common.memttlcache.get(
            f"{bottle_plugin._UNREACHABLE_SENDER_PREFIX}{sender_id}"
        )
        is None
    )


def test_bottle_buttons_omit_reply_when_unreachable() -> None:
    buttons = bottle_plugin._build_bottle_buttons(
        bottle_id=1,
        user_id=2,
        is_owner=False,
        can_reply=False,
        lang="zh-CN",
        bot_username="kmuabot",
    )
    all_callbacks = [
        btn.callback_data for row in buttons for btn in row if btn.callback_data
    ]
    assert not any(cb.startswith("reply_bottle_menu") for cb in all_callbacks)


# ---------------------------------------------------------------------------
# 6. Forum topic_id routing, greeting/verify/service_delete cooldowns


async def test_tg_ops_injects_forum_thread_id_and_handles_topic_closed() -> None:
    calls: list[dict[str, Any]] = []

    async def fake_send_message(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise pyrogram.errors.TopicClosed()

    msg = SimpleNamespace(
        id=55,
        chat=SimpleNamespace(id=-1001852137007, type=ChatType.FORUM, is_forum=True),
        message_thread_id=42,
    )
    deps = SimpleNamespace(
        message=msg,
        chat_id=-1001852137007,
        user_id=12345,
        is_private=False,
        is_scheduled_run=False,
        is_proactive_run=False,
        client=SimpleNamespace(send_message=fake_send_message),
    )
    ctx = SimpleNamespace(deps=deps)
    out = await tg_ops.tg(ctx, "sendMessage", {"text": "hello"})  # type: ignore[arg-type]
    assert "closed" in out.lower()
    assert "do not retry" in out.lower()
    assert calls[0]["message_thread_id"] == 42


async def test_greeting_pauses_on_chat_send_plain_forbidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002070287657
    await greeting_plugin.clear_greeting_forbidden(chat_id)
    await common.memttlcache.delete(f"join_greeting:{chat_id}:101")
    await common.memttlcache.delete(f"join_greeting:{chat_id}:102")

    db_chat = SimpleNamespace(chat_config=SimpleNamespace(greeting="Welcome $user"))
    monkeypatch.setattr(database, "get_chat_by_id", AsyncMock(return_value=db_chat))

    send_mock = AsyncMock(side_effect=pyrogram.errors.ChatSendPlainForbidden())
    client = SimpleNamespace(me=SimpleNamespace(id=999), send_message=send_mock)
    chat = SimpleNamespace(id=chat_id, title="Media Only")
    u1 = SimpleNamespace(id=101, mention=lambda style: "U1")
    u2 = SimpleNamespace(id=102, mention=lambda style: "U2")

    await greeting_plugin._greet_join_users(client, chat, [u1])  # type: ignore[arg-type]
    await greeting_plugin._greet_join_users(client, chat, [u2])  # type: ignore[arg-type]

    # Only tried once; second join skipped during cooldown.
    assert send_mock.await_count == 1
    await greeting_plugin.clear_greeting_forbidden(chat_id)


async def test_verify_caches_missing_permission_and_skips_left_or_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002295802859
    await verify_plugin.clear_verify_no_restrict_perm(chat_id)
    monkeypatch.setattr(
        verify_plugin,
        "_chat_config",
        AsyncMock(return_value=SimpleNamespace(verify_enabled=True)),
    )
    get_member = AsyncMock(
        return_value=SimpleNamespace(
            privileges=SimpleNamespace(can_restrict_members=False)
        )
    )
    client = SimpleNamespace(me=SimpleNamespace(id=999), get_chat_member=get_member)
    user = SimpleNamespace(id=3001)

    await verify_plugin._verify_join_users(client, chat_id, [user])  # type: ignore[arg-type]
    await verify_plugin._verify_join_users(client, chat_id, [user])  # type: ignore[arg-type]
    assert get_member.await_count == 1

    # Bot role update clears cooldown immediately.
    await verify_plugin.on_chat_member_joined(
        client,  # type: ignore[arg-type]
        SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            old_chat_member=None,
            new_chat_member=SimpleNamespace(user=SimpleNamespace(id=999)),
        ),  # type: ignore[arg-type]
    )
    assert (
        await common.memttlcache.get(
            f"{verify_plugin._NO_RESTRICT_PERM_PREFIX}{chat_id}"
        )
        is None
    )

    # inspect_member_for_verification skips UserNotParticipant and ADMINISTRATOR.
    bot_left = SimpleNamespace(
        get_chat_member=AsyncMock(side_effect=pyrogram.errors.UserNotParticipant())
    )
    _, reason_left = await verify_session.inspect_member_for_verification(
        bot_left, chat_id, 4001  # type: ignore[arg-type]
    )
    assert reason_left == "not_participant"

    bot_admin = SimpleNamespace(
        get_chat_member=AsyncMock(
            return_value=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)
        )
    )
    _, reason_admin = await verify_session.inspect_member_for_verification(
        bot_admin, chat_id, 4002  # type: ignore[arg-type]
    )
    assert reason_admin == "admin"


async def test_service_delete_pauses_on_forbidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002179123134
    await service_delete_plugin.clear_service_delete_no_perm(chat_id)
    monkeypatch.setattr(
        database,
        "get_chat_config",
        AsyncMock(return_value=SimpleNamespace(delete_events_enabled=True)),
    )
    delete_mock = AsyncMock(side_effect=pyrogram.errors.MessageDeleteForbidden())
    msg = SimpleNamespace(
        id=1,
        chat=SimpleNamespace(id=chat_id),
        service=True,
        delete=delete_mock,
    )
    await service_delete_plugin.delete_service_message(None, msg)  # type: ignore[arg-type]
    await service_delete_plugin.delete_service_message(None, msg)  # type: ignore[arg-type]
    assert delete_mock.await_count == 1
    await service_delete_plugin.clear_service_delete_no_perm(chat_id)


# ---------------------------------------------------------------------------
# 7. Outbound proxy & real IP isolation


async def test_outbound_proxy_routing_and_required_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kmua.common import http as http_mod
    from kmua.common import safe_http
    from kmua.services import rss as rss_service
    from kmua.webapp import sanitize

    # Internal and self-hosted services bypass outbound_proxy.
    monkeypatch.setattr(
        http_mod.app_config, "manyacg_api_url", "https://api.manyacg.top/v1"
    )
    assert http_mod.is_internal_or_self_hosted_url("http://127.0.0.1:11235/crawl")
    assert http_mod.is_internal_or_self_hosted_url("http://localhost:39728/cut")
    assert http_mod.is_internal_or_self_hosted_url(
        "https://api.manyacg.top/v1/artwork/random"
    )
    assert not http_mod.is_internal_or_self_hosted_url("https://example.com/a.png")
    assert not http_mod.is_internal_or_self_hosted_url(
        "https://cdn.donmai.us/original/a.jpg"
    )

    # Secret redaction includes new proxy fields.
    assert "outbound_proxy" in sanitize._SECRET_FIELDS
    assert "agent_crawl_api_proxy" in sanitize._SECRET_FIELDS

    # outbound_proxy_required=True blocks direct fetches when proxy is unset.
    monkeypatch.setattr(safe_http.app_config, "outbound_proxy", None)
    monkeypatch.setattr(safe_http.app_config, "outbound_proxy_required", True)
    monkeypatch.setattr(web.app_config, "agent_crawl_api_proxy", None)
    monkeypatch.setattr(web.app_config, "agent_crawl_api_url", "http://127.0.0.1:11235")

    with pytest.raises(safe_http.OutboundProxyRequiredError):
        await safe_http.safe_download("https://example.com/track.png")

    crawl_res = await web._fetch_crawl_api("https://example.com/page")
    assert not crawl_res.success
    assert crawl_res.error and "outbound proxy" in crawl_res.error.lower()
    assert "outbound_proxy_required" not in crawl_res.error
    assert "agent_crawl_api_proxy" not in crawl_res.error

    with pytest.raises(ValueError, match="outbound_proxy_required"):
        await rss_service.fetch_feed("https://example.com/rss.xml")

    # Crawl4AI proxy_config normalizes socks5h -> socks5, splits creds, rejects missing host.
    cfg = web._build_crawl_proxy_config("socks5h://alice:p%40ss@10.0.0.2:40000")
    assert cfg == {
        "server": "socks5://10.0.0.2:40000",
        "username": "alice",
        "password": "p@ss",
    }
    with pytest.raises(ValueError, match="missing host"):
        web._build_crawl_proxy_config("socks5://")

    # Proxy credential redaction masks passwords before raising errors.
    redacted = http_mod._redact_proxy_url("http://secretuser:superpass@proxy.local:8080")
    assert "secretuser" not in redacted and "superpass" not in redacted
    assert redacted == "http://<redacted>@proxy.local:8080"

    # Setting outbound_proxy builds a dedicated proxied client for external URLs
    # without auto-injecting per-request proxy_config into Crawl4AI >= 0.9.
    monkeypatch.setattr(
        http_mod.app_config, "outbound_proxy", "socks5h://127.0.0.1:40000"
    )
    assert web._resolve_crawl_proxy() is None
    monkeypatch.setattr(
        web.app_config, "agent_crawl_api_proxy", "http://172.24.0.1:40001"
    )
    assert web._resolve_crawl_proxy() == "http://172.24.0.1:40001"
    ext_client = http_mod.get_external_http_client("https://example.com/a.jpg")
    int_client = http_mod.get_external_http_client("http://127.0.0.1:39728/cut")
    assert ext_client is not int_client
    await http_mod.close_agent_http_clients()


async def test_greeting_topic_closed_only_pauses_that_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -1002070287658
    await greeting_plugin.clear_greeting_forbidden(chat_id)
    await common.memttlcache.delete(f"greeting:topic_closed:{chat_id}:10")
    await common.memttlcache.delete(f"greeting:topic_closed:{chat_id}:20")
    await common.memttlcache.delete(f"join_greeting:{chat_id}:501")
    await common.memttlcache.delete(f"join_greeting:{chat_id}:502")

    db_chat = SimpleNamespace(chat_config=SimpleNamespace(greeting="Hi $user"))
    monkeypatch.setattr(database, "get_chat_by_id", AsyncMock(return_value=db_chat))

    chat = SimpleNamespace(id=chat_id, title="Forum", type=ChatType.FORUM, is_forum=True)
    closed_reply = SimpleNamespace(
        chat=chat,
        message_thread_id=10,
        reply=AsyncMock(side_effect=pyrogram.errors.TopicClosed()),
    )
    open_reply = SimpleNamespace(
        chat=chat,
        message_thread_id=20,
        reply=AsyncMock(return_value=None),
    )
    client = SimpleNamespace(me=SimpleNamespace(id=999))
    u1 = SimpleNamespace(id=501, mention=lambda style: "U1")
    u2 = SimpleNamespace(id=502, mention=lambda style: "U2")

    await greeting_plugin._greet_join_users(
        client, chat, [u1], reply_to=closed_reply  # type: ignore[arg-type]
    )
    # Different open topic in same forum group still sends greeting.
    await greeting_plugin._greet_join_users(
        client, chat, [u2], reply_to=open_reply  # type: ignore[arg-type]
    )
    assert open_reply.reply.await_count == 1
    assert await common.memttlcache.get(f"greeting:send_forbidden:{chat_id}") is None


def test_en_locale_has_new_bottle_twitter_and_link_parse_keys() -> None:
    from kmua import i18n

    for key in (
        "bot.msg.bottle.reply_sender_deactivated",
        "bot.msg.bottle.reply_sender_unreachable",
        "bot.msg.bottle.reply_sender_deactivated_saved",
        "bot.msg.bottle.reply_sender_unreachable_saved",
        "bot.msg.bottle.throw_dm_hint",
        "bot.msg.twitter.video_too_large",
        "bot.msg.link_parse.video",
    ):
        val = i18n.t(key, locale="en")
        assert val != key and val != i18n.t(key, locale="zh-CN")
