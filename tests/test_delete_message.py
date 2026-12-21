from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pyrogram.errors
from pydantic_ai.tools import ToolDefinition
from pyrogram.enums import ChatType

from kmua.plugins.agent import datatype
from kmua.plugins.agent.tools.io.prepares import prepare_delete
from kmua.plugins.agent.tools.io.tools import delete


class _FakeClient:
    def __init__(
        self,
        *,
        bot_id: int = 999,
        messages: dict[tuple[int, int], Any] | None = None,
        raise_on_delete: Exception | None = None,
    ) -> None:
        self.me = SimpleNamespace(id=bot_id)
        self._messages = messages or {}
        self._raise_on_delete = raise_on_delete
        self.deleted: list[tuple[int, int]] = []

    async def get_messages(self, chat_id: int, message_ids: int) -> Any:
        return self._messages.get((chat_id, message_ids))

    async def delete_messages(self, chat_id: int, message_ids: int) -> int:
        if self._raise_on_delete is not None:
            raise self._raise_on_delete
        self.deleted.append((chat_id, message_ids))
        return 1


def _make_ctx(
    client: _FakeClient,
    *,
    chat_id: int,
    user_id: int = 1001,
    chat_type: ChatType = ChatType.SUPERGROUP,
    is_scheduled_run: bool = False,
) -> Any:
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=chat_id, type=chat_type))
    deps = datatype.ContextDeps(
        client=client,  # type: ignore[arg-type]
        user_id=user_id,
        chat_id=chat_id,
        message=msg,  # type: ignore[arg-type]
        is_scheduled_run=is_scheduled_run,
    )
    return SimpleNamespace(deps=deps)


async def test_delete_message_in_group_only_allows_bot_own_messages() -> None:
    chat_id = -100123
    client = _FakeClient(
        bot_id=999,
        messages={
            (chat_id, 10): SimpleNamespace(
                id=10,
                empty=False,
                outgoing=False,
                from_user=SimpleNamespace(id=999),
                chat=SimpleNamespace(id=chat_id),
            ),
            (chat_id, 11): SimpleNamespace(
                id=11,
                empty=False,
                outgoing=False,
                from_user=SimpleNamespace(id=1001),
                chat=SimpleNamespace(id=chat_id),
            ),
            (chat_id, 12): SimpleNamespace(
                id=12,
                empty=False,
                outgoing=False,
                from_user=None,
                sender_chat=SimpleNamespace(id=chat_id),
                chat=SimpleNamespace(id=chat_id),
            ),
        },
    )
    ctx = _make_ctx(client, chat_id=chat_id, chat_type=ChatType.SUPERGROUP)

    ok = await delete(ctx, "chat://message/10")
    assert ok == "Deleted message 10."
    assert client.deleted == [(chat_id, 10)]

    denied_user = await delete(ctx, "chat://message/11")
    assert "only delete your own messages" in denied_user
    assert client.deleted == [(chat_id, 10)]

    denied_anon = await delete(ctx, "chat://message/12")
    assert "only delete your own messages" in denied_anon
    assert client.deleted == [(chat_id, 10)]


async def test_delete_message_in_private_allows_both_sides_and_blocks_cross_dm() -> None:
    user_id = 1001
    client = _FakeClient(
        bot_id=999,
        messages={
            (user_id, 20): SimpleNamespace(
                id=20,
                empty=False,
                outgoing=True,
                from_user=SimpleNamespace(id=999),
                chat=SimpleNamespace(id=user_id),
            ),
            (user_id, 21): SimpleNamespace(
                id=21,
                empty=False,
                outgoing=False,
                from_user=SimpleNamespace(id=user_id),
                chat=SimpleNamespace(id=user_id),
            ),
            (user_id, 22): SimpleNamespace(
                id=22,
                empty=False,
                outgoing=False,
                from_user=SimpleNamespace(id=2002),
                chat=SimpleNamespace(id=2002),  # another user's DM
            ),
        },
    )
    ctx = _make_ctx(client, chat_id=user_id, user_id=user_id, chat_type=ChatType.PRIVATE)

    assert await delete(ctx, "chat://message/20") == "Deleted message 20."
    assert await delete(ctx, "chat://message/21") == "Deleted message 21."
    assert client.deleted == [(user_id, 20), (user_id, 21)]

    cross = await delete(ctx, "chat://message/22")
    assert "does not belong to this chat" in cross
    assert client.deleted == [(user_id, 20), (user_id, 21)]


async def test_delete_message_validation_errors_and_prepare_delete() -> None:
    chat_id = 1001
    client = _FakeClient(
        bot_id=999,
        messages={
            (chat_id, 30): SimpleNamespace(
                id=30,
                empty=True,
                chat=SimpleNamespace(id=chat_id),
            ),
            (chat_id, 31): SimpleNamespace(
                id=31,
                empty=False,
                outgoing=True,
                from_user=SimpleNamespace(id=999),
                chat=SimpleNamespace(id=chat_id),
            ),
        },
        raise_on_delete=pyrogram.errors.MessageDeleteForbidden(),
    )
    ctx = _make_ctx(client, chat_id=chat_id, user_id=chat_id, chat_type=ChatType.PRIVATE)

    assert "Invalid chat:// delete target" in await delete(ctx, "chat://history")
    assert "Invalid message id" in await delete(ctx, "chat://message/abc")
    assert "Invalid message id" in await delete(ctx, "chat://message/0")
    assert "not found" in await delete(ctx, "chat://message/30")
    assert "Telegram refused to delete" in await delete(ctx, "chat://message/31")

    sched_ctx = _make_ctx(
        client,
        chat_id=chat_id,
        user_id=chat_id,
        chat_type=ChatType.PRIVATE,
        is_scheduled_run=True,
    )
    assert "disabled during scheduled runs" in await delete(sched_ctx, "chat://message/31")

    tool_def = ToolDefinition(name="delete", description=delete.__doc__ or "")
    prepared = await prepare_delete(ctx, tool_def)
    assert prepared is not None and "chat://message/<id>" in (prepared.description or "")
    assert await prepare_delete(sched_ctx, tool_def) is None
