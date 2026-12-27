import asyncio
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

from kmua.config import app_config
from kmua.database import agent_schedule
from kmua.database.agent_schedule import AgentScheduledTask
from kmua.database.models import Base
from kmua.plugins.agent import quota, scheduler, trace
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


async def test_quota_exhausted_skips_cron_until_max_failures_then_pauses(
    schedule_db, monkeypatch
) -> None:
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

    monkeypatch.setattr(app_config, "agent_schedule_max_failures", 3)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", fake_can_start)
    monkeypatch.setattr(scheduler, "_notify_paused", fake_notify)

    # First two quota exhaustions skip and advance to next day without pausing.
    await scheduler.execute_scheduled_task(task, now=now)
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.fail_count == 1
    assert refreshed.last_error == "quota_exhausted"
    assert refreshed.next_run_at is not None
    assert agent_schedule.ensure_utc(refreshed.next_run_at) == now + timedelta(days=1)
    assert notified == []

    day2 = now + timedelta(days=1)
    await scheduler.execute_scheduled_task(refreshed, now=day2)
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_ACTIVE
    assert refreshed.fail_count == 2
    assert notified == []

    # Third consecutive quota exhaustion reaches max_failures and pauses with notice.
    day3 = now + timedelta(days=2)
    await scheduler.execute_scheduled_task(refreshed, now=day3)
    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_PAUSED
    assert refreshed.fail_count == 3
    assert refreshed.last_error == "quota_exhausted"
    assert notified == [(1001, "每日热点")]


async def test_silent_output_uses_real_pipeline_without_history_writeback(
    schedule_db, monkeypatch
) -> None:
    from kmua import common
    from kmua.plugins.agent import runner, state

    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="盯新版本",
        prompt="如果没新版本就调用 EndTurn 不通知",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    sentinel_history = [SimpleNamespace(kind="existing-turn")]
    await common.memttlcache.set(state.history_key(1001, 1001), sentinel_history)

    captured: dict[str, object] = {}

    async def fake_run_agent(**kwargs) -> None:
        captured.update(kwargs)

    import pyrogram

    from kmua.plugins.agent import prompt as prompt_module

    class _FakeClient:
        async def get_chat(self, chat_id: int):
            return pyrogram.types.Chat(
                id=chat_id,
                type=pyrogram.enums.ChatType.PRIVATE,
                first_name="user",
            )

    registered: list[tuple[int, int]] = []

    async def fake_run_registered(chat_id: int, user_id: int, coro):
        registered.append((chat_id, user_id))
        return await coro

    async def fake_build_ctx_info(**_kwargs):
        return None

    async def fake_get_input_prompt(*_args, **_kwargs):
        return (["trigger prompt"], False, {})

    fake_client = _FakeClient()
    fake_agent = SimpleNamespace(name="main-agent")
    fake_model = SimpleNamespace(model_name="main-model")

    monkeypatch.setattr(
        scheduler,
        "_get_runtime_pipeline",
        lambda: (
            fake_client,
            fake_agent,
            fake_model,
            fake_model,
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    monkeypatch.setattr(prompt_module, "build_ctx_info", fake_build_ctx_info)
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())

    await scheduler.execute_scheduled_task(task, now=now)

    assert registered == [(1001, 1001)]
    assert captured["agi"] is fake_agent
    assert captured["history"] == sentinel_history
    assert captured["user_prompt"] == ["trigger prompt"]
    assert captured["persist_history"] is False
    assert captured["raise_on_error"] is True
    assert captured["trace_kind"] == "scheduled_task"
    assert captured["coverage_meta"] is None
    assert captured["deps"].is_scheduled_run is True
    assert captured["message"].id == 0
    # Existing conversation history in cache must remain untouched.
    assert await common.memttlcache.get(state.history_key(1001, 1001)) == sentinel_history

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
            id=101,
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
                id=100 + i,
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
    assert "#101" not in text
    assert "#6 历史任务9" in text
    assert "历史任务2" not in text
    assert "另有 3 条历史已完成/失败任务已折叠" in text
    assert markup is not None
    assert len(markup.inline_keyboard) == 6  # 1 live + 5 terminal
    # Button labels use local 1-based numbering while callback_data keeps real DB id.
    assert markup.inline_keyboard[0][0].text == "⏸ 暂停 #1"
    assert markup.inline_keyboard[0][0].callback_data == "agent_sched:pause:101"
    assert markup.inline_keyboard[-1][0].text == "🗑 删除 #6"
    assert markup.inline_keyboard[-1][0].callback_data == "agent_sched:delete:109"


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
        too_long_agent.startswith("Error:")
        and "exceeds the maximum" in too_long_agent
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
        None, _FakeCallback(3003, f"agent_sched:delete:{target_id}")  # type: ignore[arg-type]
    )
    assert answers[-1] == ("任务不存在或无权操作。", True)
    assert await agent_schedule.get_scheduled_task(target_id) is not None

    await scheduler.on_schedule_callback(
        None, _FakeCallback(9009, f"agent_sched:delete:{target_id}")  # type: ignore[arg-type]
    )
    assert answers[-1] == (f"已删除「{all_group_tasks[0].title}」", False)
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


async def test_scheduled_run_hides_schedule_tool_and_blocks_ask_user(
    monkeypatch,
) -> None:
    from pydantic_ai import ModelRetry
    from pydantic_ai.tools import ToolDefinition

    from kmua.plugins.agent.tools.ask import ask_user
    from kmua.plugins.agent.tools.schedule import prepare_schedule_tools

    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    sched_ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=1001,
            is_group_chat=False,
            is_scheduled_run=True,
            message=SimpleNamespace(id=0),
        )
    )
    tool_def = ToolDefinition(name="manage_scheduled_tasks")
    assert await prepare_schedule_tools(sched_ctx, tool_def) is None

    with pytest.raises(ModelRetry, match="disabled during scheduled runs"):
        await ask_user(sched_ctx, question="要继续吗?", options=["要", "不要"])


async def test_same_chat_scheduled_tasks_and_live_session_serialize(
    schedule_db, monkeypatch
) -> None:
    from kmua.plugins.agent import runner, state

    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    chat_id = -100555
    task1 = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=chat_id,
        is_group=True,
        title="群任务1",
        prompt="任务1",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )
    task2 = await agent_schedule.create_scheduled_task(
        user_id=2002,
        chat_id=chat_id,
        is_group=True,
        title="群任务2",
        prompt="任务2",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    active = 0
    max_concurrent = 0
    events: list[str] = []

    async def fake_run_agent(**kwargs) -> None:
        nonlocal active, max_concurrent
        uid = kwargs["user_id"]
        active += 1
        max_concurrent = max(max_concurrent, active)
        events.append(f"start:{uid}")
        await asyncio.sleep(0.05)
        events.append(f"end:{uid}")
        active -= 1

    import pyrogram

    from kmua.plugins.agent import prompt as prompt_module

    class _FakeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid,
                type=(
                    pyrogram.enums.ChatType.SUPERGROUP
                    if cid < 0
                    else pyrogram.enums.ChatType.PRIVATE
                ),
                title="group" if cid < 0 else None,
                first_name=None if cid < 0 else "user",
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    async def fake_build_ctx_info(**_kwargs):
        return None

    async def fake_get_input_prompt(*_args, **_kwargs):
        return (["trigger prompt"], False, {})

    fake_client = _FakeClient()
    fake_agent = SimpleNamespace()
    fake_model = SimpleNamespace()
    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", True)
    monkeypatch.setattr(
        scheduler,
        "_get_runtime_pipeline",
        lambda: (
            fake_client,
            fake_agent,
            fake_model,
            fake_model,
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(prompt_module, "build_ctx_info", fake_build_ctx_info)
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())

    # Two tasks from different users in the same group must not overlap.
    await asyncio.gather(
        scheduler.execute_scheduled_task(task1, now=now),
        scheduler.execute_scheduled_task(task2, now=now),
    )
    assert max_concurrent == 1
    assert len(events) == 4
    assert events[0].startswith("start:") and events[1] == events[0].replace("start:", "end:")

    # A scheduled task must also wait for an in-flight live conversation lock.
    task3 = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        is_group=False,
        title="私聊任务",
        prompt="汇报",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )
    events.clear()
    conv_lock = state.get_conversation_lock(1001, 1001)
    await conv_lock.acquire()
    sched_coro = asyncio.create_task(scheduler.execute_scheduled_task(task3, now=now))
    await asyncio.sleep(0.03)
    assert events == []  # blocked while live conversation holds the lock
    conv_lock.release()
    await sched_coro
    assert events == ["start:1001", "end:1001"]


async def test_claim_before_run_advances_next_run_before_execution_and_blocks_replay(
    schedule_db, monkeypatch
) -> None:
    from kmua.plugins.agent import runner

    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    cron_task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="每日巡检",
        prompt="检查服务",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=now,
    )

    observed_during_run: dict[str, object] = {}

    async def fake_run_agent_crash(**_kwargs) -> None:
        # Inspect DB state *mid-execution*: next_run_at must already be advanced!
        mid = await agent_schedule.get_scheduled_task(cron_task.id)
        assert mid is not None
        observed_during_run["next_run_at"] = (
            agent_schedule.ensure_utc(mid.next_run_at) if mid.next_run_at else None
        )
        observed_during_run["run_count"] = mid.run_count
        # Simulate abrupt crash / BaseException bypassing post-run handlers.
        raise asyncio.CancelledError("simulated process crash")

    import pyrogram

    from kmua.plugins.agent import prompt as prompt_module

    class _FakeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid,
                type=pyrogram.enums.ChatType.PRIVATE,
                first_name="user",
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    async def fake_build_ctx_info(**_kwargs):
        return None

    async def fake_get_input_prompt(*_args, **_kwargs):
        return (["trigger prompt"], False, {})

    fake_client = _FakeClient()
    fake_agent = SimpleNamespace()
    fake_model = SimpleNamespace()
    monkeypatch.setattr(
        scheduler,
        "_get_runtime_pipeline",
        lambda: (
            fake_client,
            fake_agent,
            fake_model,
            fake_model,
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(prompt_module, "build_ctx_info", fake_build_ctx_info)
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)
    monkeypatch.setattr(runner, "run_agent", fake_run_agent_crash)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())

    with pytest.raises(asyncio.CancelledError):
        await scheduler.execute_scheduled_task(cron_task, now=now)

    assert observed_during_run["run_count"] == 1
    assert observed_during_run["next_run_at"] is not None
    assert observed_during_run["next_run_at"] > now  # type: ignore[operator]

    # After simulated crash, task is no longer due at `now` (no replay on restart).
    due_after_crash = await agent_schedule.get_due_scheduled_tasks(now)
    assert all(t.id != cron_task.id for t in due_after_crash)

    # Second claim with the stale `expected_next_run_at` must be rejected by CAS.
    duplicate = await agent_schedule.claim_scheduled_task(
        cron_task.id,
        expected_next_run_at=now,
        ran_at=now,
        next_run_at=now + timedelta(days=1),
        completed=False,
    )
    assert duplicate is None


async def test_scheduled_run_blocks_write_shell_and_cross_chat_tg(
    monkeypatch,
) -> None:
    from pydantic_ai.tools import ToolDefinition

    from kmua.plugins.agent.tools.io.prepares import (
        prepare_delete,
        prepare_edit,
        prepare_write,
    )
    from kmua.plugins.agent.tools.shell_tool import prepare_shell_tools
    from kmua.plugins.agent.tools.tg_ops import tg

    monkeypatch.setattr(app_config, "agent_shell_enabled", True)
    monkeypatch.setattr(app_config, "agent_shell_allowed_chats", [1001])
    monkeypatch.setattr(app_config, "agent_workspace_enabled", True)

    ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=1001,
            is_group_chat=False,
            is_scheduled_run=True,
            message=SimpleNamespace(id=0, chat=SimpleNamespace(id=1001)),
            client=SimpleNamespace(),
        )
    )
    dummy_def = ToolDefinition(name="dummy", description="desc")
    assert await prepare_shell_tools(ctx, dummy_def) is None  # type: ignore[arg-type]
    assert await prepare_write(ctx, dummy_def) is None  # type: ignore[arg-type]
    assert await prepare_edit(ctx, dummy_def) is None  # type: ignore[arg-type]
    assert await prepare_delete(ctx, dummy_def) is None  # type: ignore[arg-type]

    block_res = await tg(ctx, "blockUser", {"duration_minutes": 10})  # type: ignore[arg-type]
    assert "disabled during scheduled runs" in block_res

    cross_res = await tg(
        ctx, "sendMessage", {"chat_id": 2002, "text": "spam"}  # type: ignore[arg-type]
    )
    assert "Cross-chat" in cross_res or "Error:" in cross_res


async def test_scheduled_run_quota_exhausted_under_lock_does_not_claim(
    schedule_db, monkeypatch
) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="额度竞态测试",
        prompt="汇报",
        schedule_type=agent_schedule.SCHEDULE_TYPE_ONCE,
        next_run_at=now,
    )

    calls = 0

    async def fake_can_start(_subject) -> bool:
        nonlocal calls
        calls += 1
        # First pre-lock check passes; second check inside lock fails.
        return calls == 1

    notified: list[str] = []

    async def fake_notify(_cid: int, title: str, _reason: str, **_kw) -> None:
        notified.append(title)

    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", fake_can_start)
    monkeypatch.setattr(scheduler, "_notify_paused", fake_notify)

    await scheduler.execute_scheduled_task(task, now=now)

    refreshed = await agent_schedule.get_scheduled_task(task.id)
    assert refreshed is not None
    assert refreshed.status == agent_schedule.STATUS_PAUSED
    assert refreshed.last_error == "quota_exhausted"
    assert refreshed.run_count == 0
    assert notified == ["额度竞态测试"]


async def test_exhausted_max_runs_cron_failure_marks_failed(schedule_db) -> None:
    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=1001,
        title="最后一次cron",
        prompt="巡检",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="UTC",
        next_run_at=now,
        max_runs=1,
    )
    claimed = await agent_schedule.claim_scheduled_task(
        task.id,
        expected_next_run_at=now,
        ran_at=now,
        next_run_at=None,
        completed=True,
    )
    assert claimed is not None and claimed.status == agent_schedule.STATUS_COMPLETED

    updated = await agent_schedule.record_scheduled_task_failure(
        task.id,
        error="RuntimeError: boom",
        max_failures=3,
        next_run_at=None,
    )
    assert updated is not None
    assert updated.status == agent_schedule.STATUS_FAILED
    assert updated.fail_count == 1


async def test_scheduled_run_scope_prevents_steering_hijack() -> None:
    from kmua.plugins.agent import safety, state

    assert not state.is_scheduled_running(1001, 1001)
    with state.scheduled_run_scope(1001, 1001):
        assert state.is_scheduled_running(1001, 1001)
        state.enqueue_interjection(1001, 1001, "live user msg")
        enqueued: list[str] = []
        fake_ctx = SimpleNamespace(
            deps=SimpleNamespace(chat_id=1001, user_id=1001, is_scheduled_run=True),
            enqueue=lambda text, **_kw: enqueued.append(text),
        )
        req_ctx = object()
        out = await safety.SteeringInjection().before_model_request(
            fake_ctx, req_ctx  # type: ignore[arg-type]
        )
        assert out is req_ctx
        assert enqueued == []
    assert not state.is_scheduled_running(1001, 1001)
    # Queued user message was NOT drained by the scheduled run.
    assert state.drain_steering(1001, 1001) == ["live user msg"]


async def test_group_and_cron_scheduled_runs_do_not_inherit_personal_history(
    schedule_db, monkeypatch
) -> None:
    import pyrogram

    from kmua import common
    from kmua.plugins.agent import prompt as prompt_module
    from kmua.plugins.agent import runner, state

    now = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    group_id = -100424242
    user_id = 1001

    group_task = await agent_schedule.create_scheduled_task(
        user_id=user_id,
        chat_id=group_id,
        is_group=True,
        title="每日早报",
        prompt="总结群聊",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 7 * * *",
        timezone="Asia/Shanghai",
        next_run_at=now,
    )
    dm_cron_task = await agent_schedule.create_scheduled_task(
        user_id=user_id,
        chat_id=user_id,
        is_group=False,
        title="私聊每日速递",
        prompt="查热点",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 8 * * *",
        timezone="Asia/Shanghai",
        next_run_at=now,
    )

    sentinel_history = [SimpleNamespace(kind="old-turn")]
    await common.memttlcache.set(state.history_key(group_id, user_id), sentinel_history)
    await common.memttlcache.set(state.history_key(user_id, user_id), sentinel_history)
    await common.memttlcache.set(
        state.prompt_coverage_key(group_id, user_id), SimpleNamespace(last_message_id=99)
    )
    await common.memttlcache.set(
        state.prompt_coverage_key(user_id, user_id), SimpleNamespace(last_message_id=99)
    )

    captured_runs: list[dict[str, object]] = []
    ctx_info_calls: list[bool] = []
    prompt_inputs: list[tuple[object, object]] = []

    async def fake_run_agent(**kwargs) -> None:
        captured_runs.append(dict(kwargs))

    async def fake_build_ctx_info(**kwargs):
        ctx_info_calls.append(bool(kwargs["is_group_chat"]))
        return SimpleNamespace(tag="dm-profile")

    async def fake_get_input_prompt(_client, _msg, *, ctx=None, coverage=None, **_kw):
        prompt_inputs.append((ctx, coverage))
        return (["trigger prompt"], False, {})

    class _FakeClient:
        async def get_chat(self, cid: int):
            if cid < 0:
                return pyrogram.types.Chat(
                    id=cid, type=pyrogram.enums.ChatType.SUPERGROUP, title="测试群"
                )
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.PRIVATE, first_name="user"
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", True)
    monkeypatch.setattr(
        scheduler,
        "_get_runtime_pipeline",
        lambda: (
            _FakeClient(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    monkeypatch.setattr(prompt_module, "build_ctx_info", fake_build_ctx_info)
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())

    await scheduler.execute_scheduled_task(group_task, now=now)
    await scheduler.execute_scheduled_task(dm_cron_task, now=now)

    assert len(captured_runs) == 2
    # Group cron: empty history, no personal ctx_info, no coverage.
    assert captured_runs[0]["history"] == []
    assert prompt_inputs[0] == (None, None)
    # Private cron: empty history and no coverage, but keeps user's DM ctx_info.
    assert captured_runs[1]["history"] == []
    assert getattr(prompt_inputs[1][0], "tag", None) == "dm-profile"
    assert prompt_inputs[1][1] is None
    assert ctx_info_calls == [False]


async def test_chat_history_in_scheduled_run_uses_latest_message_id_tracker(
    monkeypatch,
) -> None:
    from kmua import common
    from kmua.common import tgmethod
    from kmua.common.tgmethod import HistoryMessage
    from kmua.plugins.agent.tools import bot as bot_tools

    chat_id = -100919191
    tgmethod._chat_latest_msg_ids.pop(chat_id, None)
    tgmethod._chat_cached_msg_ids.pop(chat_id, None)
    await common.memttlcache.delete(tgmethod.chat_latest_message_id_key(chat_id))

    sched_ctx = SimpleNamespace(
        deps=SimpleNamespace(
            chat_id=chat_id,
            user_id=1001,
            is_private=False,
            is_group_chat=True,
            is_scheduled_run=True,
            message=SimpleNamespace(id=0),
        )
    )

    # Without any known latest message ID, return an explicit error (not "No messages").
    unknown_res = await bot_tools.get_history_messages(sched_ctx)  # type: ignore[arg-type]
    assert unknown_res.startswith("Error:")
    assert "no recent message ID" in unknown_res

    # Monotonic tracking: higher IDs advance, lower IDs never regress, survives L1 drop.
    await tgmethod.record_chat_latest_message_id(chat_id, 5000)
    await tgmethod.record_chat_latest_message_id(chat_id, 4200)
    assert await tgmethod.get_chat_latest_message_id(chat_id) == 5000

    # Simulate process restart (L1 cleared) -> still restored from memttlcache.
    tgmethod._chat_latest_msg_ids.pop(chat_id, None)
    await tgmethod.record_chat_latest_message_id(chat_id, 4900)
    assert await tgmethod.get_chat_latest_message_id(chat_id) == 5000

    fetched_ranges: list[list[int]] = []

    async def fake_fetch(cid: int, ids: list[int]) -> list[HistoryMessage]:
        assert cid == chat_id
        fetched_ranges.append(ids)
        return [
            HistoryMessage(
                message_id=5000,
                chat_id=chat_id,
                user_id=1001,
                text="昨晚聊得很热闹",
                time=datetime(2026, 12, 24, 22, 0, tzinfo=UTC),
            )
        ]

    async def fake_get_user(_uid: int):
        return SimpleNamespace(full_name="Alice")

    monkeypatch.setattr(bot_tools, "_fetch_history_messages", fake_fetch)
    monkeypatch.setattr(bot_tools.database, "get_user_by_id", fake_get_user)

    res = await bot_tools.get_history_messages(sched_ctx, count=10)  # type: ignore[arg-type]
    assert fetched_ranges == [list(range(4991, 5001))]
    assert "昨晚聊得很热闹" in res
    assert "<5000> Alice:" in res


async def test_chat_history_and_search_timestamps_match_local_timezone(
    monkeypatch,
) -> None:
    from kmua.common.tgmethod import HistoryMessage
    from kmua.plugins.agent.tools import bot as bot_tools
    from kmua.services import btts

    ts = int(datetime(2026, 12, 24, 15, 30, 0, tzinfo=UTC).timestamp())
    expected = bot_tools._format_local_timestamp(datetime.fromtimestamp(ts, UTC))

    async def fake_get_user(_uid: int):
        return SimpleNamespace(full_name="Bob")

    monkeypatch.setattr(bot_tools.database, "get_user_by_id", fake_get_user)

    hist_out = await bot_tools._format_history(
        [
            HistoryMessage(
                message_id=101,
                chat_id=-100123,
                user_id=2002,
                text="hello",
                time=datetime.fromtimestamp(ts, UTC),
            )
        ]
    )
    assert f"[{expected}]<101> Bob: hello" in hist_out

    class _FakeBTTS:
        async def is_chat_indexed(self, _cid: int) -> bool:
            return True

        async def search(self, **_kwargs):
            return (
                btts.SearchResultResponse(
                    results=btts.SearchResult(
                        hits=[
                            btts.SearchHit(
                                id=101,
                                type="text",
                                user_id=2002,
                                chat_id=123,
                                timestamp=ts,
                                message="hello",
                            )
                        ]
                    ),
                    status="ok",
                ),
                "",
            )

    monkeypatch.setattr(btts, "btts_client", _FakeBTTS())
    ctx = SimpleNamespace(deps=SimpleNamespace(chat_id=-100123))
    search_out = await bot_tools.search_messages(ctx, "hello")  # type: ignore[arg-type]
    assert f"[{expected}]<101> Bob: hello" in search_out


async def test_group_prompt_hides_zero_message_id() -> None:
    import pyrogram

    from kmua.plugins.agent import input_format

    chat = pyrogram.types.Chat(
        id=-100111, type=pyrogram.enums.ChatType.SUPERGROUP, title="测试群"
    )
    user = pyrogram.types.User(id=1001, first_name="Alice")
    fake_client = SimpleNamespace()

    msg_zero = pyrogram.types.Message(
        id=0, chat=chat, from_user=user, text="定时任务触发"
    )
    prompt_zero, _ = await input_format.build_group_prompt(
        fake_client, msg_zero, [], None  # type: ignore[arg-type]
    )
    assert "消息 ID: 0" not in str(prompt_zero[0])

    msg_real = pyrogram.types.Message(id=88, chat=chat, from_user=user, text="正常消息")
    prompt_real, _ = await input_format.build_group_prompt(
        fake_client, msg_real, [], None  # type: ignore[arg-type]
    )
    assert "消息 ID: 88" in str(prompt_real[0])


async def test_scheduled_task_drops_non_forum_and_general_thread_id(
    schedule_db, monkeypatch
) -> None:
    import pyrogram

    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", True)
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    # Non-forum supergroup: even if message_thread_id were set, task must store None.
    supergroup_chat = pyrogram.types.Chat(
        id=-1009988, type=pyrogram.enums.ChatType.SUPERGROUP, title="普通群"
    )
    sg_ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=-1009988,
            is_group_chat=True,
            message=SimpleNamespace(chat=supergroup_chat, message_thread_id=61238),
        )
    )
    res_sg = await manage_scheduled_tasks(
        sg_ctx,  # type: ignore[arg-type]
        operation="create",
        mode="agent",
        title="普通群日报",
        prompt="总结群聊",
        schedule_type="once",
        run_at=future_iso,
    )
    assert res_sg.startswith("Created scheduled task:")
    sg_tasks = await agent_schedule.list_scheduled_tasks(1001, chat_id=-1009988)
    assert len(sg_tasks) == 1
    assert sg_tasks[0].thread_id is None

    # Forum group General topic (id=1) stores None; custom topic (id=55) is kept.
    forum_chat = pyrogram.types.Chat(
        id=-1009989, type=pyrogram.enums.ChatType.FORUM, title="话题群", is_forum=True
    )
    general_ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=-1009989,
            is_group_chat=True,
            message=SimpleNamespace(chat=forum_chat, message_thread_id=1),
        )
    )
    topic_ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=-1009989,
            is_group_chat=True,
            message=SimpleNamespace(chat=forum_chat, message_thread_id=55),
        )
    )
    await manage_scheduled_tasks(
        general_ctx,  # type: ignore[arg-type]
        operation="create",
        mode="agent",
        title="综合话题日报",
        prompt="总结群聊",
        schedule_type="once",
        run_at=future_iso,
    )
    await manage_scheduled_tasks(
        topic_ctx,  # type: ignore[arg-type]
        operation="create",
        mode="agent",
        title="专属话题日报",
        prompt="总结群聊",
        schedule_type="once",
        run_at=future_iso,
    )
    forum_tasks = await agent_schedule.list_scheduled_tasks(1001, chat_id=-1009989)
    assert [t.thread_id for t in forum_tasks] == [None, 55]

    # _build_trigger_message drops stale thread_id in non-forum chats and keeps
    # custom topic thread_id (> 1) in forum chats.
    sent_kwargs: list[dict[str, object]] = []

    class _SendClient:
        async def send_message(self, _cid: int, _text: str, **kwargs):
            sent_kwargs.append(dict(kwargs))
            return SimpleNamespace(id=70010)

    user = pyrogram.types.User(id=1001, first_name="Alice")
    trigger_sg = scheduler._build_trigger_message(
        client=_SendClient(),  # type: ignore[arg-type]
        chat=supergroup_chat,
        user=user,
        text="trigger",
        thread_id=61238,
    )
    assert trigger_sg.message_thread_id is None
    await trigger_sg.reply_text("群晚报", message_thread_id=61238)
    assert sent_kwargs[-1] == {}

    trigger_forum = scheduler._build_trigger_message(
        client=_SendClient(),  # type: ignore[arg-type]
        chat=forum_chat,
        user=user,
        text="trigger",
        thread_id=55,
    )
    assert trigger_forum.message_thread_id == 55
    await trigger_forum.reply_text("话题晚报")
    assert sent_kwargs[-1] == {"message_thread_id": 55}
