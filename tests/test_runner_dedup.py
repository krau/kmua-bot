"""Unit tests for runner output suppression (duplicate replies and background leaks)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from kmua.config import app_config
from kmua.plugins.agent import cache_ttl, quota, runner, trace
from kmua.plugins.agent.datatype import EndTurn
from kmua.plugins.agent.runner import (
    _collect_current_chat_sent_texts,
    _is_duplicate_final_output,
)


def _make_tg_exchange(
    *,
    call_id: str,
    text: str,
    target_chat_id: int | None = None,
    tool_return: str = "sendMessage sent (message_id=123).",
    direct_text: str | None = None,
) -> list[ModelResponse | ModelRequest]:
    params: dict[str, object] = {"text": text}
    if target_chat_id is not None:
        params["chat_id"] = target_chat_id
    resp_parts: list[TextPart | ToolCallPart] = []
    if direct_text is not None:
        resp_parts.append(TextPart(content=direct_text))
    resp_parts.append(
        ToolCallPart(
            tool_name="tg",
            args={"method": "sendMessage", "params": params},
            tool_call_id=call_id,
        )
    )
    return [
        ModelResponse(parts=resp_parts),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="tg",
                    content=tool_return,
                    tool_call_id=call_id,
                )
            ]
        ),
    ]


def test_duplicate_punctuation_variant_after_tg_send_message_is_suppressed() -> None:
    msgs = _make_tg_exchange(
        call_id="c1",
        direct_text="好吧好吧",
        text="那你先示范一下 我跟着学",
    )
    delivered = _collect_current_chat_sent_texts(
        ["好吧好吧"], msgs, current_chat_id=-1001
    )
    assert delivered == ["好吧好吧", "那你先示范一下 我跟着学"]
    # Final output repeats the tg.sendMessage bubble with an extra comma.
    assert _is_duplicate_final_output("那你先示范一下，我跟着学", delivered) is True


def test_duplicate_combined_recap_of_text_and_tg_tool_is_suppressed() -> None:
    msgs = _make_tg_exchange(
        call_id="c2",
        direct_text="这也太突然啦",
        text="先溜去忙一会儿了",
    )
    delivered = _collect_current_chat_sent_texts(
        ["这也太突然啦"], msgs, current_chat_id=-1001
    )
    # Final output combines both earlier bubbles verbatim.
    assert (
        _is_duplicate_final_output("这也太突然啦\n\n先溜去忙一会儿了", delivered)
        is True
    )


def test_genuinely_new_final_output_and_cross_chat_tg_are_not_suppressed() -> None:
    msgs = _make_tg_exchange(
        call_id="c3",
        direct_text="第一句",
        text="第二句",
    )
    delivered = _collect_current_chat_sent_texts(["第一句"], msgs, current_chat_id=-1001)
    assert _is_duplicate_final_output("顺便明天记得带伞", delivered) is False
    assert _is_duplicate_final_output("第一句\n对了明天记得带伞", delivered) is False

    # Message sent via tg to a different chat must not suppress the current chat reply.
    other_chat_msgs = _make_tg_exchange(
        call_id="c4",
        text="已经通知那边啦",
        target_chat_id=-100999,
    )
    other_delivered = _collect_current_chat_sent_texts(
        [], other_chat_msgs, current_chat_id=-1001
    )
    assert other_delivered == []
    assert _is_duplicate_final_output("已经通知那边啦", other_delivered) is False

    # Failed tg.sendMessage must not count as delivered.
    failed_msgs = _make_tg_exchange(
        call_id="c5",
        text="没发出去的话",
        tool_return="Error: sendMessage failed",
    )
    failed_delivered = _collect_current_chat_sent_texts(
        [], failed_msgs, current_chat_id=-1001
    )
    assert failed_delivered == []
    assert _is_duplicate_final_output("没发出去的话", failed_delivered) is False


async def _run_with_two_step_model(
    monkeypatch: pytest.MonkeyPatch,
    *,
    deps: Any,
    second_turn: ModelResponse | None = None,
    end_turn: bool = False,
) -> tuple[list[str], str | None]:
    sent: list[str] = []

    async def fake_override(chat_id: int, role: str) -> str | None:
        return None

    async def fake_reply_output(
        client: Any,
        message: Any,
        text: str,
        **kwargs: Any,
    ) -> bool:
        sent.append(text)
        return True

    async def fake_record_usage(subject: Any, usage: Any) -> None:
        return None

    monkeypatch.setattr(app_config, "agent_streaming", False)
    monkeypatch.setattr(runner, "is_chat_allowed", lambda chat_id: True)
    monkeypatch.setattr(runner, "get_chat_model_override", fake_override)
    monkeypatch.setattr(runner, "reply_output", fake_reply_output)
    monkeypatch.setattr(quota, "record_usage_only", fake_record_usage)
    monkeypatch.setattr(trace, "mark_trace", lambda *a, **kw: None)
    monkeypatch.setattr(cache_ttl, "record_turn_observation", lambda *a, **kw: None)

    calls = 0

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[
                    TextPart(content="我先翻一下昨天的记录。"),
                    ToolCallPart(tool_name="lookup_logs", args={}),
                ]
            )
        if end_turn:
            tool_name = info.output_tools[0].name
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=tool_name,
                        args={"reason": "nothing useful to send"},
                    )
                ]
            )
        assert second_turn is not None
        return second_turn

    model = FunctionModel(model_fn)
    agi: Agent[Any, str | EndTurn] = Agent(model=model, output_type=str | EndTurn)

    @agi.tool_plain
    def lookup_logs() -> str:
        return "log summary"

    fake_message: Any = SimpleNamespace(
        chat=SimpleNamespace(id=-1001, type=None, title="test"),
        from_user=SimpleNamespace(id=1001, is_bot=False),
        message_thread_id=None,
    )
    subject = quota.Subject(user_id=1001, chat_id=-1001, in_group=True)
    result = await runner._run_agent_impl(
        agi=agi,
        client=SimpleNamespace(),  # type: ignore[arg-type]
        message=fake_message,
        user_id=1001,
        chat_id=-1001,
        user_prompt=["执行任务"],
        history=[],
        deps=deps,
        multimodal_model=model,
        model=model,
        lang="zh",
        subject=subject,
        trace_kind="scheduled_task" if deps.is_scheduled_run else "chat",
        persist_history=False,
        show_typing=False,
        charge_quota=False,
    )
    return sent, result


@pytest.mark.asyncio
async def test_background_scheduled_run_suppresses_intermediate_narration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = SimpleNamespace(
        is_scheduled_run=True,
        is_proactive_run=False,
        is_companion_run=False,
        multimodal_model=None,
        history=[],
    )
    sent, delivered = await _run_with_two_step_model(
        monkeypatch,
        deps=deps,
        second_turn=ModelResponse(parts=[TextPart(content="今日群早报完成。")]),
    )
    assert sent == ["今日群早报完成。"]
    assert delivered == "今日群早报完成。"


@pytest.mark.asyncio
async def test_background_companion_end_turn_leaks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = SimpleNamespace(
        is_scheduled_run=False,
        is_proactive_run=True,
        is_companion_run=True,
        multimodal_model=None,
        history=[],
    )
    sent, delivered = await _run_with_two_step_model(
        monkeypatch,
        deps=deps,
        end_turn=True,
    )
    assert sent == []
    assert delivered is None


@pytest.mark.asyncio
async def test_foreground_chat_still_delivers_intermediate_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps = SimpleNamespace(
        is_scheduled_run=False,
        is_proactive_run=False,
        is_companion_run=False,
        multimodal_model=None,
        history=[],
    )
    sent, delivered = await _run_with_two_step_model(
        monkeypatch,
        deps=deps,
        second_turn=ModelResponse(parts=[TextPart(content="查好啦，结果在这里。")]),
    )
    assert sent == ["我先翻一下昨天的记录。", "查好啦，结果在这里。"]
    assert delivered == "我先翻一下昨天的记录。\n\n查好啦，结果在这里。"

