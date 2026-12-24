"""Compaction summary model-request contracts."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic_ai import CallToolsNode
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.compaction import ClampOversizedMessages
from pydantic_ai_harness.compaction._shared import estimate_context_tokens
from pydantic_graph import End

from kmua.common.memory_store import memstore, memttlcache
from kmua.config import app_config
from kmua.plugins.agent import quota, runner, safety, state
from kmua.plugins.agent.history import (
    InPlaceSummarizingCompaction,
    compact_history,
    prune_cold_history,
)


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


def test_clamp_max_part_tokens_is_fixed_and_decoupled_from_window(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_clamp_max_part_tokens", 12_000)
    monkeypatch.setattr(app_config, "agent_context_window_tokens", 512_000)
    assert safety._clamp_max_part_tokens() == 12_000

    monkeypatch.setattr(app_config, "agent_context_window_tokens", 1_000_000)
    assert safety._clamp_max_part_tokens() == 12_000

    monkeypatch.setattr(app_config, "agent_context_window_tokens", 0)
    assert safety._clamp_max_part_tokens() == 12_000

    caps = safety.build_agent_capabilities(lambda ctx, msgs: msgs)
    clamp_caps = [c for c in caps if isinstance(c, ClampOversizedMessages)]
    assert len(clamp_caps) == 1
    assert clamp_caps[0].max_part_tokens == 12_000


def test_prune_cold_history_keeps_warm_conversation_untouched() -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    recent = now - timedelta(minutes=30)
    history = [
        ModelRequest(parts=[UserPromptPart(content="a" * 40_000, timestamp=recent)]),
        ModelResponse(
            parts=[TextPart(content="ok")],
            usage=RequestUsage(input_tokens=150_000, output_tokens=500),
            timestamp=recent,
        ),
    ]

    pruned, changed = prune_cold_history(
        history, now=now, idle_seconds=7200, max_tokens=16_000
    )

    assert changed is False
    assert pruned == history


def test_prune_cold_history_strips_media_folds_tools_drops_old_turns_and_resets_usage() -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    stale = now - timedelta(hours=5)
    img = BinaryContent(data=b"fake-png-bytes", media_type="image/png")
    history = [
        ModelRequest(
            parts=[
                UserPromptPart(
                    content=["turn1 " + ("x" * 20_000), img], timestamp=stale
                )
            ]
        ),
        ModelResponse(
            parts=[
                ToolCallPart(tool_name="read", args={"path": "a"}, tool_call_id="c1")
            ],
            timestamp=stale,
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="read",
                    content="y" * 20_000,
                    tool_call_id="c1",
                    timestamp=stale,
                )
            ]
        ),
        ModelResponse(
            parts=[TextPart(content="turn1 answer")],
            usage=RequestUsage(input_tokens=120_000, output_tokens=500),
            timestamp=stale,
        ),
        ModelRequest(
            parts=[UserPromptPart(content="turn2 latest question", timestamp=stale)]
        ),
        ModelResponse(
            parts=[TextPart(content="turn2 latest answer")],
            usage=RequestUsage(input_tokens=150_000, output_tokens=400),
            timestamp=stale,
        ),
    ]

    pruned, changed = prune_cold_history(
        history, now=now, idle_seconds=7200, max_tokens=2_000
    )

    assert changed is True
    # Old turn dropped; a lightweight CompactionPart notice precedes the retained latest turn.
    assert isinstance(pruned[0], ModelRequest)
    assert isinstance(pruned[0].parts[0], CompactionPart)
    assert any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and p.content == "turn2 latest question"
            for p in m.parts
        )
        for m in pruned
    )
    # No lingering multimodal blobs or stale 150k usage anchors.
    assert estimate_context_tokens(pruned) < 2_000
    for msg in pruned:
        if isinstance(msg, ModelResponse):
            assert msg.usage == RequestUsage()


def test_prune_cold_history_preserves_unresolved_deferred_tool_call() -> None:
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    stale = now - timedelta(hours=6)
    deferred = ModelResponse(
        parts=[ToolCallPart(tool_name="ask_user", args={"q": "pick?"}, tool_call_id="ask-1")],
        usage=RequestUsage(input_tokens=80_000, output_tokens=100),
        timestamp=stale,
    )
    history = [
        ModelRequest(parts=[UserPromptPart(content="old " + ("z" * 20_000), timestamp=stale)]),
        ModelResponse(parts=[TextPart(content="old reply")], timestamp=stale),
        ModelRequest(parts=[UserPromptPart(content="start ask", timestamp=stale)]),
        deferred,
    ]

    pruned, changed = prune_cold_history(
        history, now=now, idle_seconds=7200, max_tokens=2_000
    )

    assert changed is True
    assert isinstance(pruned[-1], ModelResponse)
    assert any(
        isinstance(p, ToolCallPart) and p.tool_call_id == "ask-1"
        for p in pruned[-1].parts
    )


async def test_warm_compaction_triggers_on_exhaustion_and_respects_forget(
    monkeypatch,
) -> None:
    await memttlcache.cache.clear()
    memstore._data.clear()
    monkeypatch.setattr(app_config, "agent_exhausted_warm_compact_min_tokens", 20_000)
    monkeypatch.setattr(app_config, "agent_compaction_summarize", True)

    chat_id, user_id = 1001, 2002
    history = [
        ModelRequest(parts=[UserPromptPart(content="long discussion")]),
        ModelResponse(
            parts=[TextPart(content="detailed answer")],
            usage=RequestUsage(input_tokens=60_000, output_tokens=500),
        ),
    ]
    await memttlcache.set(state.history_key(chat_id, user_id), history, ttl=3600)
    sid = await state.conversation_session(chat_id, user_id)

    # 1. Quota NOT exhausted -> does not schedule warm compaction.
    async def _can_start_true(_subject):
        return True

    monkeypatch.setattr(quota, "can_start", _can_start_true)
    fake_agent = _FakeAgent(_FakeRun([End(data=None)], output="## Goal\nWarm summary"))
    task = await runner._maybe_schedule_warm_compaction(
        agi=fake_agent,  # type: ignore[arg-type]
        model=object(),
        deps=SimpleNamespace(instructions="SYS"),
        messages=history,
        chat_id=chat_id,
        user_id=user_id,
        subject=quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False),
    )
    assert task is None

    # 2. Quota exhausted -> summarizes in background and replaces cached history.
    async def _can_start_false(_subject):
        return False

    monkeypatch.setattr(quota, "can_start", _can_start_false)
    task = await runner._maybe_schedule_warm_compaction(
        agi=fake_agent,  # type: ignore[arg-type]
        model=object(),
        deps=SimpleNamespace(instructions="SYS"),
        messages=history,
        chat_id=chat_id,
        user_id=user_id,
        subject=quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False),
    )
    assert task is not None
    await task

    stored = await memttlcache.get(state.history_key(chat_id, user_id))
    assert len(stored) == 1
    assert isinstance(stored[0].parts[0], CompactionPart)
    assert stored[0].parts[0].content == "## Goal\nWarm summary"

    # 3. If /forget clears session mid-flight, writeback is skipped.
    await memttlcache.set(state.history_key(chat_id, user_id), history, ttl=3600)
    await memstore.set(state.session_key(chat_id, user_id), sid)
    await state.clear_conversation_session(chat_id, user_id)
    await memttlcache.delete(state.history_key(chat_id, user_id))

    await runner._warm_compact_after_exhaustion(
        agi=fake_agent,  # type: ignore[arg-type]
        model=object(),
        deps=SimpleNamespace(instructions="SYS"),
        messages=history,
        chat_id=chat_id,
        user_id=user_id,
        expected_session_id=sid,
    )
    assert await memttlcache.get(state.history_key(chat_id, user_id)) is None


async def test_notify_exhausted_attaches_clear_button_only_for_long_history(
    monkeypatch,
) -> None:
    await memttlcache.cache.clear()
    monkeypatch.setattr(app_config, "agent_cold_history_max_tokens", 16_000)

    replies: list[tuple[str, object]] = []

    class _FakeMsg:
        async def reply_text(self, text: str, reply_markup=None) -> None:
            replies.append((text, reply_markup))

    subject = quota.Subject(user_id=42, chat_id=42, in_group=False)
    qstate = quota.QuotaState(
        accounts=[
            quota.AccountState(
                scope=quota.SCOPE_USER,
                scope_id=42,
                requests_today=10,
                free_used_credits=300,
                free_limit_credits=300,
                billed_credits=300,
                credits=0,
                input_tokens_today=0,
                output_tokens_today=0,
                cache_read_tokens_today=0,
                cache_write_tokens_today=0,
            )
        ],
        exempt=False,
    )

    # Short / empty history -> no clear button.
    await quota.notify_exhausted(_FakeMsg(), subject, qstate, "zh-CN")  # type: ignore[arg-type]
    assert len(replies) == 1
    assert replies[0][1] is None

    # Long history -> attaches hint + agent_clear_history callback button.
    long_history = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(
            parts=[TextPart(content="hello")],
            usage=RequestUsage(input_tokens=50_000, output_tokens=200),
        ),
    ]
    await memttlcache.set(state.history_key(42, 42), long_history, ttl=3600)
    await quota.notify_exhausted(_FakeMsg(), subject, qstate, "zh-CN")  # type: ignore[arg-type]
    assert len(replies) == 2
    text, markup = replies[1]
    assert "/forget" in text
    assert markup is not None
    assert markup.inline_keyboard[0][0].callback_data == "agent_clear_history:42:42"
