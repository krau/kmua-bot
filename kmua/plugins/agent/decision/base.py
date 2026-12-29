"""Abstract base class and resilient HTTP execution loop for decision models."""

from __future__ import annotations

import asyncio
import email.utils
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

import httpx
from pydantic_ai.usage import RunUsage

from kmua.common.http import get_agent_direct_http_client, get_agent_http_client
from kmua.plugins.agent import trace

from .types import (
    ChoiceAnswer,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionBinaryPart,
    DecisionHTTPError,
    DecisionInput,
    DecisionQuestion,
    DecisionResponseError,
    DecisionResult,
    DecisionTextPart,
    DecisionTransportError,
    NoulAnswer,
    NoulCriteria,
    NoulQuestion,
    ScoreAnswer,
    ScoreQuestion,
    validate_questions,
)

_RETRY_BASE_DELAY_SECONDS = 0.25
_RETRY_MAX_DELAY_SECONDS = 2.0
_MIN_REMAINING_FOR_RETRY_SECONDS = 0.25


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta seconds or HTTP-date)."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        delay = float(raw)
        return max(0.0, delay) if delay == delay else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0.0, (dt - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


def parse_answers(
    raw_answers: Any,
    questions: Mapping[str, DecisionQuestion],
    *,
    model_name: str,
    protocol: str,
) -> dict[str, DecisionAnswer]:
    """Strictly parse and validate *raw_answers* against requested *questions*."""
    if not isinstance(raw_answers, Mapping):
        raise DecisionResponseError(
            "Decision response missing 'answers' object",
            model=model_name,
            protocol=protocol,
        )

    parsed: dict[str, DecisionAnswer] = {}
    for qid, question in questions.items():
        raw = raw_answers.get(qid)
        if not isinstance(raw, Mapping):
            raise DecisionResponseError(
                f"Decision response missing answer for question {qid!r}",
                model=model_name,
                protocol=protocol,
            )
        raw_type = raw.get("type")
        if raw_type is not None and raw_type != question.type:
            raise DecisionResponseError(
                f"Question {qid!r} expected answer type {question.type!r}, "
                f"got {raw_type!r}",
                model=model_name,
                protocol=protocol,
            )

        try:
            confidence = raw.get("confidence")
            if isinstance(question, NoulQuestion):
                prob = raw.get("noul")
                if prob is None:
                    raise ValueError("missing 'noul' probability")
                parsed[qid] = NoulAnswer(probability=prob, confidence=confidence)
            elif isinstance(question, ChoiceQuestion):
                choice_val = raw.get("choice")
                if not isinstance(choice_val, str) or not choice_val:
                    raise ValueError("missing 'choice' string")
                if choice_val not in question.criteria:
                    raise ValueError(
                        f"choice {choice_val!r} is not in allowed options "
                        f"{list(question.criteria.keys())}"
                    )
                raw_probs = raw.get("probabilities")
                probs: dict[str, float] = {}
                if raw_probs is not None:
                    if not isinstance(raw_probs, Mapping):
                        raise ValueError("'probabilities' must be an object")
                    probs = {str(k): v for k, v in raw_probs.items()}
                parsed[qid] = ChoiceAnswer(
                    choice=choice_val,
                    probabilities=probs,
                    confidence=confidence,
                )
            elif isinstance(question, ScoreQuestion):
                score_val = raw.get("score")
                if score_val is None:
                    raise ValueError("missing 'score' value")
                raw_probs = raw.get("probabilities")
                probs = {}
                if raw_probs is not None:
                    if not isinstance(raw_probs, Mapping):
                        raise ValueError("'probabilities' must be an object")
                    probs = {str(k): v for k, v in raw_probs.items()}
                raw_legend = raw.get("legend")
                if isinstance(raw_legend, Mapping):
                    # Gemini Decisions API returns legend as {"0": "...", "1": "..."}.
                    def _legend_sort_key(item: tuple[Any, Any]) -> tuple[int, str]:
                        k = str(item[0])
                        return (int(k), k) if k.isdigit() else (10**9, k)

                    legend = tuple(
                        str(val)
                        for _, val in sorted(raw_legend.items(), key=_legend_sort_key)
                    )
                elif isinstance(raw_legend, Sequence) and not isinstance(
                    raw_legend, (str, bytes)
                ):
                    legend = tuple(str(item) for item in raw_legend)
                else:
                    legend = tuple(question.criteria)
                parsed[qid] = ScoreAnswer(
                    score=score_val,
                    probabilities=probs,
                    confidence=confidence,
                    legend=legend,
                )
        except ValueError as exc:
            raise DecisionResponseError(
                f"Invalid answer for question {qid!r}: {exc}",
                model=model_name,
                protocol=protocol,
            ) from exc

    return parsed


def _summarize_input_for_trace(input_data: DecisionInput) -> Any:
    """Return a trace-safe representation of *input_data* (no raw binary bodies)."""
    if isinstance(input_data, str):
        return trace.safe_value(input_data)
    if isinstance(input_data, dict):
        return trace.safe_value(input_data)
    parts: list[Any] = []
    for item in input_data:
        if isinstance(item, DecisionTextPart):
            parts.append({"type": "text", "text": trace.safe_value(item.text)})
        elif isinstance(item, DecisionBinaryPart):
            parts.append(
                {
                    "kind": "binary",
                    "media_type": item.media_type,
                    "size": len(item.data),
                }
            )
        else:
            parts.append(trace.safe_value(item))
    return parts


def _summarize_questions_for_trace(
    questions: Mapping[str, DecisionQuestion],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for qid, q in questions.items():
        entry: dict[str, Any] = {"type": q.type, "instructions": q.instructions}
        if isinstance(q, NoulQuestion) and q.criteria is not None:
            crit: dict[str, str] = {}
            if q.criteria.true is not None:
                crit["true"] = q.criteria.true
            if q.criteria.false is not None:
                crit["false"] = q.criteria.false
            entry["criteria"] = crit
        elif isinstance(q, ChoiceQuestion):
            entry["criteria"] = dict(q.criteria)
        elif isinstance(q, ScoreQuestion):
            entry["criteria"] = list(q.criteria)
        out[qid] = entry
    return out


def _summarize_answers_for_trace(
    answers: Mapping[str, DecisionAnswer],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for qid, ans in answers.items():
        if isinstance(ans, NoulAnswer):
            entry: dict[str, Any] = {"type": "noul", "noul": ans.probability}
            if ans.confidence is not None:
                entry["confidence"] = ans.confidence
        elif isinstance(ans, ChoiceAnswer):
            entry = {
                "type": "choice",
                "choice": ans.choice,
                "probabilities": ans.probabilities,
            }
            if ans.confidence is not None:
                entry["confidence"] = ans.confidence
        else:
            entry = {
                "type": "score",
                "score": ans.score,
                "probabilities": ans.probabilities,
            }
            if ans.confidence is not None:
                entry["confidence"] = ans.confidence
        out[qid] = entry
    return out


class DecisionModel(ABC):
    """Protocol-agnostic interface for pluggable decision models.

    Subclasses implement wire-level URL resolution, headers, request encoding,
    and response decoding. This base class owns validation, pooled HTTP client
    selection, deadline-bounded retries, structured errors, and trace capture.
    """

    protocol: ClassVar[str]
    supports_multimodal: ClassVar[bool] = False

    def __init__(
        self,
        model_name: str,
        *,
        base_url: str,
        api_key: str = "",
        proxy: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 1,
        default_timeout: float | None = None,
    ) -> None:
        self._model_name = model_name.strip()
        self._base_url = base_url.strip()
        self._api_key = api_key.strip()
        self._proxy = proxy
        self._http_client = http_client
        self._max_retries = max(0, int(max_retries))
        self._default_timeout = (
            float(default_timeout)
            if default_timeout is not None and default_timeout > 0
            else None
        )

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def api_key(self) -> str:
        return self._api_key

    @property
    def proxy(self) -> str | None:
        return self._proxy

    @property
    def max_retries(self) -> int:
        return self._max_retries

    @property
    def default_timeout(self) -> float | None:
        return self._default_timeout

    @abstractmethod
    def endpoint_url(self) -> str:
        """Return the resolved HTTP endpoint URL for this protocol."""

    @abstractmethod
    def build_headers(self) -> dict[str, str]:
        """Return HTTP headers (including protocol-specific auth) for a request."""

    @abstractmethod
    def build_payload(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
    ) -> dict[str, Any]:
        """Translate unified input and questions to this protocol's JSON payload."""

    @abstractmethod
    def parse_response(
        self,
        data: dict[str, Any],
        questions: Mapping[str, DecisionQuestion],
    ) -> tuple[str, dict[str, DecisionAnswer], RunUsage]:
        """Parse protocol JSON into ``(model_name, answers, usage)``."""

    def extract_error_message(self, response: httpx.Response) -> str:
        """Extract a concise diagnostic string from a non-2xx HTTP response."""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("status")
                if isinstance(msg, str) and msg.strip():
                    return " ".join(msg.split())[:300]
            elif isinstance(err, str) and err.strip():
                return " ".join(err.split())[:300]
            for key in ("detail", "message"):
                val = body.get(key)
                if isinstance(val, str) and val.strip():
                    return " ".join(val.split())[:300]
        return " ".join(response.text.split())[:300]

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return get_agent_http_client(self._proxy) or get_agent_direct_http_client()

    async def decide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> DecisionResult:
        """Evaluate *questions* against *input_data* and return normalized answers."""
        validate_questions(questions)

        effective_timeout: float | None
        if timeout is not None:
            effective_timeout = float(timeout) if timeout > 0 else None
        else:
            effective_timeout = self._default_timeout

        retries = self._max_retries if max_retries is None else max(0, int(max_retries))
        url = self.endpoint_url()
        headers = self.build_headers()
        payload = self.build_payload(input_data, questions)
        client = self._get_http_client()

        started = time.monotonic()
        deadline = (
            started + effective_timeout if effective_timeout is not None else None
        )
        session = trace.current_session()
        if session is not None:
            session.note_decision_request(
                model_name=self._model_name,
                protocol=self.protocol,
                input_data=_summarize_input_for_trace(input_data),
                questions=_summarize_questions_for_trace(questions),
            )

        last_error: Exception | None = None
        for attempt in range(retries + 1):
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    last_error = DecisionTransportError(
                        f"{self.protocol} decision request timed out after "
                        f"{effective_timeout}s",
                        model=self._model_name,
                        protocol=self.protocol,
                        timed_out=True,
                    )
                    break

            try:
                post_kwargs: dict[str, Any] = {
                    "json": payload,
                    "headers": headers,
                }
                if remaining is not None:
                    post_kwargs["timeout"] = remaining
                response = await client.post(url, **post_kwargs)
            except httpx.TimeoutException as exc:
                last_error = DecisionTransportError(
                    f"{self.protocol} request timed out: {exc}",
                    model=self._model_name,
                    protocol=self.protocol,
                    timed_out=True,
                )
                if attempt < retries and self._can_retry(deadline, None):
                    await self._sleep_before_retry(attempt, deadline, None)
                    continue
                break
            except httpx.RequestError as exc:
                last_error = DecisionTransportError(
                    f"{self.protocol} transport error: {exc}",
                    model=self._model_name,
                    protocol=self.protocol,
                )
                if attempt < retries and self._can_retry(deadline, None):
                    await self._sleep_before_retry(attempt, deadline, None)
                    continue
                break

            if not response.is_success:
                detail = self.extract_error_message(response)
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                err = DecisionHTTPError(
                    f"{self.protocol} request failed (HTTP {response.status_code}): "
                    f"{detail}",
                    status_code=response.status_code,
                    body=response.text[:500],
                    retry_after=retry_after,
                    model=self._model_name,
                    protocol=self.protocol,
                )
                last_error = err
                if err.retryable and attempt < retries and self._can_retry(
                    deadline, retry_after
                ):
                    await self._sleep_before_retry(attempt, deadline, retry_after)
                    continue
                break

            try:
                data = response.json()
            except ValueError as exc:
                last_error = DecisionResponseError(
                    f"{self.protocol} returned invalid JSON: {response.text[:200]}",
                    model=self._model_name,
                    protocol=self.protocol,
                )
                last_error.__cause__ = exc
                break

            if not isinstance(data, dict):
                last_error = DecisionResponseError(
                    f"{self.protocol} returned non-object JSON payload",
                    model=self._model_name,
                    protocol=self.protocol,
                )
                break

            try:
                actual_model, answers, usage = self.parse_response(data, questions)
            except DecisionResponseError as exc:
                last_error = exc
                break

            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            if session is not None:
                session.note_decision_response(
                    model_name=actual_model,
                    protocol=self.protocol,
                    answers=_summarize_answers_for_trace(answers),
                    usage=usage,
                    duration_ms=latency_ms,
                )
            return DecisionResult(
                model=actual_model,
                protocol=self.protocol,
                answers=answers,
                usage=usage,
                latency_ms=latency_ms,
            )

        assert last_error is not None
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        if session is not None:
            session.note_decision_error(
                model_name=self._model_name,
                protocol=self.protocol,
                error=last_error,
                duration_ms=latency_ms,
            )
        raise last_error

    def _compute_backoff(
        self, attempt: int, retry_after: float | None
    ) -> float:
        if retry_after is not None:
            return min(_RETRY_MAX_DELAY_SECONDS, max(0.0, retry_after))
        base = min(_RETRY_MAX_DELAY_SECONDS, _RETRY_BASE_DELAY_SECONDS * (2**attempt))
        return base + random.uniform(0.0, base * 0.25)

    def _can_retry(self, deadline: float | None, retry_after: float | None) -> bool:
        if deadline is None:
            return True
        remaining = deadline - time.monotonic()
        if retry_after is not None and retry_after > remaining:
            return False
        return remaining > _MIN_REMAINING_FOR_RETRY_SECONDS

    async def _sleep_before_retry(
        self,
        attempt: int,
        deadline: float | None,
        retry_after: float | None,
    ) -> None:
        delay = self._compute_backoff(attempt, retry_after)
        if deadline is not None:
            remaining = deadline - time.monotonic() - _MIN_REMAINING_FOR_RETRY_SECONDS
            if remaining <= 0:
                return
            delay = min(delay, remaining)
        if delay > 0:
            await asyncio.sleep(delay)

    # ----------------------------------------------------- convenience helpers

    async def decide_noul(
        self,
        input_data: DecisionInput,
        *,
        instructions: str,
        criteria: NoulCriteria | None = None,
        key: str = "decision",
        timeout: float | None = None,
    ) -> tuple[NoulAnswer, DecisionResult]:
        result = await self.decide(
            input_data,
            {key: NoulQuestion(instructions=instructions, criteria=criteria)},
            timeout=timeout,
        )
        return result.noul(key), result

    async def decide_choice(
        self,
        input_data: DecisionInput,
        *,
        instructions: str,
        criteria: Mapping[str, str],
        key: str = "decision",
        timeout: float | None = None,
    ) -> tuple[ChoiceAnswer, DecisionResult]:
        result = await self.decide(
            input_data,
            {key: ChoiceQuestion(instructions=instructions, criteria=criteria)},
            timeout=timeout,
        )
        return result.choice(key), result

    async def decide_score(
        self,
        input_data: DecisionInput,
        *,
        instructions: str,
        criteria: Sequence[str],
        key: str = "decision",
        timeout: float | None = None,
    ) -> tuple[ScoreAnswer, DecisionResult]:
        result = await self.decide(
            input_data,
            {key: ScoreQuestion(instructions=instructions, criteria=criteria)},
            timeout=timeout,
        )
        return result.score(key), result
