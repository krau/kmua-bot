"""Unit tests for duplicate final-output suppression after tool/text replies."""

from __future__ import annotations

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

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
