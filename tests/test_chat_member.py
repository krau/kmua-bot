from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pyrogram.enums import ChatMemberStatus

from kmua import common, database
from kmua.common import ops
from kmua.plugins import chat_member as chat_member_plugin
from kmua.plugins.verify import verify as verify_plugin


def _user(
    user_id: int = 2002,
    *,
    is_deleted: bool = False,
    full_name: str | None = "Alice",
) -> Any:
    return SimpleNamespace(
        id=user_id,
        full_name=full_name,
        is_deleted=is_deleted,
        is_self=False,
    )


def _chat(chat_id: int = -100500) -> Any:
    return SimpleNamespace(id=chat_id, title="Test Group", username=None)


def _member(
    status: ChatMemberStatus,
    user: Any,
    *,
    is_member: bool | None = None,
) -> Any:
    return SimpleNamespace(status=status, user=user, is_member=is_member)


def _update(
    chat: Any,
    *,
    old_member: Any | None,
    new_member: Any | None,
) -> Any:
    return SimpleNamespace(
        chat=chat,
        old_chat_member=old_member,
        new_chat_member=new_member,
    )


def _patch_membership_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {
        "upsert_user": [],
        "upsert_chat": [],
        "add": [],
        "remove": [],
        "verify_left": [],
    }

    async def fake_upsert_user(user: Any) -> Any:
        calls["upsert_user"].append(user.id)
        return SimpleNamespace(id=user.id)

    async def fake_upsert_chat(chat: Any) -> Any:
        calls["upsert_chat"].append(chat.id)
        return SimpleNamespace(id=chat.id)

    async def fake_add(chat: Any, user: Any) -> None:
        calls["add"].append((chat.id, user.id))

    async def fake_remove(user_id: int, chat_id: int) -> bool:
        calls["remove"].append((user_id, chat_id))
        return True

    async def fake_handle_user_left(chat_id: int, user_id: int) -> None:
        calls["verify_left"].append((chat_id, user_id))

    monkeypatch.setattr(database, "upsert_user", fake_upsert_user)
    monkeypatch.setattr(database, "upsert_chat", fake_upsert_chat)
    monkeypatch.setattr(database, "add_association_in_chat", fake_add)
    monkeypatch.setattr(database, "remove_association", fake_remove)
    monkeypatch.setattr(
        verify_plugin,
        "handle_user_left",
        fake_handle_user_left,
    )
    return calls


@pytest.mark.parametrize(
    ("old_status", "new_status", "new_is_member"),
    [
        (None, ChatMemberStatus.MEMBER, None),
        (ChatMemberStatus.LEFT, ChatMemberStatus.MEMBER, None),
        (None, ChatMemberStatus.RESTRICTED, True),
    ],
)
async def test_chat_member_updated_adds_on_membership_gain(
    monkeypatch: pytest.MonkeyPatch,
    old_status: ChatMemberStatus | None,
    new_status: ChatMemberStatus,
    new_is_member: bool | None,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user()
    chat = _chat()
    old_member = _member(old_status, user) if old_status is not None else None
    new_member = _member(new_status, user, is_member=new_is_member)
    cache_key = f"chat_member:{chat.id}:{user.id}"
    await common.memttlcache.set(cache_key, "stale", ttl=60)

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(chat, old_member=old_member, new_member=new_member),
    )

    assert calls["upsert_user"] == [user.id]
    assert calls["upsert_chat"] == [chat.id]
    assert calls["add"] == [(chat.id, user.id)]
    assert calls["remove"] == []
    assert calls["verify_left"] == []
    assert await common.memttlcache.get(cache_key) is None


@pytest.mark.parametrize(
    ("old_status", "new_status", "new_is_member"),
    [
        (ChatMemberStatus.MEMBER, None, None),
        (ChatMemberStatus.MEMBER, ChatMemberStatus.LEFT, None),
        (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.LEFT, None),
        (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED, False),
    ],
)
async def test_chat_member_updated_removes_on_membership_loss(
    monkeypatch: pytest.MonkeyPatch,
    old_status: ChatMemberStatus,
    new_status: ChatMemberStatus | None,
    new_is_member: bool | None,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user()
    chat = _chat()
    old_member = _member(old_status, user)
    new_member = (
        _member(new_status, user, is_member=new_is_member)
        if new_status is not None
        else None
    )

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(chat, old_member=old_member, new_member=new_member),
    )

    assert calls["add"] == []
    assert calls["remove"] == [(user.id, chat.id)]
    assert calls["verify_left"] == [(chat.id, user.id)]


@pytest.mark.parametrize(
    "old_status",
    [None, ChatMemberStatus.MEMBER, ChatMemberStatus.LEFT],
)
async def test_chat_member_updated_cleans_up_on_ban(
    monkeypatch: pytest.MonkeyPatch,
    old_status: ChatMemberStatus | None,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user()
    chat = _chat()
    old_member = _member(old_status, user) if old_status is not None else None
    new_member = _member(ChatMemberStatus.BANNED, user)

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(chat, old_member=old_member, new_member=new_member),
    )

    assert calls["add"] == []
    assert calls["remove"] == [(user.id, chat.id)]
    assert calls["verify_left"] == [(chat.id, user.id)]


async def test_chat_member_updated_ignores_unban_without_rejoining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user()
    chat = _chat()

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(
            chat,
            old_member=_member(ChatMemberStatus.BANNED, user),
            new_member=_member(ChatMemberStatus.LEFT, user),
        ),
    )

    assert calls["add"] == []
    assert calls["remove"] == []
    assert calls["verify_left"] == []


@pytest.mark.parametrize(
    ("new_status", "new_is_member"),
    [
        (ChatMemberStatus.ADMINISTRATOR, None),
        (ChatMemberStatus.RESTRICTED, True),
    ],
)
async def test_chat_member_updated_keeps_association_on_role_change(
    monkeypatch: pytest.MonkeyPatch,
    new_status: ChatMemberStatus,
    new_is_member: bool | None,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user()
    chat = _chat()

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(
            chat,
            old_member=_member(ChatMemberStatus.MEMBER, user),
            new_member=_member(new_status, user, is_member=new_is_member),
        ),
    )

    assert calls["upsert_user"] == [user.id]
    assert calls["upsert_chat"] == [chat.id]
    assert calls["add"] == []
    assert calls["remove"] == []
    assert calls["verify_left"] == []


async def test_chat_member_updated_cleans_up_deleted_user_on_leave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user(is_deleted=True)
    chat = _chat()

    await chat_member_plugin.chat_member_updated(
        None,  # type: ignore[arg-type]
        _update(
            chat,
            old_member=_member(ChatMemberStatus.MEMBER, user),
            new_member=_member(ChatMemberStatus.LEFT, user),
        ),
    )

    assert calls["upsert_user"] == []
    assert calls["remove"] == [(user.id, chat.id)]
    assert calls["verify_left"] == [(chat.id, user.id)]


async def test_left_chat_member_fallback_cleans_up_without_db_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_membership_side_effects(monkeypatch)
    user = _user(full_name=None)
    chat = _chat()

    async def unexpected_get_user(user_id: int) -> Any:
        raise AssertionError("leave cleanup must not require a persisted user")

    monkeypatch.setattr(database, "get_user_by_id", unexpected_get_user)
    message = SimpleNamespace(chat=chat, left_chat_member=user)

    await chat_member_plugin.on_left_chat_member(
        None,  # type: ignore[arg-type]
        message,  # type: ignore[arg-type]
    )

    assert calls["upsert_chat"] == [chat.id]
    assert calls["remove"] == [(user.id, chat.id)]
    assert calls["verify_left"] == [(chat.id, user.id)]


async def test_syncmembers_allows_anonymous_group_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = _chat(-100600)
    db_chat = SimpleNamespace(
        id=chat.id,
        chat_config=SimpleNamespace(lang="en"),
    )
    replies: list[str] = []
    synced: list[int] = []
    cooldown_key = f"sync_members:{chat.id}"

    async def fake_upsert_chat(chat_obj: Any) -> Any:
        assert chat_obj is chat
        return db_chat

    async def unexpected_permission_check(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("anonymous admins should not require a DB user lookup")

    async def fake_sync(chat_id: int) -> Any:
        synced.append(chat_id)
        return SimpleNamespace(removed=2, checked=3)

    async def fake_reply(text: str, **kwargs: Any) -> None:
        replies.append(text)

    monkeypatch.setattr(database, "upsert_chat", fake_upsert_chat)
    monkeypatch.setattr(
        common,
        "can_user_manage_bot_in_chat",
        unexpected_permission_check,
    )
    monkeypatch.setattr(ops, "sync_chat_members", fake_sync)
    await common.memttlcache.delete(cooldown_key)
    message = SimpleNamespace(
        chat=chat,
        sender_chat=chat,
        from_user=None,
        reply_text=fake_reply,
    )
    try:
        await chat_member_plugin.sync_chat_members(
            None,  # type: ignore[arg-type]
            message,  # type: ignore[arg-type]
        )
    finally:
        await common.memttlcache.delete(cooldown_key)

    assert synced == [chat.id]
    assert len(replies) == 2


async def test_syncmembers_releases_cooldown_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = _chat(-100601)
    user = _user()
    db_chat = SimpleNamespace(
        id=chat.id,
        chat_config=SimpleNamespace(lang="en"),
    )
    replies: list[str] = []
    cooldown_key = f"sync_members:{chat.id}"

    async def fake_upsert_chat(chat_obj: Any) -> Any:
        return db_chat

    async def allow_manage(*args: Any, **kwargs: Any) -> bool:
        return True

    async def failing_sync(chat_id: int) -> Any:
        raise RuntimeError("bot is not an administrator")

    async def fake_reply(text: str, **kwargs: Any) -> None:
        replies.append(text)

    monkeypatch.setattr(database, "upsert_chat", fake_upsert_chat)
    monkeypatch.setattr(common, "can_user_manage_bot_in_chat", allow_manage)
    monkeypatch.setattr(ops, "sync_chat_members", failing_sync)
    await common.memttlcache.delete(cooldown_key)
    message = SimpleNamespace(
        chat=chat,
        sender_chat=None,
        from_user=user,
        reply_text=fake_reply,
    )

    await chat_member_plugin.sync_chat_members(
        None,  # type: ignore[arg-type]
        message,  # type: ignore[arg-type]
    )

    assert await common.memttlcache.get(cooldown_key) is None
    assert len(replies) == 2
