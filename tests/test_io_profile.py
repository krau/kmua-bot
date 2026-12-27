from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.types import ChatMember

from kmua import common
from kmua.common import tgmethod
from kmua.plugins.agent import datatype
from kmua.plugins.agent.tools.io.profile import (
    _group_member_data,
    _profile_data,
    _read_user,
)


class _FakeClient:
    def __init__(self, chats: dict[int, Any]) -> None:
        self._chats = chats
        self.me = SimpleNamespace(id=999)

    async def get_chat(self, target: int | str) -> Any:
        return self._chats[target]


def _make_ctx(
    client: Any,
    *,
    user_id: int,
    chat_id: int,
    chat_type: ChatType,
) -> Any:
    message = SimpleNamespace(
        id=1,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
    )
    deps = datatype.ContextDeps(
        client=client,
        user_id=user_id,
        chat_id=chat_id,
        message=message,  # type: ignore[arg-type]
    )
    return SimpleNamespace(deps=deps)


def test_profile_data_includes_telegram_and_group_member_details() -> None:
    user = SimpleNamespace(
        id=2002,
        is_bot=False,
        is_premium=True,
        language_code="zh-hans",
        full_name="Bob",
        usernames=[
            SimpleNamespace(username="bob", active=True),
            SimpleNamespace(username="bob_old", active=False),
            SimpleNamespace(username="bob_alt", active=True),
        ],
    )
    member = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR,
        custom_title="猫猫管理员",
        tag="核心成员",
        privileges=SimpleNamespace(is_anonymous=False),
        user=user,
    )
    chat = SimpleNamespace(
        id=2002,
        type=ChatType.PRIVATE,
        first_name="Bob",
        last_name=None,
        full_name="Bob",
        username="bob",
        bio="喜欢写代码",
        photo=SimpleNamespace(big_file_id="photo-id"),
        usernames=user.usernames,
        birthday=SimpleNamespace(day=18, month=6, year=None),
        personal_channel=SimpleNamespace(
            id=-100123,
            title="Bob 的频道",
            username="bob_channel",
        ),
    )

    data = _profile_data(chat, group_member=member)

    assert data["id"] == 2002
    assert data["is_bot"] is False
    assert data["is_premium"] is True
    assert data["language_code"] == "zh-hans"
    assert data["active_usernames"] == ["bob", "bob_alt"]
    assert data["birthday"] == {"day": 18, "month": 6}
    assert data["personal_channel"] == {
        "id": -100123,
        "title": "Bob 的频道",
        "username": "bob_channel",
    }
    assert data["group_member"] == {
        "role": "administrator",
        "custom_title": "猫猫管理员",
        "is_anonymous": False,
    }
    assert "is_verified" not in data
    assert "common_chats" not in data


def test_group_member_title_fields_follow_telegram_role() -> None:
    admin = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR,
        custom_title="猫猫管理员",
        tag="猫猫管理员",
        privileges=SimpleNamespace(is_anonymous=False),
    )
    member = SimpleNamespace(
        status=ChatMemberStatus.MEMBER,
        custom_title=None,
        tag="核心成员",
        subscription_until_date=datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
    )
    restricted = SimpleNamespace(
        status=ChatMemberStatus.RESTRICTED,
        custom_title=None,
        tag="受限成员",
        until_date=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )

    assert _group_member_data(admin) == {
        "role": "administrator",
        "custom_title": "猫猫管理员",
        "is_anonymous": False,
    }
    assert _group_member_data(member) == {
        "role": "member",
        "tag": "核心成员",
        "until_date": "2026-02-03T04:05:06+00:00",
    }
    assert _group_member_data(restricted) == {
        "role": "restricted",
        "tag": "受限成员",
        "until_date": "2026-01-02T03:04:05+00:00",
    }


async def test_read_user_in_group_returns_fresh_role_and_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(
        id=2002,
        is_bot=False,
        is_premium=False,
        full_name="Bob",
        usernames=[SimpleNamespace(username="bob", active=True)],
    )
    member = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR,
        custom_title="猫猫管理员",
        tag="核心成员",
        privileges=SimpleNamespace(is_anonymous=True),
        user=user,
    )
    chat = SimpleNamespace(
        id=2002,
        type=ChatType.PRIVATE,
        first_name="Bob",
        last_name=None,
        full_name="Bob",
        username="bob",
        bio=None,
        photo=None,
        usernames=user.usernames,
    )
    calls: list[tuple[int, int | str, bool]] = []

    async def fake_get_chat_member(
        client: Any,
        chat_id: int,
        user_id: int | str,
        *,
        use_cache: bool = True,
    ) -> Any:
        calls.append((chat_id, user_id, use_cache))
        return member

    monkeypatch.setattr(common, "get_chat_member", fake_get_chat_member)
    client = _FakeClient({2002: chat})
    ctx = _make_ctx(
        client,
        user_id=1001,
        chat_id=-100500,
        chat_type=ChatType.SUPERGROUP,
    )

    raw = await _read_user(ctx, "/2002")
    assert isinstance(raw, str)
    data = json.loads(raw)

    assert calls == [(-100500, 2002, False)]
    assert data["group_member"] == {
        "role": "administrator",
        "custom_title": "猫猫管理员",
        "is_anonymous": True,
    }


async def test_read_user_in_private_chat_skips_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = SimpleNamespace(
        id=1001,
        type=ChatType.PRIVATE,
        first_name="Alice",
        last_name=None,
        full_name="Alice",
        username="alice",
        bio="hello",
        photo=None,
        usernames=[SimpleNamespace(username="alice", active=True)],
    )

    async def unexpected_get_chat_member(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("private profile reads must not query group membership")

    monkeypatch.setattr(common, "get_chat_member", unexpected_get_chat_member)
    ctx = _make_ctx(
        _FakeClient({1001: chat}),
        user_id=1001,
        chat_id=1001,
        chat_type=ChatType.PRIVATE,
    )

    raw = await _read_user(ctx, "/current")
    assert isinstance(raw, str)
    data = json.loads(raw)

    assert data["full_name"] == "Alice"
    assert data["active_usernames"] == ["alice"]
    assert "group_member" not in data


async def test_read_user_rejects_restricted_non_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member = SimpleNamespace(
        status=ChatMemberStatus.RESTRICTED,
        is_member=False,
    )

    async def fake_get_chat_member(
        client: Any,
        chat_id: int,
        user_id: int | str,
        *,
        use_cache: bool = True,
    ) -> Any:
        return member

    monkeypatch.setattr(common, "get_chat_member", fake_get_chat_member)
    ctx = _make_ctx(
        _FakeClient({}),
        user_id=1001,
        chat_id=-100500,
        chat_type=ChatType.SUPERGROUP,
    )

    with pytest.raises(ValueError, match="not a member of this group"):
        await _read_user(ctx, "/2002")


async def test_get_chat_member_can_refresh_cached_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached = ChatMember(status=ChatMemberStatus.MEMBER, tag="旧头衔")
    fresh = ChatMember(status=ChatMemberStatus.MEMBER, tag="新头衔")

    class _FakeCache:
        def __init__(self) -> None:
            self.values: dict[str, Any] = {"chat_member:-100:2002": cached}

        async def get(self, key: str, default: Any = None) -> Any:
            return self.values.get(key, default)

        async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
            self.values[key] = value

    cache = _FakeCache()
    monkeypatch.setattr(tgmethod, "memttlcache", cache)
    client = SimpleNamespace(
        get_chat_member=AsyncMock(return_value=fresh),
    )

    assert await tgmethod.get_chat_member(client, -100, 2002) is cached
    client.get_chat_member.assert_not_awaited()

    result = await tgmethod.get_chat_member(
        client,
        -100,
        2002,
        use_cache=False,
    )

    assert result is fresh
    client.get_chat_member.assert_awaited_once_with(-100, 2002)
    assert cache.values["chat_member:-100:2002"] is fresh
