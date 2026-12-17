from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua.database import db
from kmua.database import scheduled_task as st
from kmua.database.models import AgentScheduledTask
from kmua.plugins.agent import agent as agent_module
from kmua.plugins.agent import scheduled_task as service

NOW = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)


@pytest.fixture
async def session_factory(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: AgentScheduledTask.metadata.create_all(
                c, tables=[AgentScheduledTask.__table__]
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "AsyncSessionFactory", factory)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _create(**overrides) -> AgentScheduledTask | None:
    kwargs = dict(
        chat_id=100,
        creator_id=7,
        title="news",
        prompt="整理今天的科技新闻",
        schedule_kind="cron",
        schedule_value="0 8 * * *",
        timezone="Asia/Shanghai",
        next_run_at=datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
    )
    kwargs.update(overrides)
    return await st.create_scheduled_task(**kwargs)


async def test_create_list_and_get(session_factory) -> None:
    task = await _create()
    assert task is not None
    assert task.id is not None
    assert task.enabled is True

    tasks = await st.list_scheduled_tasks(100)
    assert [t.id for t in tasks] == [task.id]
    assert tasks[0].prompt == "整理今天的科技新闻"
    assert await st.get_scheduled_task(task.id) is not None
    assert await st.get_scheduled_task(task.id + 99) is None
    assert await st.count_scheduled_tasks(100) == 1
    assert await st.count_scheduled_tasks(100, enabled_only=True) == 1
    assert await st.count_scheduled_tasks(999) == 0


async def test_due_only_returns_enabled_tasks_that_are_due(session_factory) -> None:
    due = await _create(next_run_at=NOW - timedelta(minutes=1))
    later = await _create(next_run_at=NOW + timedelta(hours=1))
    paused = await _create(next_run_at=NOW - timedelta(minutes=1))
    assert due and later and paused
    await st.set_scheduled_task_enabled(paused.id, enabled=False, next_run_at=None)

    tasks = await st.get_due_scheduled_tasks(NOW)
    assert [t.id for t in tasks] == [due.id]


async def test_mark_fired_and_finish(session_factory) -> None:
    task = await _create()
    assert task is not None
    ok = await st.mark_scheduled_task_fired(
        task.id,
        fired_at=NOW,
        next_run_at=NOW + timedelta(days=1),
        enabled=True,
    )
    assert ok is True
    reloaded = await st.get_scheduled_task(task.id)
    assert reloaded is not None
    assert reloaded.last_run_at.replace(tzinfo=UTC) == NOW
    assert reloaded.next_run_at.replace(tzinfo=UTC) == NOW + timedelta(days=1)
    assert reloaded.enabled is True
    assert reloaded.last_status == "running"

    await st.finish_scheduled_task_run(task.id, status="error", error="boom" * 200)
    reloaded = await st.get_scheduled_task(task.id)
    assert reloaded is not None
    assert reloaded.last_status == "error"
    assert reloaded.last_error is not None
    assert len(reloaded.last_error) <= 512


async def test_one_time_firing_disables_task(session_factory) -> None:
    task = await _create(
        schedule_kind="once",
        schedule_value="2026-12-18T08:00:00+08:00",
        next_run_at=NOW,
    )
    assert task is not None
    await st.mark_scheduled_task_fired(
        task.id, fired_at=NOW, next_run_at=None, enabled=False
    )
    reloaded = await st.get_scheduled_task(task.id)
    assert reloaded is not None
    assert reloaded.enabled is False
    assert reloaded.next_run_at is None


async def test_pause_and_resume(session_factory) -> None:
    task = await _create()
    assert task is not None
    await st.set_scheduled_task_enabled(task.id, enabled=False, next_run_at=None)
    reloaded = await st.get_scheduled_task(task.id)
    assert reloaded is not None
    assert reloaded.enabled is False
    assert reloaded.next_run_at is None

    resumed = await st.set_scheduled_task_enabled(
        task.id, enabled=True, next_run_at=NOW + timedelta(days=2)
    )
    assert resumed is not None
    assert resumed.enabled is True
    assert resumed.next_run_at is not None


async def test_delete(session_factory) -> None:
    task = await _create()
    assert task is not None
    assert await st.delete_scheduled_task(task.id) is True
    assert await st.delete_scheduled_task(task.id) is False
    assert await st.get_scheduled_task(task.id) is None


async def test_delete_finished_one_time_tasks(session_factory) -> None:
    old = await _create(
        schedule_kind="once", schedule_value="2026-12-10T08:00:00+08:00"
    )
    recent = await _create(
        schedule_kind="once", schedule_value="2026-12-16T08:00:00+08:00"
    )
    paused_cron = await _create()
    assert old and recent and paused_cron
    await st.mark_scheduled_task_fired(
        old.id, fired_at=NOW - timedelta(days=8), next_run_at=None, enabled=False
    )
    await st.mark_scheduled_task_fired(
        recent.id, fired_at=NOW - timedelta(days=1), next_run_at=None, enabled=False
    )
    await st.set_scheduled_task_enabled(paused_cron.id, enabled=False, next_run_at=None)

    removed = await st.delete_finished_scheduled_tasks(NOW - timedelta(days=7))
    assert removed == 1
    ids = {t.id for t in await st.list_scheduled_tasks(100)}
    assert old.id not in ids
    assert recent.id in ids
    assert paused_cron.id in ids


async def test_per_chat_task_cap(session_factory, monkeypatch) -> None:
    monkeypatch.setattr(st, "MAX_TASKS_PER_CHAT", 2)
    assert await _create(title="a") is not None
    assert await _create(title="b") is not None
    assert await _create(title="c") is None
    # Another chat is unaffected.
    assert await _create(chat_id=200, title="d") is not None


def _task(**overrides) -> AgentScheduledTask:
    fields = dict(
        id=1,
        chat_id=-100,
        creator_id=7,
        title=None,
        prompt="做点事",
        schedule_kind="cron",
        schedule_value="0 8 * * *",
        timezone="Asia/Shanghai",
        enabled=True,
        next_run_at=NOW,
    )
    fields.update(overrides)
    return AgentScheduledTask(**fields)


async def test_run_due_tasks_claims_and_advances_cron(monkeypatch) -> None:
    task = _task()
    monkeypatch.setattr(service, "_utcnow", lambda: NOW)
    monkeypatch.setattr(service, "app_config", SimpleNamespace(agent=True))
    monkeypatch.setattr(agent_module, "agent", object())

    async def fake_due(now):
        return [task]

    fired: dict[str, object] = {}

    async def fake_mark(task_id, *, fired_at, next_run_at, enabled):
        fired.update(
            task_id=task_id, fired_at=fired_at, next_run_at=next_run_at, enabled=enabled
        )
        return True

    ran: list[tuple[int, datetime]] = []

    async def fake_run(t, at):
        ran.append((t.id, at))
        service._running_task_ids.discard(t.id)

    monkeypatch.setattr(service.database, "get_due_scheduled_tasks", fake_due)
    monkeypatch.setattr(service.database, "mark_scheduled_task_fired", fake_mark)
    monkeypatch.setattr(service, "_run_task_guarded", fake_run)
    try:
        await service.run_due_tasks()
        import asyncio

        await asyncio.sleep(0)
    finally:
        service._running_task_ids.discard(1)

    assert fired == {
        "task_id": 1,
        "fired_at": NOW,
        "next_run_at": datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
        "enabled": True,
    }
    assert ran == [(1, NOW)]


async def test_run_due_tasks_retires_one_time_task(monkeypatch) -> None:
    task = _task(
        id=2,
        schedule_kind="once",
        schedule_value="2026-12-17T14:00:00+08:00",
    )
    monkeypatch.setattr(service, "_utcnow", lambda: NOW)
    monkeypatch.setattr(service, "app_config", SimpleNamespace(agent=True))
    monkeypatch.setattr(agent_module, "agent", object())

    async def fake_due(now):
        return [task]

    fired: dict[str, object] = {}

    async def fake_mark(task_id, *, fired_at, next_run_at, enabled):
        fired.update(
            task_id=task_id, fired_at=fired_at, next_run_at=next_run_at, enabled=enabled
        )
        return True

    async def fake_run(t, at):
        service._running_task_ids.discard(t.id)

    monkeypatch.setattr(service.database, "get_due_scheduled_tasks", fake_due)
    monkeypatch.setattr(service.database, "mark_scheduled_task_fired", fake_mark)
    monkeypatch.setattr(service, "_run_task_guarded", fake_run)
    try:
        await service.run_due_tasks()
        import asyncio

        await asyncio.sleep(0)
    finally:
        service._running_task_ids.discard(2)

    assert fired == {
        "task_id": 2,
        "fired_at": NOW,
        "next_run_at": None,
        "enabled": False,
    }


async def test_run_due_tasks_waits_when_conversation_is_busy(monkeypatch) -> None:
    task = _task(id=3, chat_id=-1003, creator_id=73)
    monkeypatch.setattr(service, "_utcnow", lambda: NOW)
    monkeypatch.setattr(service, "app_config", SimpleNamespace(agent=True))
    monkeypatch.setattr(agent_module, "agent", object())

    async def fake_due(now):
        return [task]

    called: list[int] = []

    async def fake_mark(task_id, **kwargs):
        called.append(task_id)
        return True

    async def fake_run(t, at):
        called.append(t.id)

    monkeypatch.setattr(service.database, "get_due_scheduled_tasks", fake_due)
    monkeypatch.setattr(service.database, "mark_scheduled_task_fired", fake_mark)
    monkeypatch.setattr(service, "_run_task_guarded", fake_run)

    lock = service.state.get_conversation_lock(-1003, 73)
    await lock.acquire()
    try:
        await service.run_due_tasks()
        import asyncio

        await asyncio.sleep(0)
    finally:
        lock.release()

    assert called == []


async def test_run_due_tasks_disables_unusable_schedule(monkeypatch) -> None:
    task = _task(id=4, chat_id=-1004, creator_id=74, schedule_value="not a cron")
    monkeypatch.setattr(service, "_utcnow", lambda: NOW)
    monkeypatch.setattr(service, "app_config", SimpleNamespace(agent=True))
    monkeypatch.setattr(agent_module, "agent", object())

    async def fake_due(now):
        return [task]

    fired: dict[str, object] = {}
    finished: dict[str, object] = {}

    async def fake_mark(task_id, *, fired_at, next_run_at, enabled):
        fired.update(task_id=task_id, next_run_at=next_run_at, enabled=enabled)
        return True

    async def fake_finish(task_id, status, error=None):
        finished.update(task_id=task_id, status=status, error=error)

    ran: list[int] = []

    async def fake_run(t, at):
        ran.append(t.id)

    monkeypatch.setattr(service.database, "get_due_scheduled_tasks", fake_due)
    monkeypatch.setattr(service.database, "mark_scheduled_task_fired", fake_mark)
    monkeypatch.setattr(service, "_finish", fake_finish)
    monkeypatch.setattr(service, "_run_task_guarded", fake_run)

    await service.run_due_tasks()

    assert fired == {"task_id": 4, "next_run_at": None, "enabled": False}
    assert finished["task_id"] == 4
    assert finished["status"] == "error"
    assert ran == []
