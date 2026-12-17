"""Compaction summary model-request contracts."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic_ai import CallToolsNode
from pydantic_ai.messages import (
    CompactionPart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_graph import End

from kmua.config import app_config
from kmua.plugins.agent.history import InPlaceSummarizingCompaction, compact_history


class _FakeRun:
    def __init__(self, nodes: list[object], output: str = "summary") -> None:
        self._nodes = nodes
        self.result = SimpleNamespace(output=output)
        self.usage = RunUsage()

    async def __aiter__(self):
        for node in self._nodes:
            yield node


class _FakeAgent:
    def __init__(self, run: _FakeRun) -> None:
        self.run = run
        self.kwargs: dict[str, object] = {}

    @asynccontextmanager
    async def iter(self, **kwargs):
        self.kwargs = kwargs
        yield self.run


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        usage=RunUsage(),
        deps=SimpleNamespace(instructions="SYS"),
        model=object(),
    )


async def test_summary_uses_gateway_compatible_tool_choice() -> None:
    fake_agent = _FakeAgent(_FakeRun([End(data=None)]))
    compaction = InPlaceSummarizingCompaction(agent=fake_agent)

    summary = await compaction._summarize([], _ctx())

    assert summary == "summary"
    assert fake_agent.kwargs["model_settings"] == {"tool_choice": "auto"}
    assert "Do not call any tools" in fake_agent.kwargs["user_prompt"]


async def test_summary_aborts_before_executing_a_tool_call() -> None:
    tool_call = ToolCallPart(
        tool_name="write",
        args={"path": "unexpected.txt", "content": "nope"},
        tool_call_id="call-1",
    )
    fake_agent = _FakeAgent(_FakeRun([CallToolsNode(ModelResponse(parts=[tool_call]))]))
    compaction = InPlaceSummarizingCompaction(agent=fake_agent)

    with pytest.raises(RuntimeError, match="refusing to execute"):
        await compaction._summarize([], _ctx())


async def test_handoff_summarizes_entire_prior_history_and_keeps_current_user_turn(
    monkeypatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_context_window_tokens", 100_000)
    monkeypatch.setattr(app_config, "agent_context_compress_ratio", 0.8)
    monkeypatch.setattr(app_config, "agent_compaction_summarize", True)

    fake_agent = _FakeAgent(_FakeRun([End(data=None)], output="## Goal\nContinue task"))
    history = [
        ModelRequest(parts=[UserPromptPart(content="earlier request")]),
        ModelResponse(
            parts=[TextPart(content="earlier answer")],
            usage=RequestUsage(input_tokens=120_000, output_tokens=500),
        ),
        ModelRequest(parts=[UserPromptPart(content="newest user question")]),
    ]

    compacted = await compact_history(
        history, model=object(), deps=SimpleNamespace(instructions="SYS"), agent=fake_agent  # type: ignore[arg-type]
    )

    # Prior history was passed verbatim to the main agent for a cache-hitting handoff.
    assert fake_agent.kwargs["message_history"] == history[:-1]
    assert len(compacted) == 2
    assert isinstance(compacted[0], ModelRequest)
    assert isinstance(compacted[0].parts[0], CompactionPart)
    assert compacted[0].parts[0].content == "## Goal\nContinue task"
    assert compacted[1] == history[-1]


async def test_handoff_mid_tool_loop_summarizes_closed_prefix(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_context_window_tokens", 10_000)
    monkeypatch.setattr(app_config, "agent_context_compress_ratio", 0.8)
    monkeypatch.setattr(app_config, "agent_compaction_summarize", True)

    fake_agent = _FakeAgent(_FakeRun([End(data=None)], output="## Progress\nFetched data"))
    history = [
        ModelRequest(parts=[UserPromptPart(content="fetch page")]),
        ModelResponse(
            parts=[ToolCallPart(tool_name="read", args={"path": "x"}, tool_call_id="c1")],
            usage=RequestUsage(input_tokens=12_000, output_tokens=100),
        ),
        ModelRequest(
            parts=[ToolReturnPart(tool_name="read", content="huge output", tool_call_id="c1")]
        ),
    ]

    compacted = await compact_history(
        history, model=object(), deps=SimpleNamespace(instructions="SYS"), agent=fake_agent  # type: ignore[arg-type]
    )

    assert fake_agent.kwargs["message_history"] == history
    assert len(compacted) == 1
    assert isinstance(compacted[0], ModelRequest)
    assert isinstance(compacted[0].parts[0], CompactionPart)


async def test_handoff_preserves_deferred_tool_call_tail(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_context_window_tokens", 10_000)
    monkeypatch.setattr(app_config, "agent_context_compress_ratio", 0.8)
    monkeypatch.setattr(app_config, "agent_compaction_summarize", True)

    fake_agent = _FakeAgent(_FakeRun([End(data=None)], output="## Goal\nPending ask"))
    deferred = ModelResponse(
        parts=[ToolCallPart(tool_name="ask_user", args={"q": "?"}, tool_call_id="ask-1")]
    )
    history = [
        ModelRequest(parts=[UserPromptPart(content="start")]),
        ModelResponse(
            parts=[TextPart(content="ok")],
            usage=RequestUsage(input_tokens=15_000, output_tokens=50),
        ),
        deferred,
    ]

    compacted = await compact_history(
        history, model=object(), deps=SimpleNamespace(instructions="SYS"), agent=fake_agent  # type: ignore[arg-type]
    )

    assert fake_agent.kwargs["message_history"] == history[:2]
    assert len(compacted) == 2
    assert isinstance(compacted[0], ModelRequest)
    assert isinstance(compacted[0].parts[0], CompactionPart)
    assert compacted[1] == deferred


async def test_handoff_skips_when_under_threshold(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_context_window_tokens", 100_000)
    monkeypatch.setattr(app_config, "agent_context_compress_ratio", 0.8)
    monkeypatch.setattr(app_config, "agent_compaction_summarize", True)

    fake_agent = _FakeAgent(_FakeRun([End(data=None)], output="should not run"))
    history = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(
            parts=[TextPart(content="hello")],
            usage=RequestUsage(input_tokens=500, output_tokens=50),
        ),
        ModelRequest(parts=[UserPromptPart(content="next")]),
    ]

    compacted = await compact_history(
        history, model=object(), deps=SimpleNamespace(instructions="SYS"), agent=fake_agent  # type: ignore[arg-type]
    )

    assert compacted == history
    assert fake_agent.kwargs == {}
