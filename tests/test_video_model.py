from types import SimpleNamespace

from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_function_tool_call import (
    ChatCompletionMessageFunctionToolCall,
    Function,
)
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from kmua.plugins.agent.video_model import VideoCapableOpenAIChatModel


def test_process_response_forwards_openai_model_settings(monkeypatch) -> None:
    forwarded: dict[str, bool] = {}

    def process_response(
        self,
        response,
        *,
        include_raw_annotations: bool = False,
        include_unmapped_response_data: bool = False,
    ) -> ModelResponse:
        forwarded["include_raw_annotations"] = include_raw_annotations
        forwarded["include_unmapped_response_data"] = include_unmapped_response_data
        return ModelResponse(parts=[])

    monkeypatch.setattr(OpenAIChatModel, "_process_response", process_response)
    model = VideoCapableOpenAIChatModel(
        model_name="test-model",
        provider=OpenAIProvider(api_key="test"),
    )

    model._process_response(
        SimpleNamespace(usage=None),
        include_raw_annotations=True,
        include_unmapped_response_data=True,
    )

    assert forwarded == {
        "include_raw_annotations": True,
        "include_unmapped_response_data": True,
    }


def test_process_response_handles_empty_finish_reason_text() -> None:
    model = VideoCapableOpenAIChatModel(
        model_name="group/deepseek-v4.1-flash",
        provider=OpenAIProvider(api_key="test"),
    )
    completion = ChatCompletion.model_construct(
        id="chatcmpl-empty-finish",
        created=1766492567,
        model="group/deepseek-v4.1-flash",
        object="chat.completion",
        choices=[
            Choice.model_construct(
                finish_reason="",
                index=0,
                logprobs=None,
                message=ChatCompletionMessage.model_construct(
                    role="assistant",
                    content="hello world",
                ),
            )
        ],
    )

    result = model._process_response(completion)

    assert result.finish_reason == "stop"
    assert [p for p in result.parts if isinstance(p, TextPart)] == [
        TextPart(content="hello world")
    ]
    assert not (result.provider_details or {}).get("finish_reason")


def test_process_response_handles_empty_finish_reason_with_tool_calls() -> None:
    model = VideoCapableOpenAIChatModel(
        model_name="group/deepseek-v4.1-flash",
        provider=OpenAIProvider(api_key="test"),
    )
    completion = ChatCompletion.model_construct(
        id="chatcmpl-empty-finish-tool",
        created=1766492567,
        model="group/deepseek-v4.1-flash",
        object="chat.completion",
        choices=[
            Choice.model_construct(
                finish_reason="",
                index=0,
                logprobs=None,
                message=ChatCompletionMessage.model_construct(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        ChatCompletionMessageFunctionToolCall.model_construct(
                            id="call_1",
                            type="function",
                            function=Function.model_construct(
                                name="final_result",
                                arguments='{"actions": []}',
                            ),
                        )
                    ],
                ),
            ),
            Choice.model_construct(
                finish_reason="   ",
                index=1,
                logprobs=None,
                message=ChatCompletionMessage.model_construct(
                    role="assistant",
                    content="",
                ),
            ),
        ],
    )

    result = model._process_response(completion)

    assert result.finish_reason == "tool_call"
    tool_parts = [p for p in result.parts if isinstance(p, ToolCallPart)]
    assert len(tool_parts) == 1
    assert tool_parts[0].tool_name == "final_result"


def test_process_response_preserves_valid_finish_reason() -> None:
    model = VideoCapableOpenAIChatModel(
        model_name="group/deepseek-v4.1-flash",
        provider=OpenAIProvider(api_key="test"),
    )
    completion = ChatCompletion.model_construct(
        id="chatcmpl-valid-finish",
        created=1766492567,
        model="group/deepseek-v4.1-flash",
        object="chat.completion",
        choices=[
            Choice.model_construct(
                finish_reason="length",
                index=0,
                logprobs=None,
                message=ChatCompletionMessage.model_construct(
                    role="assistant",
                    content="truncated",
                ),
            )
        ],
    )

    result = model._process_response(completion)

    assert result.finish_reason == "length"
    assert (result.provider_details or {}).get("finish_reason") == "length"
