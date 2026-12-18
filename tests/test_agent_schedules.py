import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua.config import app_config
from kmua.database import agent_schedule
from kmua.database.agent_schedule import AgentScheduledTask
from kmua.database.models import Base
from kmua.plugins.agent import quota, scheduler
from kmua.plugins.agent.tools.schedule import manage_scheduled_tasks


@pytest.fixture
async def schedule_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    monkeypatch.setattr("kmua.database.db.AsyncSessionFactory", session_factory)
    yield engine
    await engine.dispose()


def test_validate_cron_enforces_minimum_interval() -> None:
    now = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    # Every minute should be rejected under a 30-minute floor.
    with pytest.raises(ValueError, match="minimum allowed interval"):
        agent_schedule.validate_cron_expression(
            "* * * * *", "Asia/Shanghai", min_interval_minutes=30, now=now
        )

    # Non-uniform cron (08:00 and 08:01 daily) must still be caught even when
    # evaluated at 08:00:30 where the first gap is 23h59m.
    mid_burst = datetime(2026, 12, 17, 0, 0, 30, tzinfo=UTC)  # 08:00:30 Asia/Shanghai
    with pytest.raises(ValueError, match="minimum allowed interval"):
        agent_schedule.validate_cron_expression(
            "0,1 8 * * *", "Asia/Shanghai", min_interval_minutes=30, now=mid_burst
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


async def test_agent_mode_pipeline_filters_silent_output(
    schedule_db, monkeypatch
) -> None:
    import pyrogram

    from kmua.plugins.agent import agent as agent_module
    from kmua.plugins.agent import prompt as prompt_module
    from kmua.plugins.agent import runner

    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="盯新版本",
        prompt="如果没新版本就回复 [NO_NOTIFY]",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    class _FakeClient:
        async def get_chat(self, chat_id: int):
            return SimpleNamespace(
                id=chat_id,
                type=pyrogram.enums.ChatType.PRIVATE,
                first_name="user",
            )

    fake_agent = object()
    fake_model = object()
    run_calls: list[dict] = []
    registered: list[tuple[int, int]] = []

    async def fake_run_agent(**kwargs):
        run_calls.append(kwargs)

    async def fake_run_registered(chat_id: int, user_id: int, coro):
        registered.append((chat_id, user_id))
        await coro

    async def fake_build_ctx_info(**_kwargs):
        return None

    async def fake_get_input_prompt(*_args, **_kwargs):
        return (["trigger prompt"], False, {})

    async def fail_deliver(*_args, **_kwargs):
        raise AssertionError("agent-mode scheduler must not send directly")

    async def fake_can_start(_subject) -> bool:
        return True

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "fake/model")
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(scheduler, "_get_client", lambda: _FakeClient())
    monkeypatch.setattr(scheduler, "_deliver_scheduled_output", fail_deliver)
    monkeypatch.setattr(quota, "can_start", fake_can_start)
    monkeypatch.setattr(agent_module, "agent", fake_agent)
    monkeypatch.setattr(agent_module, "model", fake_model)
    monkeypatch.setattr(agent_module, "_run_registered", fake_run_registered)
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    monkeypatch.setattr(prompt_module, "build_ctx_info", fake_build_ctx_info)
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)

    await scheduler.execute_scheduled_task(task, now=now)

    assert registered == [(1001, 1001)]
    assert len(run_calls) == 1
    call = run_calls[0]
    assert call["agi"] is fake_agent
    assert call["model"] is fake_model
    assert call["trace_kind"] == "scheduled_task"
    assert call["subject"].user_id == 1001
    assert call["message"].id == 0
    assert call["message"]._output_filter("[NO_NOTIFY]") is False
    assert call["message"]._output_filter("有新版本") is True
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_COMPLETED
    assert refreshed.run_count == 1


async def test_poll_claims_before_run_and_does_not_replay_on_error(
    schedule_db, monkeypatch
) -> None:
    now = datetime.now(UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=-100555,
        is_group=True,
        mode=agent_schedule.MODE_MESSAGE,
        title="定时提醒",
        prompt="喝水",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="*/30 * * * *",
        timezone="UTC",
        next_run_at=now - timedelta(seconds=1),
    )

    spawned: list = []

    def fake_spawn(coro, *, name=None):
        spawned.append(coro)
        return None

    async def boom(*_args, **_kwargs):
        raise RuntimeError("crash before run")

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "fake/model")
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    monkeypatch.setattr(scheduler.common, "spawn", fake_spawn)
    monkeypatch.setattr(scheduler, "execute_scheduled_task", boom)

    await scheduler.poll_scheduled_tasks()
    assert len(spawned) == 1
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.next_run_at is not None
    assert agent_schedule.ensure_utc(refreshed.next_run_at) > now
    assert refreshed.run_count == 0

    # The run crashes before doing anything; the firing was already claimed so
    # the next poll must not replay it.
    with pytest.raises(RuntimeError):
        await spawned[0]
    assert task.id not in scheduler._inflight_task_ids

    await scheduler.poll_scheduled_tasks()
    assert len(spawned) == 1


async def test_poll_defers_task_when_conversation_is_busy(
    schedule_db, monkeypatch
) -> None:
    from kmua.plugins.agent import state

    now = datetime.now(UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        mode=agent_schedule.MODE_MESSAGE,
        title="提醒",
        prompt="hi",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now - timedelta(seconds=1),
    )

    spawned: list = []

    def fake_spawn(coro, *, name=None):
        spawned.append(coro)
        return None

    async def noop_execute(*_args, **_kwargs):
        return None

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "fake/model")
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    monkeypatch.setattr(scheduler.common, "spawn", fake_spawn)
    monkeypatch.setattr(scheduler, "execute_scheduled_task", noop_execute)

    lock = state.get_conversation_lock(task.chat_id, task.user_id)
    await lock.acquire()
    try:
        await scheduler.poll_scheduled_tasks()
        assert spawned == []
        refreshed = await agent_schedule.get_scheduled_task(task.id)
        assert refreshed is not None
        assert refreshed.status == agent_schedule.STATUS_ACTIVE
        assert refreshed.run_count == 0
    finally:
        lock.release()

    await scheduler.poll_scheduled_tasks()
    assert len(spawned) == 1
    # Claim advanced the one-shot to completed before the run starts.
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_COMPLETED
    await spawned[0]
    assert task.id not in scheduler._inflight_task_ids


async def test_poll_advances_misfired_task_without_running(
    schedule_db, monkeypatch
) -> None:
    now = datetime.now(UTC)
    stale = now - timedelta(hours=2)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=-100556,
        is_group=True,
        mode=agent_schedule.MODE_MESSAGE,
        title="过期提醒",
        prompt="喝水",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=stale,
    )

    spawned: list = []

    def fake_spawn(coro, *, name=None):
        spawned.append(coro)
        return None

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_model", "fake/model")
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    monkeypatch.setattr(scheduler.common, "spawn", fake_spawn)

    await scheduler.poll_scheduled_tasks()
    assert spawned == []
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.next_run_at is not None
    assert agent_schedule.ensure_utc(refreshed.next_run_at) > now
    assert refreshed.last_error == "missed_window"


async def test_claim_scheduled_task_run_is_single_use(schedule_db) -> None:
    due = datetime.now(UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="每小时",
        prompt="hi",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 * * * *",
        timezone="UTC",
        next_run_at=due,
    )
    next_run = due + timedelta(hours=1)
    claimed = await agent_schedule.claim_scheduled_task_run(
        task.id,
        expected_next_run_at=due,
        next_run_at=next_run,
        completed=False,
    )
    assert claimed is True
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert agent_schedule.ensure_utc(refreshed.next_run_at) == next_run
    assert refreshed.status == agent_schedule.STATUS_ACTIVE

    # A second claimer holding the old next_run_at loses the race.
    again = await agent_schedule.claim_scheduled_task_run(
        task.id,
        expected_next_run_at=due,
        next_run_at=next_run,
        completed=False,
    )
    assert again is False


async def test_output_filter_suppresses_silent_reply(monkeypatch) -> None:
    import pyrogram

    from kmua.plugins.agent import output

    sent: list[str] = []

    class _FakeMessage:
        chat = SimpleNamespace(id=1001, type=pyrogram.enums.ChatType.PRIVATE)
        from_user = SimpleNamespace(id=1001)
        sender_chat = None

        async def reply_text(self, text: str, **_kwargs):
            sent.append(text)
            return SimpleNamespace(id=1)

    message = _FakeMessage()
    message._output_filter = lambda text: not scheduler.is_silent_output(text)

    async def no_rich() -> bool:
        return False

    monkeypatch.setattr(output, "_rich_output_enabled", no_rich)
    client = SimpleNamespace()

    await output.reply_output(client, message, "[NO_NOTIFY]")  # type: ignore[arg-type]
    assert sent == []

    await output.reply_output(client, message, "有新版本")  # type: ignore[arg-type]
    assert sent == ["有新版本"]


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
        col_names = {
            c["name"] for c in insp.get_columns(AgentScheduledTask.__tablename__)
        }
        assert "mode" in col_names
        idx_names = {
            i["name"] for i in insp.get_indexes(AgentScheduledTask.__tablename__)
        }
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

    sent: list[tuple[int, str, str, str | None]] = []

    async def fake_deliver(
        chat_id: int,
        text: str,
        *,
        title: str,
        creator_label: str | None = None,
        **_kw,
    ) -> bool:
        sent.append((chat_id, title, text, creator_label))
        return True

    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("LLM / quota must not be invoked for mode='message'")

    monkeypatch.setattr(app_config, "agent_schedule_allow_group_messages", True)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", fail_if_called)
    monkeypatch.setattr(quota, "settle", fail_if_called)
    monkeypatch.setattr(scheduler, "_deliver_scheduled_output", fake_deliver)

    await scheduler.execute_scheduled_task(task, now=now)

    assert len(sent) == 1
    assert sent[0][:3] == (-100123456, "开会提醒", "半小时到了，准备开会")
    assert sent[0][3] is not None and "tg://user?id=1001" in sent[0][3]
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_COMPLETED
    assert refreshed.run_count == 1


def _make_tool_ctx(*, user_id: int, chat_id: int, is_group_chat: bool):
    deps = SimpleNamespace(
        user_id=user_id,
        chat_id=chat_id,
        is_group_chat=is_group_chat,
        message=SimpleNamespace(message_thread_id=None),
    )
    return SimpleNamespace(deps=deps)


async def test_group_mode_update_cannot_bypass_via_private_chat(
    schedule_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", False)
    monkeypatch.setattr(app_config, "agent_schedule_allow_group_messages", True)

    group_ctx = _make_tool_ctx(user_id=1001, chat_id=-100999, is_group_chat=True)
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    # Creating mode="agent" in a group is rejected.
    denied = await manage_scheduled_tasks(
        group_ctx,
        operation="create",
        mode="agent",
        title="群AI任务",
        prompt="搜新闻",
        schedule_type="once",
        run_at=future_iso,
    )
    assert denied.startswith("Error:")

    # Creating mode="message" in a group succeeds.
    created = await manage_scheduled_tasks(
        group_ctx,
        operation="create",
        mode="message",
        title="群提醒",
        prompt="开会啦",
        schedule_type="once",
        run_at=future_iso,
    )
    assert created.startswith("Created scheduled task:")

    tasks = await agent_schedule.list_scheduled_tasks(1001, chat_id=-100999)
    assert len(tasks) == 1
    task_id = tasks[0].id

    # Trying to escalate the group task to mode="agent" from private chat is rejected.
    dm_ctx = _make_tool_ctx(user_id=1001, chat_id=1001, is_group_chat=False)
    escalate = await manage_scheduled_tasks(
        dm_ctx,
        operation="update",
        task_id=task_id,
        mode="agent",
    )
    assert escalate.startswith("Error:")
    refreshed = await agent_schedule.get_scheduled_task(task_id)
    assert refreshed is not None and refreshed.mode == agent_schedule.MODE_MESSAGE


async def test_update_reactivates_failed_one_shot_task(schedule_db) -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="一次性提醒",
        prompt="喝水",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=past,
    )
    await agent_schedule.advance_misfired_task(task.id, next_run_at=None)
    failed = await agent_schedule.get_scheduled_task(task.id)
    assert failed is not None and failed.status == agent_schedule.STATUS_FAILED

    dm_ctx = _make_tool_ctx(user_id=1001, chat_id=1001, is_group_chat=False)
    new_time = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    res = await manage_scheduled_tasks(
        dm_ctx,
        operation="update",
        task_id=task.id,
        run_at=new_time,
    )
    assert res.startswith("Updated scheduled task:")
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.next_run_at is not None


async def test_execute_pauses_group_agent_task_when_config_disabled(
    schedule_db, monkeypatch
) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=-100888,
        is_group=True,
        mode=agent_schedule.MODE_AGENT,
        title="群AI早报",
        prompt="总结新闻",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", False)

    await scheduler.execute_scheduled_task(task, now=now)

    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_PAUSED
    assert refreshed.last_error == "group_agent_disabled"


def test_render_schedules_panel_folds_old_terminal_tasks() -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    tasks: list[AgentScheduledTask] = [
        AgentScheduledTask(
            id=1,
            user_id=1001,
            chat_id=1001,
            mode=agent_schedule.MODE_MESSAGE,
            title="活跃任务",
            prompt="hello",
            schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
            timezone="Asia/Shanghai",
            status=agent_schedule.STATUS_ACTIVE,
            next_run_at=now,
            run_count=0,
        )
    ]
    for i in range(2, 10):
        tasks.append(
            AgentScheduledTask(
                id=i,
                user_id=1001,
                chat_id=1001,
                mode=agent_schedule.MODE_MESSAGE,
                title=f"历史任务{i}",
                prompt="done",
                schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
                timezone="Asia/Shanghai",
                status=agent_schedule.STATUS_COMPLETED,
                next_run_at=None,
                run_count=1,
            )
        )

    text, markup = scheduler._render_schedules_panel(tasks)
    assert "#1 活跃任务" in text
    assert "#9 历史任务9" in text
    assert "#2 历史任务2" not in text
    assert "另有 3 条历史已完成/失败任务已折叠" in text
    assert markup is not None
    assert len(markup.inline_keyboard) == 6  # 1 live + 5 terminal


async def test_resume_blocks_max_runs_exhausted_and_user_limit(
    schedule_db, monkeypatch
) -> None:
    future = datetime.now(UTC) + timedelta(hours=2)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="限次任务",
        prompt="检查状态",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=future,
        max_runs=1,
    )
    await agent_schedule.record_scheduled_task_success(
        task.id, ran_at=datetime.now(UTC), next_run_at=None, completed=True
    )

    dm_ctx = _make_tool_ctx(user_id=1001, chat_id=1001, is_group_chat=False)
    res_max = await manage_scheduled_tasks(dm_ctx, operation="resume", task_id=task.id)
    assert res_max.startswith("Error:") and "max_runs" in res_max

    # Failed unlimited cron task cannot be resumed past agent_schedule_max_per_user.
    monkeypatch.setattr(app_config, "agent_schedule_max_per_user", 1)
    failed_task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="失败任务",
        prompt="检查状态",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 9 * * *",
        timezone="UTC",
        next_run_at=future,
    )
    await agent_schedule.record_scheduled_task_failure(
        failed_task.id,
        error="boom",
        max_failures=1,
        next_run_at=None,
        force_status=agent_schedule.STATUS_FAILED,
    )
    # Occupy the single allowed active slot.
    await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="占位任务",
        prompt="hi",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=future,
    )

    res_limit = await manage_scheduled_tasks(
        dm_ctx, operation="resume", task_id=failed_task.id
    )
    assert res_limit.startswith("Error:") and "limit reached" in res_limit


async def test_prompt_length_limits_and_mode_downgrade(schedule_db) -> None:
    dm_ctx = _make_tool_ctx(user_id=1001, chat_id=1001, is_group_chat=False)
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    too_long_msg = await manage_scheduled_tasks(
        dm_ctx,
        operation="create",
        mode="message",
        title="超长提醒",
        prompt="a" * (agent_schedule.MAX_PROMPT_LEN_MESSAGE + 1),
        schedule_type="once",
        run_at=future_iso,
    )
    assert too_long_msg.startswith("Error:") and "exceeds the maximum" in too_long_msg

    too_long_agent = await manage_scheduled_tasks(
        dm_ctx,
        operation="create",
        mode="agent",
        title="超长AI",
        prompt="b" * (agent_schedule.MAX_PROMPT_LEN_AGENT + 1),
        schedule_type="once",
        run_at=future_iso,
    )
    assert (
        too_long_agent.startswith("Error:") and "exceeds the maximum" in too_long_agent
    )

    # 1500-char agent prompt succeeds, then switching mode -> message must be rejected.
    ok_agent = await manage_scheduled_tasks(
        dm_ctx,
        operation="create",
        mode="agent",
        title="长AI任务",
        prompt="c" * 1500,
        schedule_type="once",
        run_at=future_iso,
    )
    assert ok_agent.startswith("Created scheduled task:")
    tasks = await agent_schedule.list_scheduled_tasks(1001, chat_id=1001)
    switch_err = await manage_scheduled_tasks(
        dm_ctx,
        operation="update",
        task_id=tasks[0].id,
        mode="message",
    )
    assert switch_err.startswith("Error:") and "exceeds the maximum" in switch_err


async def test_group_per_chat_limit_and_admin_can_delete_others(
    schedule_db, monkeypatch
) -> None:
    import pyrogram.enums

    monkeypatch.setattr(app_config, "agent_schedule_allow_group_messages", True)
    monkeypatch.setattr(app_config, "agent_schedule_max_per_chat", 2)
    monkeypatch.setattr(app_config, "agent_schedule_max_per_user", 10)

    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    chat_id = -100777
    ctx_u1 = _make_tool_ctx(user_id=1001, chat_id=chat_id, is_group_chat=True)
    ctx_u2 = _make_tool_ctx(user_id=2002, chat_id=chat_id, is_group_chat=True)
    ctx_u3 = _make_tool_ctx(user_id=3003, chat_id=chat_id, is_group_chat=True)

    r1 = await manage_scheduled_tasks(
        ctx_u1,
        operation="create",
        mode="message",
        title="提醒1",
        prompt="hi1",
        schedule_type="once",
        run_at=future_iso,
    )
    r2 = await manage_scheduled_tasks(
        ctx_u2,
        operation="create",
        mode="message",
        title="提醒2",
        prompt="hi2",
        schedule_type="once",
        run_at=future_iso,
    )
    assert r1.startswith("Created") and r2.startswith("Created")

    r3 = await manage_scheduled_tasks(
        ctx_u3,
        operation="create",
        mode="message",
        title="提醒3",
        prompt="hi3",
        schedule_type="once",
        run_at=future_iso,
    )
    assert r3.startswith("Error:") and "Group scheduled task limit reached" in r3

    # Admin view lists all tasks in the group with creator attribution.
    all_group_tasks = await agent_schedule.list_chat_scheduled_tasks(chat_id)
    assert len(all_group_tasks) == 2
    panel_text, _ = scheduler._render_schedules_panel(
        all_group_tasks, show_owner=True, owner_names={1001: "Alice", 2002: "Bob"}
    )
    assert "管理员视图" in panel_text
    assert "Alice" in panel_text and "Bob" in panel_text

    # Non-admin user 3003 cannot delete user 1001's task via callback; admin 9009 can.
    target_id = all_group_tasks[0].id
    answers: list[tuple[str, bool]] = []

    class _FakeMessage:
        chat = SimpleNamespace(id=chat_id, type=pyrogram.enums.ChatType.SUPERGROUP)

        async def edit_text(self, *_a, **_kw):
            pass

    class _FakeCallback:
        def __init__(self, uid: int, data: str):
            self.from_user = SimpleNamespace(id=uid)
            self.data = data
            self.message = _FakeMessage()

        async def answer(self, text: str, show_alert: bool = False):
            answers.append((text, show_alert))

    async def fake_is_admin(_client, _cid: int, uid: int) -> bool:
        return uid == 9009

    monkeypatch.setattr(scheduler, "_is_group_admin", fake_is_admin)
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)

    await scheduler.on_schedule_callback(
        None,
        _FakeCallback(3003, f"agent_sched:delete:{target_id}"),  # type: ignore[arg-type]
    )
    assert answers[-1] == ("任务不存在或无权操作。", True)
    assert await agent_schedule.get_scheduled_task(target_id) is not None

    await scheduler.on_schedule_callback(
        None,
        _FakeCallback(9009, f"agent_sched:delete:{target_id}"),  # type: ignore[arg-type]
    )
    assert answers[-1] == (f"已删除任务 #{target_id}", False)
    assert await agent_schedule.get_scheduled_task(target_id) is None


def test_group_messages_disabled_by_default() -> None:
    from kmua.config import _AppConfig

    cfg = _AppConfig(
        token="123:abc",
        api_id=1,
        api_hash="hash",
        owners=[1],
    )
    assert cfg.agent_schedule_allow_groups is False
    assert cfg.agent_schedule_allow_group_messages is False
    assert cfg.agent_schedule_max_per_chat == 15
