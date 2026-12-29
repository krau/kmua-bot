"""Tests for group memory cooldown bypass, hourly cap, sliding window, and idle flush."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.usage import RunUsage

from kmua import common
from kmua.config import app_config
from kmua.plugins.agent import memory, quota, runner
from kmua.plugins.agent.decision import (
    DecisionHTTPError,
    MemoryGateDecision,
)
from kmua.plugins.agent.decision import gates as decision_gates


def _make_group_msgs(chat_id: int, count: int, prefix: str = "msg") -> list[memory.GroupMessage]:
    now = datetime.now(UTC)
    return [
        memory.GroupMessage(
            chat_id=chat_id,
            message_id=i + 1,
            text=f"{prefix} #{i}",
            sender_name="Alice",
            sender_id=1001,
            date=now,
        )
        for i in range(count)
    ]


class _FakePowerMemory:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    async def add(self, text: str, *, infer: bool = True, chat_id: int) -> Any:
        self.calls.append((chat_id, text))
        return SimpleNamespace(
            results=[{"event": "ADD"}],
            usage=RunUsage(requests=1, input_tokens=500, output_tokens=80),
        )


def _reset_chat_state(chat_id: int) -> None:
    memory._cancel_group_idle_timer(chat_id)
    memory._group_messages_buf.pop(chat_id, None)
    memory._group_hourly_runs.pop(chat_id, None)
    memory._group_memory_inflight_chats.discard(chat_id)
    memory._group_quota_backoff_until.pop(chat_id, None)


@pytest.mark.asyncio
async def test_cooldown_bypass_runs_on_high_confidence_and_skips_low_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -100700001
    _reset_chat_state(chat_id)
    await runner.set_chat_model_override(chat_id, None, "decision")

    pm = _FakePowerMemory()
    monkeypatch.setattr(memory, "_get_powermemory", lambda: pm)
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_group_memory", True)
    monkeypatch.setattr(app_config, "agent_decision_model", "liquid/d1.3")
    monkeypatch.setattr(app_config, "agent_decision_memory_gate", True)
    monkeypatch.setattr(app_config, "agent_decision_memory_threshold", 0.5)
    monkeypatch.setattr(app_config, "agent_decision_memory_cooldown_bypass_threshold", 0.8)
    monkeypatch.setattr(app_config, "agent_group_memory_cooldown_seconds", 1800)
    monkeypatch.setattr(app_config, "agent_group_memory_max_updates_per_hour", 3)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    async def _can_start(_s: quota.Subject) -> bool:
        return True

    async def _settle(_s: quota.Subject, _u: RunUsage) -> None:
        return None

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)

    cooldown_key = memory.state.group_memory_update_key(chat_id)
    await common.memttlcache.set(cooldown_key, True, ttl=1800)

    # 1) Inside cooldown, medium probability (0.65 < 0.80 bypass threshold) -> skipped, 0 LLM calls
    seen_thresholds: list[float] = []

    async def _medium_worthiness(**kwargs: Any) -> MemoryGateDecision:
        th = kwargs["threshold"]
        seen_thresholds.append(th)
        prob = 0.65
        return MemoryGateDecision(
            worthy=prob >= th,
            reason=f"prob={prob} th={th}",
            probability=prob,
            confidence=prob,
            model="d1.3",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=100),
            latency_ms=20,
        )

    monkeypatch.setattr(decision_gates, "check_memory_worthiness", _medium_worthiness)
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 100, "chatter")

    spawned: list[asyncio.Task[Any]] = []
    orig_spawn = common.spawn

    def _capture_spawn(coro: Any, *, name: str | None = None) -> asyncio.Task[Any]:
        t = orig_spawn(coro, name=name)
        spawned.append(t)
        return t

    monkeypatch.setattr(common, "spawn", _capture_spawn)

    dispatched = await memory._dispatch_group_memory_batch(chat_id, trigger="batch")
    assert dispatched is True
    await asyncio.gather(*spawned)
    spawned.clear()

    assert seen_thresholds == [0.8]
    assert pm.calls == []
    assert memory._group_messages_buf.get(chat_id) == []

    # 2) Inside cooldown, high probability (0.91 >= 0.80) -> bypasses cooldown and extracts!
    async def _high_worthiness(**kwargs: Any) -> MemoryGateDecision:
        th = kwargs["threshold"]
        seen_thresholds.append(th)
        prob = 0.91
        return MemoryGateDecision(
            worthy=prob >= th,
            reason=f"prob={prob} th={th}",
            probability=prob,
            confidence=prob,
            model="d1.3",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=120),
            latency_ms=25,
        )

    monkeypatch.setattr(decision_gates, "check_memory_worthiness", _high_worthiness)
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 100, "major news")

    dispatched = await memory._dispatch_group_memory_batch(chat_id, trigger="batch")
    assert dispatched is True
    await asyncio.gather(*spawned)

    assert seen_thresholds == [0.8, 0.8]
    assert len(pm.calls) >= 1
    assert any("major news" in text for _, text in pm.calls)
    assert len(memory._group_hourly_runs.get(chat_id, ())) == 1


@pytest.mark.asyncio
async def test_cooldown_bypass_fails_closed_on_decision_error_and_unconfigured_keeps_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -100700002
    _reset_chat_state(chat_id)
    await runner.set_chat_model_override(chat_id, None, "decision")

    pm = _FakePowerMemory()
    monkeypatch.setattr(memory, "_get_powermemory", lambda: pm)
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_group_memory", True)
    monkeypatch.setattr(app_config, "agent_decision_memory_gate", True)
    monkeypatch.setattr(app_config, "agent_decision_memory_cooldown_bypass_threshold", 0.8)
    monkeypatch.setattr(app_config, "agent_group_memory_max_updates_per_hour", 3)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    async def _can_start(_s: quota.Subject) -> bool:
        return True

    monkeypatch.setattr(quota, "can_start", _can_start)
    cooldown_key = memory.state.group_memory_update_key(chat_id)
    await common.memttlcache.set(cooldown_key, True, ttl=1800)

    # A) Unconfigured decision model during cooldown: does NOT dispatch and preserves
    #    the latest 100 messages in a sliding window instead of clearing them.
    monkeypatch.setattr(app_config, "agent_decision_model", None)
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 120, "kept")

    dispatched = await memory._dispatch_group_memory_batch(chat_id, trigger="batch")
    assert dispatched is False
    assert len(memory._group_messages_buf[chat_id]) == 100
    assert memory._group_messages_buf[chat_id][-1].text == "kept #119"
    assert pm.calls == []

    # B) Configured decision model errors during cooldown bypass -> fail-closed (no LLM call)
    monkeypatch.setattr(app_config, "agent_decision_model", "liquid/d1.3")

    async def _boom(**kwargs: Any) -> Any:
        raise DecisionHTTPError("upstream 503", status_code=503)

    monkeypatch.setattr(decision_gates, "check_memory_worthiness", _boom)

    spawned: list[asyncio.Task[Any]] = []
    orig_spawn = common.spawn
    monkeypatch.setattr(
        common,
        "spawn",
        lambda coro, *, name=None: (t := orig_spawn(coro, name=name), spawned.append(t))[0],
    )

    dispatched = await memory._dispatch_group_memory_batch(chat_id, trigger="batch")
    assert dispatched is True
    await asyncio.gather(*spawned)
    assert pm.calls == []


@pytest.mark.asyncio
async def test_hourly_cap_and_low_activity_idle_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -100700003
    _reset_chat_state(chat_id)
    await runner.set_chat_model_override(chat_id, None, "decision")

    pm = _FakePowerMemory()
    monkeypatch.setattr(memory, "_get_powermemory", lambda: pm)
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_group_memory", True)
    monkeypatch.setattr(app_config, "agent_decision_model", None)
    monkeypatch.setattr(app_config, "agent_group_memory_max_updates_per_hour", 2)
    monkeypatch.setattr(app_config, "agent_group_memory_idle_min_messages", 25)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    async def _can_start(_s: quota.Subject) -> bool:
        return True

    async def _settle(_s: quota.Subject, _u: RunUsage) -> None:
        return None

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)

    cooldown_key = memory.state.group_memory_update_key(chat_id)
    await common.memttlcache.delete(cooldown_key)

    # Idle flush with < 25 messages -> skipped
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 10, "small")
    assert await memory._dispatch_group_memory_batch(chat_id, trigger="idle") is False

    # Idle flush with 30 messages -> dispatches and extracts!
    spawned: list[asyncio.Task[Any]] = []
    orig_spawn = common.spawn
    monkeypatch.setattr(
        common,
        "spawn",
        lambda coro, *, name=None: (t := orig_spawn(coro, name=name), spawned.append(t))[0],
    )
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 30, "useful")
    assert await memory._dispatch_group_memory_batch(chat_id, trigger="idle") is True
    await asyncio.gather(*spawned)
    assert len(pm.calls) == 1

    # Hourly cap reached (2 runs recorded) -> blocks further extraction & keeps sliding window
    await common.memttlcache.delete(cooldown_key)
    memory._record_group_memory_run(chat_id)  # now 2/2 in the last hour
    memory._group_messages_buf[chat_id] = _make_group_msgs(chat_id, 110, "capped")
    assert await memory._dispatch_group_memory_batch(chat_id, trigger="batch") is False
    assert len(memory._group_messages_buf[chat_id]) == 100
    assert len(pm.calls) == 1
