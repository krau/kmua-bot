"""Built-in decision protocol adapters: ``/v1/systemone`` and Gemini Decisions."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic_ai.usage import RunUsage

from .base import DecisionModel, parse_answers
from .types import (
    ChoiceQuestion,
    DecisionAnswer,
    DecisionBinaryPart,
    DecisionBlockedError,
    DecisionInput,
    DecisionQuestion,
    DecisionTextPart,
    NoulQuestion,
    ScoreQuestion,
)


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _media_block_type(media_type: str) -> str:
    lower = media_type.lower().strip()
    if lower.startswith("image/"):
        return "image"
    if lower.startswith("audio/"):
        return "audio"
    if lower.startswith("video/"):
        return "video"
    return "document"


def _encode_binary_block(part: DecisionBinaryPart) -> dict[str, Any]:
    return {
        "type": _media_block_type(part.media_type),
        "data": base64.b64encode(part.data).decode("ascii"),
        "mime_type": part.media_type,
    }


def _extract_usage(raw_usage: Any) -> RunUsage:
    """Normalize token usage across System One, Gemini Decisions, and proxies."""
    if not isinstance(raw_usage, Mapping):
        return RunUsage(requests=1)

    input_tokens = (
        _int_or_zero(raw_usage.get("total_input_tokens"))
        or _int_or_zero(raw_usage.get("input_tokens"))
        or _int_or_zero(raw_usage.get("prompt_tokens"))
    )
    if input_tokens == 0:
        by_modality = raw_usage.get("input_tokens_by_modality")
        if isinstance(by_modality, list):
            input_tokens = sum(
                _int_or_zero(item.get("tokens"))
                for item in by_modality
                if isinstance(item, Mapping)
            )

    output_tokens = (
        _int_or_zero(raw_usage.get("total_output_tokens"))
        or _int_or_zero(raw_usage.get("output_tokens"))
        or _int_or_zero(raw_usage.get("completion_tokens"))
    )
    cache_read_tokens = (
        _int_or_zero(raw_usage.get("total_cached_tokens"))
        or _int_or_zero(raw_usage.get("cache_read_tokens"))
        or _int_or_zero(raw_usage.get("cached_tokens"))
        or _int_or_zero(raw_usage.get("cached_content_token_count"))
        or _int_or_zero(raw_usage.get("prompt_cache_hit_tokens"))
    )
    if cache_read_tokens == 0:
        cached_by_modality = raw_usage.get("cached_tokens_by_modality")
        if isinstance(cached_by_modality, list):
            cache_read_tokens = sum(
                _int_or_zero(item.get("tokens"))
                for item in cached_by_modality
                if isinstance(item, Mapping)
            )
    return RunUsage(
        requests=1,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
    )


class SystemOneDecisionModel(DecisionModel):
    """Adapter for the ``/v1/systemone`` protocol (TypeSafe Jev & compatible gateways).

    Wire conventions:
    - Endpoint: ``POST <base>/systemone`` (or ``<root>/v1/systemone`` when
      ``base_url`` has no path; full ``.../systemone`` URLs are kept verbatim).
    - Auth: ``Authorization: Bearer <api_key>`` (omitted when key is empty).
    - Request body: ``{"model": ..., "state": ..., "questions": {...}}``.
    - ``noul`` criteria keys: ``{"true": ..., "false": ...}``.
    - ``choice`` criteria: ``{"option_key": "description", ...}``.
    - ``score`` criteria: ``["level 0", "level 1", ...]``.
    """

    protocol = "systemone"
    supports_multimodal = False

    def endpoint_url(self) -> str:
        parts = urlsplit(self.base_url)
        path = parts.path.rstrip("/")
        if path.endswith("/systemone"):
            resolved_path = path
        elif not path:
            resolved_path = "/v1/systemone"
        else:
            resolved_path = f"{path}/systemone"
        return urlunsplit((parts.scheme, parts.netloc, resolved_path, parts.query, ""))

    def build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _encode_state(self, input_data: DecisionInput) -> Any:
        if isinstance(input_data, (str, dict)):
            return input_data
        blocks: list[Any] = []
        for item in input_data:
            if isinstance(item, DecisionTextPart):
                blocks.append({"type": "text", "text": item.text})
            elif isinstance(item, DecisionBinaryPart):
                blocks.append(_encode_binary_block(item))
            elif isinstance(item, str):
                blocks.append({"type": "text", "text": item})
            else:
                blocks.append(item)
        return blocks

    def _encode_question(self, question: DecisionQuestion) -> dict[str, Any]:
        if isinstance(question, NoulQuestion):
            q: dict[str, Any] = {
                "type": "noul",
                "instructions": question.instructions,
            }
            if question.criteria is not None:
                crit: dict[str, str] = {}
                if question.criteria.true is not None:
                    crit["true"] = question.criteria.true
                if question.criteria.false is not None:
                    crit["false"] = question.criteria.false
                if crit:
                    q["criteria"] = crit
            return q
        if isinstance(question, ChoiceQuestion):
            return {
                "type": "choice",
                "instructions": question.instructions,
                "criteria": dict(question.criteria),
            }
        if isinstance(question, ScoreQuestion):
            return {
                "type": "score",
                "instructions": question.instructions,
                "criteria": list(question.criteria),
            }
        raise TypeError(f"Unsupported question type: {type(question).__name__}")

    def build_payload(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
    ) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "state": self._encode_state(input_data),
            "questions": {
                qid: self._encode_question(question)
                for qid, question in questions.items()
            },
        }

    def parse_response(
        self,
        data: dict[str, Any],
        questions: Mapping[str, DecisionQuestion],
    ) -> tuple[str, dict[str, DecisionAnswer], RunUsage]:
        actual_model = str(data.get("model") or self.model_name)
        prompt_feedback = data.get("prompt_feedback")
        if isinstance(prompt_feedback, Mapping):
            block_reason = prompt_feedback.get("block_reason")
            if isinstance(block_reason, str) and block_reason.strip():
                block_msg = prompt_feedback.get("block_reason_message")
                detail = f": {block_msg}" if isinstance(block_msg, str) and block_msg.strip() else ""
                raise DecisionBlockedError(
                    f"Gemini decision request blocked ({block_reason}){detail}",
                    block_reason=block_reason.strip(),
                    block_reason_message=(
                        block_msg.strip() if isinstance(block_msg, str) and block_msg.strip() else None
                    ),
                    model=actual_model,
                    protocol=self.protocol,
                )
        answers = parse_answers(
            data.get("answers"),
            questions,
            model_name=actual_model,
            protocol=self.protocol,
        )
        usage = _extract_usage(data.get("usage"))
        return actual_model, answers, usage


class GeminiDecisionModel(DecisionModel):
    """Adapter for the Gemini Decisions API (``POST /v1beta/decisions``).

    Wire conventions:
    - Endpoint: ``POST <base>/decisions`` (or ``<root>/v1beta/decisions`` when
      ``base_url`` has no path; OpenAI-compat Gemini URLs ending in
      ``/v1beta/openai`` or ``/v1/openai`` have ``/openai`` stripped
      automatically so an existing Gemini provider can be reused).
    - Auth: ``x-goog-api-key: <api_key>`` (omitted when key is empty).
    - Request body: ``{"model": ..., "input": ..., "questions": {...}}``.
    - ``noul`` criteria keys: ``{"true_description": ..., "false_description": ...}``.
    - ``choice`` criteria: ``{"option_key": "description", ...}``.
    - ``score`` criteria: ``["level 0", "level 1", ...]``.
    """

    protocol = "gemini_decision"
    supports_multimodal = True

    def endpoint_url(self) -> str:
        parts = urlsplit(self.base_url)
        path = parts.path.rstrip("/")
        if path.endswith("/decisions"):
            resolved_path = path
        elif path.endswith(("/v1beta/openai", "/v1/openai", "/v1alpha/openai")):
            resolved_path = f"{path[:-len('/openai')]}/decisions"
        elif not path:
            resolved_path = "/v1beta/decisions"
        else:
            resolved_path = f"{path}/decisions"
        return urlunsplit((parts.scheme, parts.netloc, resolved_path, parts.query, ""))

    def build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        return headers

    def _encode_input(self, input_data: DecisionInput) -> Any:
        if isinstance(input_data, str):
            return input_data
        if isinstance(input_data, dict):
            if "type" in input_data:
                return [input_data]
            return json.dumps(input_data, ensure_ascii=False)
        blocks: list[Any] = []
        for item in input_data:
            if isinstance(item, DecisionTextPart):
                blocks.append({"type": "text", "text": item.text})
            elif isinstance(item, DecisionBinaryPart):
                blocks.append(_encode_binary_block(item))
            elif isinstance(item, str):
                blocks.append({"type": "text", "text": item})
            else:
                blocks.append(item)
        return blocks

    def _encode_question(self, question: DecisionQuestion) -> dict[str, Any]:
        if isinstance(question, NoulQuestion):
            q: dict[str, Any] = {
                "type": "noul",
                "instructions": question.instructions,
            }
            if question.criteria is not None:
                crit: dict[str, str] = {}
                if question.criteria.true is not None:
                    crit["true_description"] = question.criteria.true
                if question.criteria.false is not None:
                    crit["false_description"] = question.criteria.false
                if crit:
                    q["criteria"] = crit
            return q
        if isinstance(question, ChoiceQuestion):
            return {
                "type": "choice",
                "instructions": question.instructions,
                "criteria": dict(question.criteria),
            }
        if isinstance(question, ScoreQuestion):
            return {
                "type": "score",
                "instructions": question.instructions,
                "criteria": list(question.criteria),
            }
        raise TypeError(f"Unsupported question type: {type(question).__name__}")

    def build_payload(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
    ) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "input": self._encode_input(input_data),
            "questions": {
                qid: self._encode_question(question)
                for qid, question in questions.items()
            },
        }

    def parse_response(
        self,
        data: dict[str, Any],
        questions: Mapping[str, DecisionQuestion],
    ) -> tuple[str, dict[str, DecisionAnswer], RunUsage]:
        actual_model = str(data.get("model") or self.model_name)
        prompt_feedback = data.get("prompt_feedback")
        if isinstance(prompt_feedback, Mapping):
            block_reason = prompt_feedback.get("block_reason")
            if isinstance(block_reason, str) and block_reason.strip():
                block_msg = prompt_feedback.get("block_reason_message")
                detail = f": {block_msg}" if isinstance(block_msg, str) and block_msg.strip() else ""
                raise DecisionBlockedError(
                    f"Gemini decision request blocked ({block_reason}){detail}",
                    block_reason=block_reason.strip(),
                    block_reason_message=(
                        block_msg.strip() if isinstance(block_msg, str) and block_msg.strip() else None
                    ),
                    model=actual_model,
                    protocol=self.protocol,
                )
        answers = parse_answers(
            data.get("answers"),
            questions,
            model_name=actual_model,
            protocol=self.protocol,
        )
        usage = _extract_usage(data.get("usage"))
        return actual_model, answers, usage
