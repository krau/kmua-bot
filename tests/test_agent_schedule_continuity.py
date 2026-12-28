from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pyrogram
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua.config import app_config
from kmua.database import agent_schedule
from kmua.database.agent_schedule import AgentScheduledTask
from kmua.database.models import Base
from kmua.plugins.agent import prompt as prompt_module
from kmua.plugins.agent import quota, runner, scheduler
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


async def _async_true() -> bool:
    return True


def test_alembic_last_output_migration_upgrade_and_downgrade() -> None:
    base_path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "a9b0c1d2e3f4_add_agent_scheduled_tasks.py"
    )
    add_path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "e8f9a0b1c2d3_add_scheduled_task_last_output.py"
    )
    base_spec = importlib.util.spec_from_file_location("sched_base_mig", base_path)
    add_spec = importlib.util.spec_from_file_location("sched_output_mig", add_path)
    assert base_spec and base_spec.loader and add_spec and add_spec.loader
    base_mig = importlib.util.module_from_spec(base_spec)
    add_mig = importlib.util.module_from_spec(add_spec)
    base_spec.loader.exec_module(base_mig)
    add_spec.loader.exec_module(add_mig)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            base_mig.upgrade()
            add_mig.upgrade()
        cols = {
            c["name"]
            for c in sa.inspect(conn).get_columns(AgentScheduledTask.__tablename__)
        }
        assert "last_output" in cols
        assert "last_output_at" in cols

        with Operations.context(MigrationContext.configure(conn)):
            add_mig.downgrade()
        cols_after = {
            c["name"]
            for c in sa.inspect(conn).get_columns(AgentScheduledTask.__tablename__)
        }
        assert "last_output" not in cols_after
        assert "last_output_at" not in cols_after


def test_collect_delivered_output_handles_direct_and_tg_sends() -> None:
    messages = [
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="tg",
                    args={
                        "method": "sendMessage",
                        "params": {"text": "早报来了～"},
                    },
                    tool_call_id="c1",
                ),
                ToolCallPart(
                    tool_name="tg",
                    args={
                        "method": "sendMessage",
                        "params": {"text": "失败的消息"},
                    },
                    tool_call_id="c2",
                ),
                ToolCallPart(
                    tool_name="tg",
                    args={
                        "method": "sendMessage",
                        "params": {"text": "天气：武汉晴 -1~10°，舞阳晴 -4~8°"},
                    },
                    tool_call_id="c3",
                ),
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="tg",
                    content="sendMessage sent (message_id=924223).",
                    tool_call_id="c1",
                ),
                ToolReturnPart(
                    tool_name="tg",
                    content="Error: sendMessage failed: BadRequest",
                    tool_call_id="c2",
                ),
                ToolReturnPart(
                    tool_name="tg",
                    content="sendMessage sent (message_id=924228).",
                    tool_call_id="c3",
                ),
            ]
        ),
        ModelResponse(parts=[TextPart(content="补充一句")]),
    ]

    collected = runner._collect_delivered_output(["补充一句"], messages)
    assert collected == "早报来了～\n\n天气：武汉晴 -1~10°，舞阳晴 -4~8°\n\n补充一句"
    assert runner._collect_delivered_output([], []) == ""


async def test_cron_task_persists_last_output_and_injects_next_run(
    schedule_db, monkeypatch
) -> None:
    day1 = datetime(2026, 12, 26, 23, 0, tzinfo=UTC)  # 2026-12-27 07:00 CST
    day2 = datetime(2026, 12, 27, 23, 0, tzinfo=UTC)  # 2026-12-28 07:00 CST
    day3 = datetime(2026, 12, 28, 23, 0, tzinfo=UTC)  # 2026-12-29 07:00 CST

    task = await agent_schedule.create_scheduled_task(
        user_id=1001,
        chat_id=-100515151,
        is_group=True,
        title="群早报",
        prompt="总结昨晚群聊并播报群友城市天气",
        schedule_type=agent_schedule.SCHEDULE_TYPE_CRON,
        cron_expr="0 7 * * *",
        timezone="Asia/Shanghai",
        next_run_at=day1,
    )

    seen_trigger_texts: list[str] = []
    run_outputs: list[str | None] = [
        "早报来了～\n天气：武汉晴 -1~10°，舞阳晴 -4~8°",
        None,  # Silent EndTurn run must NOT wipe previous output.
        "HEAD " + ("A" * 2500) + " TAIL_WEATHER: 武汉 舞阳",
    ]

    async def fake_run_agent(**kwargs) -> str | None:
        seen_trigger_texts.append(kwargs["message"].text)
        return run_outputs.pop(0)

    class _FakeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.SUPERGROUP, title="测试群"
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    async def fake_get_input_prompt(_client, msg, **_kw):
        return ([msg.text], False, {})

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
    monkeypatch.setattr(prompt_module, "get_input_prompt", fake_get_input_prompt)
    monkeypatch.setattr(scheduler, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_true())

    # Day 1: no <previous_output> yet; delivered output is persisted.
    await scheduler.execute_scheduled_task(task, now=day1)
    assert "<previous_output>" not in seen_trigger_texts[0]
    after_day1 = await agent_schedule.get_scheduled_task(task.id)
    assert after_day1 is not None
    assert after_day1.last_output == "早报来了～\n天气：武汉晴 -1~10°，舞阳晴 -4~8°"
    assert after_day1.last_output_at is not None

    # Day 2: prompt carries Day 1 output; silent EndTurn preserves Day 1 output.
    await scheduler.execute_scheduled_task(after_day1, now=day2)
    assert "<previous_output>" in seen_trigger_texts[1]
    assert "武汉晴 -1~10°，舞阳晴 -4~8°" in seen_trigger_texts[1]
    assert "2026-12-27 07:00 CST" in seen_trigger_texts[1]
    after_day2 = await agent_schedule.get_scheduled_task(task.id)
    assert after_day2 is not None
    assert after_day2.last_output == after_day1.last_output
    assert after_day2.last_output_at == after_day1.last_output_at

    # Day 3: oversized output is truncated while keeping both head and tail.
    await scheduler.execute_scheduled_task(after_day2, now=day3)
    after_day3 = await agent_schedule.get_scheduled_task(task.id)
    assert after_day3 is not None and after_day3.last_output is not None
    assert len(after_day3.last_output) <= agent_schedule.MAX_LAST_OUTPUT_CHARS
    assert after_day3.last_output.startswith("HEAD ")
    assert "TAIL_WEATHER: 武汉 舞阳" in after_day3.last_output


async def test_schedule_list_exposes_prompt_for_non_blind_updates(
    schedule_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "agent_schedule_allow_groups", True)
    ctx = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=-100515151,
            is_group_chat=True,
            is_proactive_run=False,
            message=SimpleNamespace(
                chat=pyrogram.types.Chat(
                    id=-100515151,
                    type=pyrogram.enums.ChatType.SUPERGROUP,
                    title="测试群",
                ),
                message_thread_id=None,
            ),
        )
    )

    original_prompt = "1. 总结昨晚群聊\n2. 播报武汉和舞阳的天气"
    created = await manage_scheduled_tasks(
        ctx,  # type: ignore[arg-type]
        operation="create",
        mode="agent",
        title="群早报",
        prompt=original_prompt,
        schedule_type="cron",
        cron_expr="0 7 * * *",
    )
    assert created.startswith("Created scheduled task:")
    assert "prompt:" not in created

    listed = await manage_scheduled_tasks(ctx, operation="list")  # type: ignore[arg-type]
    assert "群早报" in listed
    assert "prompt:" in listed
    assert "1. 总结昨晚群聊" in listed
    assert "2. 播报武汉和舞阳的天气" in listed
