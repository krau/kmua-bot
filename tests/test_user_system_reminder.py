"""Tests for operator-configured one-shot user agent_system_reminder."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from kmua import database
from kmua.config import app_config, runtime_config
from kmua.database import db as db_mod
from kmua.database import user as user_db
from kmua.database.models import Base, UserConfig, UserData
from kmua.plugins.agent.prompt import format_user_system_reminder
from kmua.plugins.agent.tools.io.sessions import _strip_profile_tags
from kmua.webapp import schemas, serializers
from kmua.webapp.routers import admin as admin_router


@pytest.fixture
async def sqlite_user_db(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[int]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[UserData.__table__],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(db_mod, "AsyncSessionFactory", factory)
    monkeypatch.setattr(runtime_config, "db_is_postgres", False)
    monkeypatch.setattr(runtime_config, "db_is_sqlite", True)
    monkeypatch.setattr(runtime_config, "db_is_mysql", False)

    uid = 99001
    async with factory() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=uid,
                    full_name="Sponsor Cat",
                    username="sponsor_cat",
                    is_bot=False,
                    is_real_user=True,
                )
            )
    yield uid
    await engine.dispose()


def test_user_config_normalizes_agent_system_reminder() -> None:
    cfg = UserConfig.from_dict({"agent_system_reminder": "  感谢赞助支持！  "})
    assert cfg.agent_system_reminder == "感谢赞助支持！"

    blank = UserConfig.from_dict({"agent_system_reminder": "   "})
    assert blank.agent_system_reminder is None

    absent = UserConfig.from_dict({})
    assert absent.agent_system_reminder is None


def test_format_user_system_reminder_and_session_strip() -> None:
    assert format_user_system_reminder(None) is None
    assert format_user_system_reminder("   ") is None

    block = format_user_system_reminder("对方刚赞助了 kmua，自然真诚地感谢一下")
    assert block is not None
    assert block.startswith("<system_reminder>")
    assert block.endswith("</system_reminder>")
    assert "对方刚赞助了 kmua" in block

    # Transcript cleaner must strip <system_reminder> blocks automatically
    combined = f"早安呀\n\n{block}"
    assert _strip_profile_tags(combined).strip() == "早安呀"


@pytest.mark.asyncio
async def test_consume_user_agent_system_reminder_cas_semantics(
    sqlite_user_db: int,
) -> None:
    uid = sqlite_user_db
    reminder_v1 = "对方刚刚在爱发电赞助支持了 kmua，请在这次回复里真诚感谢一下~"
    await database.patch_user_config(uid, agent_system_reminder=reminder_v1)

    cfg = await user_db.get_user_config(uid)
    assert cfg.agent_system_reminder == reminder_v1

    # CAS mismatch must NOT clobber the stored reminder
    assert (
        await database.consume_user_agent_system_reminder(
            uid, expected="另一条旧提醒"
        )
        is False
    )
    assert (await user_db.get_user_config(uid)).agent_system_reminder == reminder_v1

    # Matching CAS clears it atomically
    assert (
        await database.consume_user_agent_system_reminder(uid, expected=reminder_v1)
        is True
    )
    assert (await user_db.get_user_config(uid)).agent_system_reminder is None

    # Second consume is a clean no-op
    assert (
        await database.consume_user_agent_system_reminder(uid, expected=reminder_v1)
        is False
    )


@pytest.mark.asyncio
async def test_admin_patch_and_serializer_for_agent_system_reminder(
    sqlite_user_db: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = sqlite_user_db
    owner_id = 10001
    admin_id = 10002
    monkeypatch.setattr(app_config, "owners", [owner_id])
    monkeypatch.setattr(app_config, "webapp_admin_edit_user", True)

    # Validation enforces max length (1000 chars)
    with pytest.raises(ValidationError):
        schemas.AdminUserPatch(agent_system_reminder="x" * 1001)

    # Field is owner-only
    assert "agent_system_reminder" in admin_router._OWNER_ONLY_FIELDS

    target = await user_db.get_user_by_id(uid)
    assert target is not None
    assert serializers.admin_user_out(target).agent_system_reminder is None

    # Owner applies a reminder via _apply_user_field
    change_set = await admin_router._apply_user_field(
        target, "agent_system_reminder", "  刚赞助了 50 元，表达开心和感谢  "
    )
    assert change_set is not None
    assert change_set.old is None
    assert change_set.new == "刚赞助了 50 元，表达开心和感谢"

    refreshed = await user_db.get_user_by_id(uid)
    assert refreshed is not None
    assert (
        serializers.admin_user_out(refreshed).agent_system_reminder
        == "刚赞助了 50 元，表达开心和感谢"
    )

    # Saving the same value is a no-op
    assert (
        await admin_router._apply_user_field(
            refreshed, "agent_system_reminder", "刚赞助了 50 元，表达开心和感谢"
        )
        is None
    )

    # Saving blank string clears the reminder
    change_clear = await admin_router._apply_user_field(
        refreshed, "agent_system_reminder", "   "
    )
    assert change_clear is not None
    assert change_clear.old == "刚赞助了 50 元，表达开心和感谢"
    assert change_clear.new is None

    cleared = await user_db.get_user_by_id(uid)
    assert cleared is not None
    assert serializers.admin_user_out(cleared).agent_system_reminder is None

    # Non-owner global admin attempting update_user has field skipped
    fake_request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    global_admin = SimpleNamespace(
        id=admin_id, is_owner=False, roles=["admin"]
    )
    monkeypatch.setattr(admin_router.write_limiter, "check", lambda _key: None)

    async def _fake_user_detail(row: UserData) -> schemas.AdminUserDetailOut:
        return schemas.AdminUserDetailOut(
            **serializers.admin_user_out(row).model_dump(),
            chats=[],
            quote_count=0,
            gift_count=0,
        )

    monkeypatch.setattr(admin_router, "_user_detail", _fake_user_detail)
    res = await admin_router.update_user(
        fake_request,  # type: ignore[arg-type]
        global_admin,  # type: ignore[arg-type]
        schemas.AdminUserPatch(agent_system_reminder="偷偷注入"),
        user_id=uid,
    )
    assert res.changed == []
    assert len(res.skipped) == 1
    assert res.skipped[0].field == "agent_system_reminder"
    assert (await user_db.get_user_config(uid)).agent_system_reminder is None
