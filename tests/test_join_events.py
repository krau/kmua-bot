from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatMemberStatus

from kmua import common, database
from kmua.plugins.groupmanage import greeting as greeting_plugin
from kmua.plugins.verify import verify as verify_plugin


async def test_verify_chat_member_join_triggers_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(id=2002, is_bot=False)
    update = SimpleNamespace(
        chat=SimpleNamespace(id=-100500),
        old_chat_member=None,
        new_chat_member=SimpleNamespace(
            status=ChatMemberStatus.MEMBER,
            user=user,
            is_member=None,
        ),
    )
    client = SimpleNamespace(
        me=SimpleNamespace(id=999),
        get_chat_member=AsyncMock(
            return_value=SimpleNamespace(
                privileges=SimpleNamespace(can_restrict_members=True)
            )
        ),
    )
    captured: list[Any] = []

    async def fake_chat_config(chat_id: int) -> Any:
        return SimpleNamespace(verify_enabled=True)

    async def fake_maybe_verify(client_obj: Any, ctx: Any) -> bool:
        captured.append(ctx)
        return True

    monkeypatch.setattr(verify_plugin, "_chat_config", fake_chat_config)
    monkeypatch.setattr(verify_plugin, "maybe_verify", fake_maybe_verify)

    await verify_plugin.on_chat_member_joined(
        client,  # type: ignore[arg-type]
        update,  # type: ignore[arg-type]
    )
    await verify_plugin.on_chat_member_joined(
        client,  # type: ignore[arg-type]
        SimpleNamespace(
            chat=SimpleNamespace(id=-100500),
            old_chat_member=SimpleNamespace(
                status=ChatMemberStatus.MEMBER,
                user=user,
                is_member=None,
            ),
            new_chat_member=SimpleNamespace(
                status=ChatMemberStatus.ADMINISTRATOR,
                user=user,
                is_member=None,
            ),
        ),  # type: ignore[arg-type]
    )

    assert len(captured) == 1
    assert captured[0].chat_id == -100500
    assert captured[0].user_id == 2002
    assert captured[0].is_join is True
    client.get_chat_member.assert_awaited_once_with(-100500, "me")


async def test_greeting_chat_member_and_service_fallback_deduplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = SimpleNamespace(id=-100600, title="Test Group")
    user = SimpleNamespace(
        id=2002,
        mention=lambda style: "<b>Alice</b>",
    )
    other = SimpleNamespace(
        id=2003,
        mention=lambda style: "<b>Bob</b>",
    )
    db_chat = SimpleNamespace(
        chat_config=SimpleNamespace(greeting="Hi $user in $chat"),
    )
    sent: list[tuple[int, str]] = []
    replies: list[str] = []

    async def fake_get_chat_by_id(chat_id: int) -> Any:
        return db_chat

    async def fake_send_message(chat_id: int, text: str, **kwargs: Any) -> None:
        sent.append((chat_id, text))

    async def fake_reply(text: str, **kwargs: Any) -> None:
        replies.append(text)

    monkeypatch.setattr(database, "get_chat_by_id", fake_get_chat_by_id)
    client = SimpleNamespace(
        me=SimpleNamespace(id=999),
        send_message=fake_send_message,
    )
    join_update = SimpleNamespace(
        chat=chat,
        old_chat_member=None,
        new_chat_member=SimpleNamespace(
            status=ChatMemberStatus.MEMBER,
            user=user,
            is_member=None,
        ),
    )
    service_message = SimpleNamespace(
        chat=chat,
        new_chat_members=[user],
        reply=fake_reply,
    )
    fallback_message = SimpleNamespace(
        chat=chat,
        new_chat_members=[other],
        reply=fake_reply,
    )
    keys = [
        f"join_greeting:{chat.id}:{user.id}",
        f"join_greeting:{chat.id}:{other.id}",
    ]
    for key in keys:
        await common.memttlcache.delete(key)
    try:
        await greeting_plugin.greeting_chat_member_joined(
            client,  # type: ignore[arg-type]
            join_update,  # type: ignore[arg-type]
        )
        await greeting_plugin.greeting_new_member(
            client,  # type: ignore[arg-type]
            service_message,  # type: ignore[arg-type]
        )
        await greeting_plugin.greeting_new_member(
            client,  # type: ignore[arg-type]
            fallback_message,  # type: ignore[arg-type]
        )
    finally:
        for key in keys:
            await common.memttlcache.delete(key)

    assert sent == [(-100600, "Hi <b>Alice</b> in Test Group")]
    assert replies == ["Hi <b>Bob</b> in Test Group"]
