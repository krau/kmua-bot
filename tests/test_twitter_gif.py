from __future__ import annotations

from types import SimpleNamespace

import pyrogram

from kmua.plugins import twitter as twitter_plugin
from kmua.services import twitter as twitter_service


def test_parse_tweet_response_extracts_gif_dimensions_and_types():
    sample = {
        "status": {
            "id": "2128978599390904580",
            "text": "The 4 Dommy Mommies",
            "created_timestamp": 1796423027,
            "media": {
                "all": [
                    {
                        "type": "gif",
                        "url": "https://video.twimg.com/tweet_video/HYulvwLbMAApTar.mp4",
                        "thumbnail_url": "https://pbs.twimg.com/tweet_video_thumb/HYulvwLbMAApTar.jpg",
                        "width": 768,
                        "height": 768,
                        "duration": 0,
                    },
                    {
                        "type": "animated_gif",
                        "url": "https://video.twimg.com/tweet_video/HYulvwGbcAASegi.mp4",
                        "width": 1000,
                        "height": 1000,
                        "duration": 0,
                    },
                    {
                        "type": "photo",
                        "url": "https://pbs.twimg.com/media/HYumSZ4bkAAS-S8.jpg?name=orig",
                        "width": 2160,
                        "height": 2160,
                    },
                ]
            },
        },
        "author": {"name": "Gojirax", "screen_name": "GOJIRAX1998"},
    }
    tweet = twitter_service.parse_tweet_response(
        sample, "https://x.com/GOJIRAX1998/status/2128978599390904580"
    )
    assert tweet is not None
    assert [m.kind for m in tweet.media] == ["gif", "gif", "photo"]
    assert tweet.media[0].width == 768 and tweet.media[0].height == 768
    assert tweet.media[0].thumbnail_url == "https://pbs.twimg.com/tweet_video_thumb/HYulvwLbMAApTar.jpg"
    assert tweet.media[1].width == 1000 and tweet.media[1].height == 1000


async def test_send_tweet_media_sends_single_gif_as_animation(monkeypatch):
    async def fake_download(_client, _media):
        return b"\x00\x00\x00\x18ftypmp42"

    monkeypatch.setattr(twitter_plugin, "_download_media", fake_download)

    sent_anim: list[dict] = []
    sent_groups: list[list] = []

    class _FakeClient:
        async def send_animation(self, chat_id, **kwargs):
            sent_anim.append({"chat_id": chat_id, **kwargs})

        async def send_media_group(self, chat_id, media, **kwargs):
            sent_groups.append(media)

    tweet = twitter_service.TweetData(
        url="https://x.com/user/status/1",
        tweet_id="1",
        text="hello gif",
        author_name="Alice",
        author_screen_name="alice",
        media=[
            twitter_service.TweetMedia(
                url="https://video.twimg.com/tweet_video/test.mp4",
                kind="gif",
                width=768,
                height=768,
                duration=0,
            )
        ],
    )
    msg = SimpleNamespace(id=10, chat=SimpleNamespace(id=-1001))
    await twitter_plugin._send_tweet_media(_FakeClient(), msg, tweet, "zh-CN")  # type: ignore[arg-type]

    assert len(sent_anim) == 1
    assert len(sent_groups) == 0
    assert sent_anim[0]["width"] == 768
    assert sent_anim[0]["height"] == 768
    assert sent_anim[0]["file_name"] == "animation.mp4"
    assert getattr(sent_anim[0]["animation"], "name", None) == "animation.mp4"


async def test_send_tweet_media_sends_mixed_gifs_and_photo_as_video_plus_photo_group(
    monkeypatch,
):
    async def fake_download(_client, _media):
        return b"fake-media-bytes"

    monkeypatch.setattr(twitter_plugin, "_download_media", fake_download)

    sent_groups: list[list] = []

    class _FakeClient:
        async def send_animation(self, chat_id, **kwargs):
            raise AssertionError("mixed media should use send_media_group")

        async def send_media_group(self, chat_id, media, **kwargs):
            sent_groups.append(media)

    tweet = twitter_service.TweetData(
        url="https://x.com/GOJIRAX1998/status/2128978599390904580",
        tweet_id="2128978599390904580",
        text="mixed media",
        author_name="Gojirax",
        author_screen_name="GOJIRAX1998",
        media=[
            twitter_service.TweetMedia(
                url="https://video.twimg.com/tweet_video/a.mp4",
                kind="gif",
                width=768,
                height=768,
                duration=0,
            ),
            twitter_service.TweetMedia(
                url="https://video.twimg.com/tweet_video/b.mp4",
                kind="gif",
                width=1000,
                height=1000,
                duration=0,
            ),
            twitter_service.TweetMedia(
                url="https://pbs.twimg.com/media/c.jpg?name=orig",
                kind="photo",
                width=2160,
                height=2160,
            ),
        ],
    )
    msg = SimpleNamespace(id=20, chat=SimpleNamespace(id=-1001))
    await twitter_plugin._send_tweet_media(_FakeClient(), msg, tweet, "zh-CN")  # type: ignore[arg-type]

    assert len(sent_groups) == 1
    group = sent_groups[0]
    assert len(group) == 3
    assert isinstance(group[0], pyrogram.types.InputMediaVideo)
    assert group[0].no_sound is True
    assert group[0].width == 768 and group[0].height == 768
    assert isinstance(group[1], pyrogram.types.InputMediaVideo)
    assert group[1].no_sound is True
    assert isinstance(group[2], pyrogram.types.InputMediaPhoto)
