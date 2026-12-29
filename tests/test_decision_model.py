"""Tests for the pluggable decision model subsystem (/v1/systemone & Gemini Decisions)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from pydantic_ai.usage import RunUsage

from kmua.config import (
    ProviderConfig,
    _AppConfig,
    _apply_legacy_decision_aliases,
    app_config,
)
from kmua.plugins.agent import decision, provider, trace
from kmua.plugins.agent.decision import (
    ChoiceQuestion,
    DecisionBinaryPart,
    DecisionBlockedError,
    DecisionConfigError,
    DecisionHTTPError,
    DecisionModel,
    DecisionResponseError,
    DecisionTextPart,
    DecisionTransportError,
    GeminiDecisionModel,
    NoulAnswer,
    NoulCriteria,
    NoulQuestion,
    ScoreQuestion,
    SystemOneDecisionModel,
    check_followup_relevance,
    clear_decision_model_cache,
    make_decision_model,
    parse_decision_spec,
    register_decision_protocol,
    unregister_decision_protocol,
)
from kmua.webapp.sanitize import config_snapshot


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _reset_decision_cache():
    clear_decision_model_cache()
    yield
    clear_decision_model_cache()


# ------------------------------------------------------------------ URL routing


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://api.typesafe.ai", "https://api.typesafe.ai/v1/systemone"),
        ("https://api.typesafe.ai/", "https://api.typesafe.ai/v1/systemone"),
        ("https://api.typesafe.ai/v1", "https://api.typesafe.ai/v1/systemone"),
        ("https://api.typesafe.ai/v1/", "https://api.typesafe.ai/v1/systemone"),
        (
            "https://api.typesafe.ai/v1/systemone",
            "https://api.typesafe.ai/v1/systemone",
        ),
        (
            "https://gw.example.com/proxy/v1",
            "https://gw.example.com/proxy/v1/systemone",
        ),
    ],
)
def test_systemone_endpoint_url(base_url: str, expected: str) -> None:
    model = SystemOneDecisionModel("jev-latest", base_url=base_url)
    assert model.endpoint_url() == expected


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (
            "https://generativelanguage.googleapis.com",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/decisions",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://generativelanguage.googleapis.com/v1beta/openai/",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        ),
        (
            "https://proxy.example.com/gemini/v1beta",
            "https://proxy.example.com/gemini/v1beta/decisions",
        ),
    ],
)
def test_gemini_decision_endpoint_url(base_url: str, expected: str) -> None:
    model = GeminiDecisionModel("gemini-decision-2", base_url=base_url)
    assert model.endpoint_url() == expected


# ----------------------------------------------------------- SystemOne protocol


@pytest.mark.asyncio
async def test_systemone_full_batch_request_and_response() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "jev-1.13.0",
                "answers": {
                    "is_refund": {"type": "noul", "noul": 0.94},
                    "queue": {
                        "type": "choice",
                        "choice": "billing",
                        "confidence": 0.91,
                        "probabilities": {"billing": 0.91, "tech": 0.09},
                    },
                    "urgency": {
                        "type": "score",
                        "score": 1.85,
                        "confidence": 0.88,
                        "probabilities": {"0": 0.02, "1": 0.11, "2": 0.87},
                        "legend": ["low", "medium", "high"],
                    },
                },
                "usage": {
                    "input_tokens": 128,
                    "output_tokens": 0,
                    "cached_tokens": 32,
                },
            },
        )

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            api_key="ts-secret",
            http_client=client,
        )
        result = await model.decide(
            "Double charged, please refund!",
            {
                "is_refund": NoulQuestion(
                    instructions="Is the user asking for a refund?",
                    criteria=NoulCriteria(true="Requests refund", false="Other"),
                ),
                "queue": ChoiceQuestion(
                    instructions="Pick support queue",
                    criteria={"billing": "Payment issues", "tech": "Bug reports"},
                ),
                "urgency": ScoreQuestion(
                    instructions="Rate urgency",
                    criteria=["low", "medium", "high"],
                ),
            },
        )

    assert captured["url"] == "https://api.typesafe.ai/v1/systemone"
    assert captured["auth"] == "Bearer ts-secret"
    assert captured["body"]["model"] == "jev-latest"
    assert captured["body"]["state"] == "Double charged, please refund!"
    assert captured["body"]["questions"]["is_refund"]["criteria"] == {
        "true": "Requests refund",
        "false": "Other",
    }
    assert captured["body"]["questions"]["queue"]["criteria"] == {
        "billing": "Payment issues",
        "tech": "Bug reports",
    }
    assert captured["body"]["questions"]["urgency"]["criteria"] == [
        "low",
        "medium",
        "high",
    ]

    assert result.model == "jev-1.13.0"
    assert result.protocol == "systemone"
    assert result.noul("is_refund").probability == pytest.approx(0.94)
    assert result.noul("is_refund").as_bool(0.9) is True
    assert result.noul("is_refund").effective_confidence == pytest.approx(0.94)
    assert result.choice("queue").choice == "billing"
    assert result.choice("queue").probabilities["billing"] == pytest.approx(0.91)
    assert result.score("urgency").score == pytest.approx(1.85)
    assert result.score("urgency").legend == ("low", "medium", "high")
    assert result.usage == RunUsage(
        requests=1, input_tokens=128, output_tokens=0, cache_read_tokens=32
    )


# ------------------------------------------------------ Gemini Decision protocol


@pytest.mark.asyncio
async def test_gemini_decision_multimodal_and_noul_criteria_mapping() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-goog-api-key")
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "damaged": {
                        "type": "noul",
                        "noul": 0.97,
                        "confidence": 0.97,
                    },
                    "severity": {
                        "type": "score",
                        "score": 1.75,
                        "confidence": 0.85,
                        "legend": {"0": "Cosmetic", "1": "Usable", "2": "Destroyed"},
                        "probabilities": {"0": 0.05, "1": 0.15, "2": 0.80},
                    },
                },
                "usage": {
                    "total_input_tokens": 340,
                    "total_cached_tokens": 120,
                    "input_tokens_by_modality": [
                        {"modality": "text", "tokens": 80},
                        {"modality": "image", "tokens": 260},
                    ],
                    "total_output_tokens": 0,
                },
            },
        )

    img_bytes = b"\x89PNG\r\n\x1a\nfake"
    async with _mock_client(handler) as client:
        model = GeminiDecisionModel(
            "gemini-decision-2",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key="AIza-test",
            http_client=client,
        )
        result = await model.decide(
            [
                DecisionTextPart("Package photo attached."),
                DecisionBinaryPart(data=img_bytes, media_type="image/png"),
            ],
            {
                "damaged": NoulQuestion(
                    instructions="Is the item structurally damaged?",
                    criteria=NoulCriteria(
                        true="Cracked or broken",
                        false="Intact",
                    ),
                ),
                "severity": ScoreQuestion(
                    instructions="Damage severity",
                    criteria=["Cosmetic", "Usable", "Destroyed"],
                ),
            },
        )

    assert (
        captured["url"]
        == "https://generativelanguage.googleapis.com/v1beta/decisions"
    )
    assert captured["api_key"] == "AIza-test"
    assert captured["auth"] is None
    assert captured["body"]["model"] == "gemini-decision-2"
    assert captured["body"]["input"] == [
        {"type": "text", "text": "Package photo attached."},
        {
            "type": "image",
            "data": base64.b64encode(img_bytes).decode("ascii"),
            "mime_type": "image/png",
        },
    ]
    # Gemini Decisions uses true_description / false_description for noul criteria
    assert captured["body"]["questions"]["damaged"]["criteria"] == {
        "true_description": "Cracked or broken",
        "false_description": "Intact",
    }
    assert result.model == "gemini-decision-2"
    assert result.protocol == "gemini_decision"
    assert result.noul("damaged").probability == pytest.approx(0.97)
    assert result.noul("damaged").confidence == pytest.approx(0.97)
    assert result.score("severity").legend == ("Cosmetic", "Usable", "Destroyed")
    assert result.usage == RunUsage(
        requests=1, input_tokens=340, output_tokens=0, cache_read_tokens=120
    )


@pytest.mark.asyncio
async def test_gemini_decision_prompt_feedback_raises_blocked_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answers": {},
                "prompt_feedback": {
                    "block_reason": "SAFETY",
                    "block_reason_message": "Blocked by input policy",
                },
                "usage": {"total_input_tokens": 42, "total_output_tokens": 0},
            },
        )

    async with _mock_client(handler) as client:
        model = GeminiDecisionModel(
            "gemini-decision-2",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="AIza-test",
            http_client=client,
        )
        with pytest.raises(DecisionBlockedError) as exc_info:
            await model.decide_noul("unsafe input", instructions="check?")

    assert exc_info.value.block_reason == "SAFETY"
    assert exc_info.value.block_reason_message == "Blocked by input policy"


# -------------------------------------------- Pluggable registry & spec parsing


def test_parse_decision_spec_disambiguates_protocol_and_model_tags() -> None:
    assert parse_decision_spec("typesafe/jev-latest") == (
        None,
        "typesafe",
        "jev-latest",
    )
    assert parse_decision_spec("jev-latest") == (None, "default", "jev-latest")
    assert parse_decision_spec("local/qwen3:8b") == (None, "local", "qwen3:8b")
    assert parse_decision_spec("gemini_decision:gemini/gemini-decision-2") == (
        "gemini_decision",
        "gemini",
        "gemini-decision-2",
    )
    assert parse_decision_spec("gemini:proxy/my-fast-decider") == (
        "gemini_decision",
        "proxy",
        "my-fast-decider",
    )
    assert parse_decision_spec("systemone:gw/jev-latest") == (
        "systemone",
        "gw",
        "jev-latest",
    )


def test_pluggable_custom_protocol_registration_and_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CustomMockDecisionModel(DecisionModel):
        protocol = "custom_echo"

        def endpoint_url(self) -> str:
            return f"{self.base_url.rstrip('/')}/decide"

        def build_headers(self) -> dict[str, str]:
            return {"X-Custom-Key": self.api_key}

        def build_payload(
            self,
            input_data: Any,
            questions: Mapping[str, Any],
        ) -> dict[str, Any]:
            return {"m": self.model_name, "x": input_data, "q": list(questions)}

        def parse_response(
            self,
            data: dict[str, Any],
            questions: Mapping[str, Any],
        ) -> tuple[str, dict[str, Any], RunUsage]:
            return (
                self.model_name,
                {k: NoulAnswer(probability=float(data["p"])) for k in questions},
                RunUsage(requests=1, input_tokens=10),
            )

    register_decision_protocol(
        "custom_echo", CustomMockDecisionModel, aliases=("cecho",)
    )
    try:
        providers = dict(app_config.agent_providers)
        providers["my_custom"] = ProviderConfig(
            url="https://custom.internal",
            key="k-1",
            decision_protocol="custom_echo",
        )
        providers["gemini_shared"] = ProviderConfig(
            url="https://generativelanguage.googleapis.com/v1beta/openai",
            key="AIza-shared",
        )
        providers["typesafe"] = ProviderConfig(
            url="https://api.typesafe.ai/v1",
            key="ts-key",
        )
        monkeypatch.setattr(app_config, "agent_providers", providers)

        m_custom = provider.make_decision_model("my_custom/v1")
        assert isinstance(m_custom, CustomMockDecisionModel)
        assert m_custom.endpoint_url() == "https://custom.internal/decide"

        # Cached instance reused when config is unchanged
        assert provider.make_decision_model("my_custom/v1") is m_custom

        # Auto-inferred Gemini Decision even on shared OpenAI-compat provider
        m_gemini = make_decision_model("gemini_shared/gemini-decision-2")
        assert isinstance(m_gemini, GeminiDecisionModel)
        assert (
            m_gemini.endpoint_url()
            == "https://generativelanguage.googleapis.com/v1beta/decisions"
        )

        # Auto-inferred System One for TypeSafe legacy provider without api_type
        m_jev = make_decision_model("typesafe/jev-latest")
        assert isinstance(m_jev, SystemOneDecisionModel)

        # Inline protocol override swaps protocol on any provider
        m_inline = make_decision_model("cecho:typesafe/alt-model")
        assert isinstance(m_inline, CustomMockDecisionModel)
    finally:
        unregister_decision_protocol("custom_echo")


# ------------------------------------------------ Retries, errors & validation


@pytest.mark.asyncio
async def test_retries_transient_503_and_429_then_succeeds() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        if attempts == 2:
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"error": {"message": "rate limited"}},
            )
        return httpx.Response(
            200,
            json={
                "answers": {"ok": {"type": "noul", "noul": 0.77, "confidence": 0.77}},
                "usage": {"total_input_tokens": 20, "total_output_tokens": 0},
            },
        )

    async with _mock_client(handler) as client:
        model = GeminiDecisionModel(
            "gemini-decision-2",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="k",
            http_client=client,
            max_retries=2,
        )
        answer, result = await model.decide_noul(
            "hello", instructions="Is this a greeting?", key="ok"
        )

    assert attempts == 3
    assert answer.probability == pytest.approx(0.77)
    assert result.usage.input_tokens == 20


@pytest.mark.asyncio
async def test_non_retryable_400_fails_immediately_with_structured_message() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            400,
            json={"error": {"code": 400, "message": "Invalid model name"}},
        )

    async with _mock_client(handler) as client:
        model = GeminiDecisionModel(
            "bad-model",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="k",
            http_client=client,
            max_retries=3,
        )
        with pytest.raises(DecisionHTTPError) as exc_info:
            await model.decide_noul("hi", instructions="check?")

    assert attempts == 1
    assert exc_info.value.status_code == 400
    assert exc_info.value.retryable is False
    assert "Invalid model name" in str(exc_info.value)


@pytest.mark.asyncio
async def test_redirect_307_surfaces_as_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "https://other.example"})

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            http_client=client,
            max_retries=0,
        )
        with pytest.raises(DecisionHTTPError) as exc_info:
            await model.decide_noul("state", instructions="check?")

    assert exc_info.value.status_code == 307
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_transport_error_raises_decision_transport_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            http_client=client,
            max_retries=0,
        )
        with pytest.raises(DecisionTransportError) as exc_info:
            await model.decide_noul("state", instructions="check?")

    assert exc_info.value.timed_out is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"answers": {}},  # missing question key
        {"answers": {"q": {"type": "noul", "noul": True}}},  # bool not float
        {"answers": {"q": {"type": "noul", "noul": 1.5}}},  # out of [0, 1]
        {"answers": {"q": {"type": "choice", "choice": "a"}}},  # type mismatch
    ],
)
async def test_invalid_response_payloads_raise_response_error(
    bad_payload: dict[str, Any],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bad_payload)

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            http_client=client,
        )
        with pytest.raises(DecisionResponseError):
            await model.decide_noul("state", instructions="check?", key="q")


def test_question_validation_rejects_bad_keys_and_options() -> None:
    with pytest.raises(DecisionConfigError):
        ChoiceQuestion(instructions="pick", criteria={"only_one": "desc"})
    with pytest.raises(DecisionConfigError):
        ScoreQuestion(instructions="rate", criteria=["only_one"])
    with pytest.raises(DecisionConfigError):
        NoulCriteria(true="   ", false="  ")
    with pytest.raises(DecisionConfigError):
        decision.validate_questions(
            {"invalid key!": NoulQuestion(instructions="ok?")}
        )


# -------------------------------------------- Trace capture & followup task


@pytest.mark.asyncio
async def test_decision_model_records_trace_events_without_touching_chat_baselines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answers": {
                    "relevance": {"type": "noul", "noul": 0.82, "confidence": 0.82}
                },
                "usage": {"total_input_tokens": 55, "total_output_tokens": 0},
            },
        )

    session = trace.TraceSession(
        "followup_relevance",
        session_id="sess-test-1",
        chat_id=-1001,
        user_id=42,
        model_role="decision",
    )
    token = trace._current.set(session)
    try:
        async with _mock_client(handler) as client:
            model = GeminiDecisionModel(
                "gemini-decision-2",
                base_url="https://generativelanguage.googleapis.com/v1beta",
                api_key="AIza-secret",
                http_client=client,
            )
            rel = await check_followup_relevance(
                original_user_message="今天天气怎么样？",
                bot_reply_text="今天晴天，25度。",
                new_message_text="那明天呢？",
                model=model,
                threshold=0.6,
            )
    finally:
        trace._current.reset(token)

    assert rel.relevance is True
    assert rel.probability == pytest.approx(0.82)
    assert rel.protocol == "gemini_decision"
    assert rel.usage.input_tokens == 55
    assert [ev.kind for ev in session.events] == ["model_request", "model_response"]
    assert session.events[0].payload is not None
    assert session.events[0].payload["protocol"] == "gemini_decision"
    assert session.events[1].payload is not None
    assert session.events[1].payload["answers"]["relevance"]["noul"] == pytest.approx(
        0.82
    )
    # Must never overwrite conversation chat history baselines
    assert "sess-test-1" not in trace._baselines


# ---------------------------------------- Legacy config migration & sanitize


class _FakeDynaconf:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def exists(self, key: str) -> bool:
        return key in self._data

    def __getattr__(self, key: str) -> Any:
        return self._data[key]


def test_legacy_jev_config_aliases_migrate_cleanly_and_new_keys_win() -> None:
    cfg = _AppConfig(token="t", owners=[1])
    applied = _apply_legacy_decision_aliases(
        cfg,
        _FakeDynaconf(
            {
                "agent_followup_jev_model": "typesafe/jev-latest",
                "agent_followup_jev_threshold": 0.72,
            }
        ),
    )
    assert applied == ["agent_followup_jev_model", "agent_followup_jev_threshold"]
    assert cfg.agent_followup_decision_model == "typesafe/jev-latest"
    assert cfg.agent_followup_decision_threshold == pytest.approx(0.72)

    # Explicit new agent_decision_model prevents legacy model alias from overriding
    cfg2 = _AppConfig(
        token="t",
        owners=[1],
        agent_decision_model="gemini/gemini-decision-2",
        agent_followup_decision_threshold=0.65,
    )
    applied2 = _apply_legacy_decision_aliases(
        cfg2,
        _FakeDynaconf(
            {
                "agent_decision_model": "gemini/gemini-decision-2",
                "agent_followup_decision_threshold": 0.65,
                "agent_followup_jev_model": "typesafe/jev-latest",
                "agent_followup_jev_threshold": 0.72,
            }
        ),
    )
    assert applied2 == []
    assert cfg2.agent_decision_model == "gemini/gemini-decision-2"
    assert cfg2.agent_followup_decision_model is None
    assert cfg2.agent_followup_decision_threshold == pytest.approx(0.65)


def test_config_snapshot_exposes_decision_fields_and_provider_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    providers = {
        "gemini": ProviderConfig(
            url="https://generativelanguage.googleapis.com/v1beta",
            key="AIza-top-secret",
            decision_protocol="gemini_decision",
        )
    }
    monkeypatch.setattr(app_config, "agent_providers", providers)
    monkeypatch.setattr(
        app_config, "agent_decision_model", "gemini/gemini-decision-2"
    )

    snap = config_snapshot()
    assert snap["groups"]["agent"]["agent_decision_model"] == "gemini/gemini-decision-2"
    assert "agent_followup_decision_threshold" in snap["groups"]["agent"]
    assert snap["agent_providers"]["gemini"]["decision_protocol"] == "gemini_decision"
    assert snap["agent_providers"]["gemini"]["key"] == "***"


@pytest.mark.asyncio
async def test_followup_decision_spec_resolution_per_chat_override_and_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kmua.plugins.agent import followup, runner

    chat_id = -100999888
    monkeypatch.setattr(app_config, "agent_decision_model", "typesafe/jev-latest")
    monkeypatch.setattr(app_config, "agent_followup_decision_model", None)

    await runner.set_chat_model_override(chat_id, None, "decision")
    assert (
        await followup._resolve_followup_decision_spec(chat_id)
        == "typesafe/jev-latest"
    )

    # Task-specific global override takes precedence over general agent_decision_model
    monkeypatch.setattr(
        app_config, "agent_followup_decision_model", "gemini/gemini-decision-2"
    )
    assert (
        await followup._resolve_followup_decision_spec(chat_id)
        == "gemini/gemini-decision-2"
    )

    # Per-chat override wins over global settings
    await runner.set_chat_model_override(
        chat_id, "gemini_decision:gemini/gemini-decision-1", "decision"
    )
    assert (
        await followup._resolve_followup_decision_spec(chat_id)
        == "gemini_decision:gemini/gemini-decision-1"
    )

    # "off" sentinel disables decision model for this chat
    await runner.set_chat_model_override(chat_id, "off", "decision")
    assert await followup._resolve_followup_decision_spec(chat_id) is None

    # Clean up cache entry
    await runner.set_chat_model_override(chat_id, None, "decision")

