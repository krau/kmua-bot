"""Tests for detached background task tracing and closed-parent race protection."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from kmua.config import app_config
from kmua.plugins.agent import trace


@pytest.mark.asyncio
async def test_spawned_task_after_parent_closes_flushes_as_independent_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task spawned inside a parent trace (e.g. proactive) must still flush after parent ends."""
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)

    flushed: list[tuple[str, str | None]] = []

    async def _fake_write_root(session: trace.TraceSession) -> None:
        flushed.append((session.kind, session.output_text))

    monkeypatch.setattr(trace, "_write_root", _fake_write_root)

    parent = await trace.start_trace("chat", chat_id=100, user_id=1)
    assert parent is not None

    parent_closed = asyncio.Event()
    child_flush_holder: list[asyncio.Task[Any] | None] = []

    async def _background_task() -> None:
        await parent_closed.wait()
        # Even without detached_trace(), start_trace ignores the closed parent.
        child = await trace.start_trace("proactive", chat_id=100, user_id=1)
        assert child is not None
        assert child.parent is None
        trace.mark_trace(child, output="hi again")
        child_flush_holder.append(trace.finish_trace(child))

    bg = asyncio.create_task(_background_task())
    await asyncio.sleep(0)

    trace.mark_trace(parent, output="parent reply")
    parent_flush = trace.finish_trace(parent)
    assert parent_flush is not None
    await parent_flush
    parent_closed.set()

    await bg
    assert child_flush_holder and child_flush_holder[0] is not None
    await child_flush_holder[0]

    assert flushed == [("chat", "parent reply"), ("proactive", "hi again")]


@pytest.mark.asyncio
async def test_child_started_before_parent_closes_still_flushes_if_parent_exits_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an async child starts while parent is open but parent finishes first, child flushes solo."""
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)

    flushed: list[tuple[str, int]] = []

    async def _fake_write_root(session: trace.TraceSession) -> None:
        flushed.append((session.kind, len(session.children)))

    monkeypatch.setattr(trace, "_write_root", _fake_write_root)

    parent = await trace.start_trace("chat", chat_id=200, user_id=2)
    assert parent is not None

    child_started = asyncio.Event()
    parent_done = asyncio.Event()
    child_flush_holder: list[asyncio.Task[Any] | None] = []

    async def _racing_child() -> None:
        child = await trace.start_trace("decision_gate", chat_id=200, user_id=2)
        assert child is not None
        child_started.set()
        await parent_done.wait()
        trace.mark_trace(child, output="gate=dialogue_affection")
        child_flush_holder.append(trace.finish_trace(child))

    task = asyncio.create_task(_racing_child())
    await child_started.wait()

    trace.mark_trace(parent, output="done")
    p_flush = trace.finish_trace(parent)
    assert p_flush is not None
    await p_flush
    parent_done.set()

    await task
    assert child_flush_holder and child_flush_holder[0] is not None
    await child_flush_holder[0]

    assert ("decision_gate", 0) in flushed


@pytest.mark.asyncio
async def test_detached_trace_context_isolates_background_task_from_live_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """detached_trace() prevents a background run from attaching to a still-open parent."""
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)

    flushed: list[str] = []

    async def _fake_write_root(session: trace.TraceSession) -> None:
        flushed.append(session.kind)

    monkeypatch.setattr(trace, "_write_root", _fake_write_root)

    parent = await trace.start_trace("chat", chat_id=300, user_id=3)
    assert parent is not None

    with trace.detached_trace():
        assert trace.current_session() is None
        child = await trace.start_trace("memory", chat_id=300, user_id=3)
        assert child is not None
        assert child.parent is None
        trace.mark_trace(child, output="updated")
        c_flush = trace.finish_trace(child)
        assert c_flush is not None
        await c_flush

    assert trace.current_session() is parent
    assert parent.children == []
    trace.mark_trace(parent, output="chat done")
    p_flush = trace.finish_trace(parent)
    assert p_flush is not None
    await p_flush

    assert flushed == ["memory", "chat"]
