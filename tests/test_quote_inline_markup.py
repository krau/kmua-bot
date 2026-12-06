from __future__ import annotations

from types import SimpleNamespace

import pyrogram

from kmua import common, database
from kmua.plugins.inlinequery import quote as inline_quote
from kmua.plugins.quote import utils as quote_utils


def test_is_valid_telegram_url():
    assert common.is_valid_telegram_url("https://t.me/c/1608717309/179948")
    assert common.is_valid_telegram_url(
        "https://t.me/c/1608717309/179948?thread=179890"
    )
    assert common.is_valid_telegram_url("https://t.me/c/1608717309/179890/179948")
    assert common.is_valid_telegram_url("https://t.me/some_channel/42")

    assert not common.is_valid_telegram_url("https://t.me/c/-4028642422/166897")
    assert not common.is_valid_telegram_url("https://t.me/c/1608717309/179948\n")
    assert not common.is_valid_telegram_url("https://t.me/c/1608717309")
    assert not common.is_valid_telegram_url("https://t.me/c/0/123")
    assert not common.is_valid_telegram_url("https://example.com/c/123/456")
    assert not common.is_valid_telegram_url("")
    assert not common.is_valid_telegram_url(None)


def test_parse_msg_link_handles_thread_forum_and_legacy_basic_group():
    assert common.parse_msg_link("https://t.me/c/1608717309/179948") == (
        -1001608717309,
        179948,
    )
    assert common.parse_msg_link(
        "https://t.me/c/1608717309/179948?thread=179890"
    ) == (-1001608717309, 179948)
    assert common.parse_msg_link("https://t.me/c/1608717309/179890/179948") == (
        -1001608717309,
        179948,
    )
    assert common.parse_msg_link("https://t.me/c/-4028642422/166897") == (
        -4028642422,
        166897,
    )
    assert common.parse_msg_link("not-a-link") is None


def test_format_quote_button_text_sanitizes_empty_invisible_and_long_names():
    assert quote_utils.format_quote_button_text(SimpleNamespace(full_name=""), 1001) == "1001"
    assert (
        quote_utils.format_quote_button_text(SimpleNamespace(full_name="   \t\n "), 1002)
        == "1002"
    )
    assert (
        quote_utils.format_quote_button_text(
            SimpleNamespace(full_name="\u200b\u3164\u2800"), 1003
        )
        == "1003"
    )
    assert quote_utils.format_quote_button_text(None, 1004) == "1004"
    assert (
        quote_utils.format_quote_button_text(
            SimpleNamespace(full_name="  \u200bAlice\u200b  "), 1005
        )
        == "Alice"
    )
    assert (
        quote_utils.format_quote_button_text(
            SimpleNamespace(full_name="👨‍👩‍👧‍👦"), 1006
        )
        == "👨‍👩‍👧‍👦"
    )
    assert (
        quote_utils.format_quote_button_text(
            SimpleNamespace(full_name="12345678901234567890"), 1007
        )
        == "1234567890123456..."
    )


def test_build_quote_reply_markup():
    valid_quote = SimpleNamespace(
        link="https://t.me/c/1608717309/179948",
        user=SimpleNamespace(full_name=""),
        user_id=42,
    )
    markup = quote_utils.build_quote_reply_markup(valid_quote)
    assert isinstance(markup, pyrogram.types.InlineKeyboardMarkup)
    button = markup.inline_keyboard[0][0]
    assert button.text == "42"
    assert button.url == valid_quote.link

    fallback_markup = quote_utils.build_quote_reply_markup(valid_quote, button_text=" ")
    assert fallback_markup is not None
    assert fallback_markup.inline_keyboard[0][0].text == "↗️"

    legacy_basic_group_quote = SimpleNamespace(
        link="https://t.me/c/-4028642422/166897",
        user=SimpleNamespace(full_name="Alice"),
        user_id=43,
    )
    assert quote_utils.build_quote_reply_markup(legacy_basic_group_quote) is None


async def test_query_quote_handles_invalid_links_empty_names_and_blank_text(monkeypatch):
    quotes = [
        SimpleNamespace(
            link="https://t.me/c/1608717309/101",
            text="hello world",
            img="file_id_1",
            user=SimpleNamespace(full_name=""),
            user_id=111,
        ),
        SimpleNamespace(
            link="https://t.me/c/-4028642422/166897",
            text="legacy basic group quote",
            img=None,
            user=SimpleNamespace(full_name="Bob"),
            user_id=222,
        ),
        SimpleNamespace(
            link="https://t.me/c/1608717309/102",
            text="   \u200b  ",
            img="file_id_2",
            user=None,
            user_id=333,
        ),
    ]

    async def fake_take_quotes(_user_id: int, _text: str, _limit: int):
        return quotes

    monkeypatch.setattr(database, "take_quotes_user_can_see", fake_take_quotes)

    answered: dict = {}

    class _FakeQuery:
        from_user = SimpleNamespace(id=999)

        async def answer(self, results, **kwargs):
            answered["results"] = results
            answered["kwargs"] = kwargs

    await inline_quote.query_quote(None, _FakeQuery(), chat_id=None, text="")

    results = answered["results"]
    assert len(results) == 4

    # Quote 1: photo + article, blank full_name falls back to user_id "111"
    assert isinstance(results[0], pyrogram.types.InlineQueryResultCachedPhoto)
    assert results[0].reply_markup is not None
    assert results[0].reply_markup.inline_keyboard[0][0].text == "111"

    assert isinstance(results[1], pyrogram.types.InlineQueryResultArticle)
    assert results[1].title == "hello world"
    assert results[1].description == "111"
    assert results[1].reply_markup is not None
    assert results[1].reply_markup.inline_keyboard[0][0].text == "111"

    # Quote 2: invalid negative basic-group URL omits reply_markup instead of failing
    assert isinstance(results[2], pyrogram.types.InlineQueryResultArticle)
    assert results[2].title == "legacy basic group quote"
    assert results[2].reply_markup is None

    # Quote 3: blank/invisible text emits only cached photo, no empty article
    assert isinstance(results[3], pyrogram.types.InlineQueryResultCachedPhoto)
    assert results[3].reply_markup is not None
    assert results[3].reply_markup.inline_keyboard[0][0].text == "333"
