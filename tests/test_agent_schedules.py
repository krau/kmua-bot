import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic_ai.usage import RunUsage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua.database import agent_schedule
from kmua.database.agent_schedule import AgentScheduledTask
from kmua.database.models import Base
from kmua.plugins.agent import quota, scheduler, trace


@pytest.fixture
async def schedule_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    monkeypatch.setattr("kmua.database.db.AsyncSessionLocal", session_factory)
    yield engine
    await engine.dispose()


def test_validate_cron_enforces_minimum_interval() -> None:
    now = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    # Every minute should be rejected under a 30-minute floor.
    with pytest.raises(ValueError, match="minimum allowed interval"):
        agent_schedule.validate_cron_expression(
            "* * * * *", "Asia/Shanghai", min_interval_minutes=30, now=now
        )

    # Every 30 minutes or daily should pass.
    agent_schedule.validate_cron_expression(
        "*/30 * * * *", "Asia/Shanghai", min_interval_minutes=30, now=now
    )
    agent_schedule.validate_cron_expression(
        "0 8 * * *", "Asia/Shanghai", min_interval_minutes=30, now=now
    )


def test_parse_run_at_respects_timezone() -> None:
    utc_dt = agent_schedule.parse_run_at("2026-12-20T08:00:00", "Asia/Shanghai")
    assert utc_dt == datetime(2026, 12, 20, 0, 0, tzinfo=UTC)

    explicit = agent_schedule.parse_run_at("2026-12-20T08:00:00+08:00", "UTC")
    assert explicit == datetime(2026, 12, 20, 0, 0, tzinfo=UTC)


def test_is_silent_output() -> None:
    assert scheduler.is_silent_output("[NO_NOTIFY]")
    assert scheduler.is_silent_output("  NO_NOTIFY  ")
    assert scheduler.is_silent_output("   ")
    assert not scheduler.is_silent_output("新版本发布了")


async def test_crud_and_user_isolation(schedule_db) -> None:
    future = datetime.now(UTC) + timedelta(hours=2)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="早报",
        prompt="搜一下今天的热点新闻",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="Asia/Shanghai",
        next_run_at=future,
    )
    assert task.id is not None
    assert await agent_schedule.count_active_scheduled_tasks(1001) == 1
    assert await agent_schedule.list_scheduled_tasks(2002) == []

    # Another user cannot mutate or delete user 1001's task.
    assert await agent_schedule.delete_scheduled_task(task.id, 2002) is False
    assert (
        await agent_schedule.set_scheduled_task_status(
            task.id, 2002, agent_schedule.STATUS_PAUSED
        )
        is None
    )

    paused = await agent_schedule.set_scheduled_task_status(
        task.id, 1001, agent_schedule.STATUS_PAUSED
    )
    assert paused is not None and paused.status == agent_schedule.STATUS_PAUSED

    assert await agent_schedule.delete_scheduled_task(task.id, 1001) is True
    assert await agent_schedule.get_scheduled_task(task.id) is None


async def test_misfired_cron_advances_without_running(schedule_db, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    stale = now - timedelta(hours=2)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="每日提醒",
        prompt="提醒我喝水",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=stale,
    )

    ran = False

    async def fake_can_start(_subject):
        nonlocal ran
        ran = True
        return True

    monkeypatch.setattr(quota, "can_start", fake_can_start)
    await scheduler.execute_scheduled_task(task, now=now)

    assert not ran
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.next_run_at is not None
    assert agent_schedule.ensure_utc(refreshed.next_run_at) > now


async def test_quota_exhausted_auto_pauses_task(schedule_db, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="每日热点",
        prompt="总结今天的新闻",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=now,
    )

    notified: list[tuple[int, str]] = []

    async def fake_can_start(_subject):
        return False

    async def fake_notify(chat_id: int, title: str, reason: str, **_kw):
        notified.append((chat_id, title))

    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", fake_can_start)
    monkeypatch.setattr(scheduler, "_notify_paused", fake_notify)

    await scheduler.execute_scheduled_task(task, now=now)

    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_PAUSED
    assert refreshed.last_error == "quota_exhausted"
    assert notified == [(1001, "每日热点")]


async def test_silent_output_settles_billing_without_sending(
    schedule_db, monkeypatch
) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="盯新版本",
        prompt="如果没新版本就回复 [NO_NOTIFY]",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    class _FakeResult:
        output = "[NO_NOTIFY]"
        usage = RunUsage(input_tokens=500, output_tokens=20)

    class _FakeAgent:
        async def run(self, **_kwargs):
            return _FakeResult()

    sent: list[str] = []
    settled: list[RunUsage] = []

    async def fake_deliver(_chat_id: int, text: str, **_kw) -> bool:
        sent.append(text)
        return True

    async def fake_settle(_subject, usage: RunUsage) -> None:
        settled.append(usage)

    async def fake_start_trace(*_args, **_kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(scheduler, "_schedule_agent", _FakeAgent())
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())
    monkeypatch.setattr(quota, "settle", fake_settle)
    monkeypatch.setattr(scheduler, "_deliver_scheduled_output", fake_deliver)
    monkeypatch.setattr(trace, "start_trace", fake_start_trace)
    monkeypatch.setattr(trace, "mark_trace", lambda *_a, **_kw: None)
    monkeypatch.setattr(trace, "finish_trace", lambda *_a, **_kw: None)

    await scheduler.execute_scheduled_task(task, now=now)

    assert sent == []
    assert len(settled) == 1
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_COMPLETED
    assert refreshed.run_count == 1


async def _async_true() -> bool:
    return True


def test_alembic_migration_upgrade_and_downgrade() -> None:
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "a9b0c1d2e3f4_add_agent_scheduled_tasks.py"
    )
    spec = importlib.util.spec_from_file_location("agent_schedule_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        insp = sa.inspect(conn)
        assert insp.has_table(AgentScheduledTask.__tablename__)
        col_names = {c["name"] for c in insp.get_columns(AgentScheduledTask.__tablename__)}
        assert "mode" in col_names
        idx_names = {i["name"] for i in insp.get_indexes(AgentScheduledTask.__tablename__)}
        assert "ix_agent_scheduled_tasks_user_chat" in idx_names
        assert "ix_agent_scheduled_tasks_due_active" in idx_names

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert not sa.inspect(conn).has_table(AgentScheduledTask.__tablename__)


async def test_static_message_mode_skips_llm_and_quota(
    schedule_db, monkeypatch
) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=-100123456,
        is_group=True,
        mode=agent_schedule.MODE_MESSAGE,
        title="开会提醒",
        prompt="半小时到了，准备开会",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    sent: list[tuple[int, str, str]] = []

    async def fake_deliver(chat_id: int, text: str, *, title: str, **_kw) -> bool:
        sent.append((chat_id, title, text))
        return True

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("LLM / quota must not be invoked for mode='message'")

    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", fail_if_called)
    monkeypatch.setattr(quota, "settle", fail_if_called)
    monkeypatch.setattr(scheduler, "_deliver_scheduled_output", fake_deliver)

    await scheduler.execute_scheduled_task(task, now=now)

    assert sent == [(-100123456, "开会提醒", "半小时到了，准备开会")]
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_COMPLETED
    assert refreshed.run_count == 1
