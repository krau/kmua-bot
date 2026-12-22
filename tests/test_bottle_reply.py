from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pyrogram.errors
import pytest

from kmua import i18n
from kmua.plugins import bottle as bottle_plugin


def _make_reply_context(
    *,
    sender_id: int = 2002,
    replier_id: int = 1001,
    bottle_id: int = 42,
    lang: str = "zh-CN",
):
    reply_to = SimpleNamespace(
        id=555,
        chat=SimpleNamespace(id=-100999),
        edit_text=AsyncMock(),
        edit_media=AsyncMock(),
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=replier_id, first_name="Replier"),
        reply_to_message=reply_to,
        text="hello bottle owner",
        caption=None,
        photo=None,
        video=None,
        audio=None,
        document=None,
        animation=None,
        reply_text=AsyncMock(),
    )
    client = SimpleNamespace(
        me=SimpleNamespace(id=9999, username="kmua_test_bot"),
        send_message=AsyncMock(),
    )
    bottle_data = {
        "bottle_id": bottle_id,
        "text": "original bottle text",
        "file_id": None,
        "media_type": None,
        "user_id": replier_id,
        "is_owner": False,
        "lang": lang,
    }
    intent_data = {
        "bottle_id": bottle_id,
        "is_anonymous": True,
    }
    bottle_obj = SimpleNamespace(
        id=bottle_id,
        sender_id=sender_id,
        text="original bottle text",
    )
    sender_obj = SimpleNamespace(
        id=sender_id,
        user_config=SimpleNamespace(lang=lang),
    )
    return client, message, reply_to, bottle_data, intent_data, bottle_obj, sender_obj


async def _patch_dependencies(
    monkeypatch,
    *,
    bottle_data: dict,
    intent_data: dict,
    bottle_obj,
    sender_obj,
    lang: str = "zh-CN",
):
    cache: dict[str, object] = {
        f"{bottle_plugin._BOTTLE_MSG_PREFIX}-100999:555": bottle_data,
        f"{bottle_plugin._REPLY_INTENT_PREFIX}1001": intent_data,
    }

    async def fake_get(key: str):
        return cache.get(key)

    async def fake_set(key: str, value: object, ttl: int | None = None):
        cache[key] = value

    async def fake_delete(key: str):
        cache.pop(key, None)

    monkeypatch.setattr(bottle_plugin.memttlcache, "get", fake_get)
    monkeypatch.setattr(bottle_plugin.memttlcache, "set", fake_set)
    monkeypatch.setattr(bottle_plugin.memttlcache, "delete", fake_delete)
    monkeypatch.setattr(
        bottle_plugin.database,
        "get_user_config",
        AsyncMock(return_value=SimpleNamespace(lang=lang)),
    )
    monkeypatch.setattr(
        bottle_plugin.database,
        "get_bottle_by_id",
        AsyncMock(return_value=bottle_obj),
    )
    monkeypatch.setattr(
        bottle_plugin.database,
        "add_bottle_reply",
        AsyncMock(),
    )
    monkeypatch.setattr(
        bottle_plugin.database,
        "get_user_by_id",
        AsyncMock(return_value=sender_obj),
    )


@pytest.mark.parametrize(
    "exc",
    [
        pyrogram.errors.InputUserDeactivated(),
        pyrogram.errors.UserIsBlocked(),
        pyrogram.errors.PeerIdInvalid(),
    ],
)
async def test_handle_bottle_reply_unreachable_sender_warns_and_restores(
    monkeypatch, exc
) -> None:
    (
        client,
        message,
        reply_to,
        bottle_data,
        intent_data,
        bottle_obj,
        sender_obj,
    ) = _make_reply_context()
    await _patch_dependencies(
        monkeypatch,
        bottle_data=bottle_data,
        intent_data=intent_data,
        bottle_obj=bottle_obj,
        sender_obj=sender_obj,
    )
    client.send_message.side_effect = exc

    warnings: list[str] = []
    exceptions: list[str] = []
    monkeypatch.setattr(bottle_plugin.logger, "warning", warnings.append)
    monkeypatch.setattr(bottle_plugin.logger, "exception", exceptions.append)

    await bottle_plugin.handle_bottle_reply_message(client, message)

    assert len(warnings) == 1
    assert exc.__class__.__name__ in warnings[0]
    assert exceptions == []
    message.reply_text.assert_awaited_once_with(
        i18n.t("bot.msg.bottle.reply_sender_not_found", locale="zh-CN")
    )
    reply_to.edit_text.assert_awaited_once()
    assert reply_to.edit_text.await_args.args[0] == "original bottle text"


async def test_handle_bottle_reply_unexpected_error_logs_exception_and_restores(
    monkeypatch,
) -> None:
    (
        client,
        message,
        reply_to,
        bottle_data,
        intent_data,
        bottle_obj,
        sender_obj,
    ) = _make_reply_context()
    await _patch_dependencies(
        monkeypatch,
        bottle_data=bottle_data,
        intent_data=intent_data,
        bottle_obj=bottle_obj,
        sender_obj=sender_obj,
    )
    client.send_message.side_effect = RuntimeError("boom")

    exceptions: list[str] = []
    monkeypatch.setattr(bottle_plugin.logger, "exception", exceptions.append)

    await bottle_plugin.handle_bottle_reply_message(client, message)

    assert len(exceptions) == 1
    message.reply_text.assert_awaited_once_with(
        i18n.t("bot.msg.bottle.reply_failed", locale="zh-CN")
    )
    reply_to.edit_text.assert_awaited_once()


async def test_handle_bottle_reply_success_notifies_and_restores(monkeypatch) -> None:
    (
        client,
        message,
        reply_to,
        bottle_data,
        intent_data,
        bottle_obj,
        sender_obj,
    ) = _make_reply_context()
    await _patch_dependencies(
        monkeypatch,
        bottle_data=bottle_data,
        intent_data=intent_data,
        bottle_obj=bottle_obj,
        sender_obj=sender_obj,
    )

    await bottle_plugin.handle_bottle_reply_message(client, message)

    client.send_message.assert_awaited_once()
    message.reply_text.assert_awaited_once_with(
        i18n.t("bot.msg.bottle.reply_sent", locale="zh-CN")
    )
    reply_to.edit_text.assert_awaited_once()
