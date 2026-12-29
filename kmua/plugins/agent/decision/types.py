"""Typed contracts for decision models (System One / Gemini Decision / custom).

Decision models evaluate a shared input/state against a map of typed questions
(``noul``, ``choice``, ``score``) in a single forward pass and return calibrated
probabilities, selections, or rubric scores without generating free-form text.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic_ai.usage import RunUsage

QUESTION_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_QUESTIONS_PER_REQUEST = 1000
MIN_OPTIONS = 2
MAX_OPTIONS = 255


class DecisionError(RuntimeError):
    """Base exception for all decision model failures."""

    def __init__(
        self,
        message: str,
        *,
        model: str | None = None,
        protocol: str | None = None,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.protocol = protocol


class DecisionConfigError(DecisionError):
    """Invalid model specification, unknown protocol, or invalid question schema."""


class DecisionTransportError(DecisionError):
    """Network, connection, or timeout error while calling a decision endpoint."""

    def __init__(
        self,
        message: str,
        *,
        model: str | None = None,
        protocol: str | None = None,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message, model=model, protocol=protocol)
        self.timed_out = timed_out


class DecisionHTTPError(DecisionError):
    """Non-2xx HTTP response returned by a decision endpoint."""

    RETRYABLE_STATUS_CODES: frozenset[int] = frozenset(
        {408, 429, 500, 502, 503, 504}
    )

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        body: str = "",
        retry_after: float | None = None,
        model: str | None = None,
        protocol: str | None = None,
    ) -> None:
        super().__init__(message, model=model, protocol=protocol)
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status_code in self.RETRYABLE_STATUS_CODES


class DecisionResponseError(DecisionError):
    """Malformed, incomplete, or out-of-range payload from a decision endpoint."""


class DecisionBlockedError(DecisionResponseError):
    """Input or questions were blocked by the provider's content safety policy."""

    def __init__(
        self,
        message: str,
        *,
        block_reason: str,
        block_reason_message: str | None = None,
        model: str | None = None,
        protocol: str | None = None,
    ) -> None:
        super().__init__(message, model=model, protocol=protocol)
        self.block_reason = block_reason
        self.block_reason_message = block_reason_message


@dataclass(frozen=True, slots=True)
class DecisionTextPart:
    """Explicit text part inside a multimodal decision input."""

    text: str


@dataclass(frozen=True, slots=True)
class DecisionBinaryPart:
    """Inline binary part (image, audio, video, PDF) for multimodal decision models."""

    data: bytes
    media_type: str

    def __post_init__(self) -> None:
        if not self.media_type or not self.media_type.strip():
            raise DecisionConfigError("DecisionBinaryPart.media_type must be non-empty")


type DecisionInputPart = DecisionTextPart | DecisionBinaryPart | str | dict[str, Any]
type DecisionInput = str | dict[str, Any] | Sequence[DecisionInputPart]


@dataclass(frozen=True, slots=True)
class NoulCriteria:
    """Positive/negative boundary descriptions for a binary ``noul`` question.

    Each protocol adapter maps these onto its wire field names (e.g.
    ``true``/``false`` for ``/v1/systemone`` and
    ``true_description``/``false_description`` for Gemini Decisions API).
    At least one of ``true`` or ``false`` must be non-empty.
    """

    true: str | None = None
    false: str | None = None

    def __post_init__(self) -> None:
        true_val = self.true.strip() if isinstance(self.true, str) else None
        false_val = self.false.strip() if isinstance(self.false, str) else None
        if not true_val and not false_val:
            raise DecisionConfigError(
                "NoulCriteria requires at least one non-empty 'true' or 'false' description"
            )
        object.__setattr__(self, "true", true_val or None)
        object.__setattr__(self, "false", false_val or None)


@dataclass(frozen=True, slots=True)
class NoulQuestion:
    """Binary yes/no question returning a calibrated probability in [0, 1]."""

    instructions: str
    criteria: NoulCriteria | None = None
    type: Literal["noul"] = field(default="noul", init=False)

    def __post_init__(self) -> None:
        if not self.instructions.strip():
            raise DecisionConfigError("NoulQuestion instructions must be non-empty")


@dataclass(frozen=True, slots=True)
class ChoiceQuestion:
    """Single-select classification question over 2..255 named options."""

    instructions: str
    criteria: Mapping[str, str]
    type: Literal["choice"] = field(default="choice", init=False)

    def __post_init__(self) -> None:
        if not self.instructions.strip():
            raise DecisionConfigError("ChoiceQuestion instructions must be non-empty")
        count = len(self.criteria)
        if count < MIN_OPTIONS or count > MAX_OPTIONS:
            raise DecisionConfigError(
                f"ChoiceQuestion requires {MIN_OPTIONS}..{MAX_OPTIONS} options, got {count}"
            )
        normalized: dict[str, str] = {}
        for opt_key, desc in self.criteria.items():
            if not isinstance(opt_key, str) or not opt_key.strip() or opt_key != opt_key.strip():
                raise DecisionConfigError(
                    f"ChoiceQuestion option key {opt_key!r} must be non-empty without surrounding whitespace"
                )
            if not isinstance(desc, str):
                raise DecisionConfigError(
                    f"ChoiceQuestion option {opt_key!r} description must be a string"
                )
            normalized[opt_key] = desc
        object.__setattr__(self, "criteria", normalized)


@dataclass(frozen=True, slots=True)
class ScoreQuestion:
    """Ordered rubric question over 2..255 sequential levels (lowest -> highest)."""

    instructions: str
    criteria: Sequence[str]
    type: Literal["score"] = field(default="score", init=False)

    def __post_init__(self) -> None:
        if not self.instructions.strip():
            raise DecisionConfigError("ScoreQuestion instructions must be non-empty")
        if isinstance(self.criteria, (str, bytes)):
            raise DecisionConfigError(
                "ScoreQuestion criteria must be a sequence of level descriptions"
            )
        levels = tuple(self.criteria)
        count = len(levels)
        if count < MIN_OPTIONS or count > MAX_OPTIONS:
            raise DecisionConfigError(
                f"ScoreQuestion requires {MIN_OPTIONS}..{MAX_OPTIONS} levels, got {count}"
            )
        for idx, desc in enumerate(levels):
            if not isinstance(desc, str) or not desc.strip():
                raise DecisionConfigError(
                    f"ScoreQuestion level {idx} description must be non-empty"
                )
        object.__setattr__(self, "criteria", levels)


type DecisionQuestion = NoulQuestion | ChoiceQuestion | ScoreQuestion


def validate_questions(questions: Mapping[str, DecisionQuestion]) -> None:
    """Validate a batch of decision questions before sending an HTTP request."""
    if not questions:
        raise DecisionConfigError("Decision request must include at least one question")
    if len(questions) > MAX_QUESTIONS_PER_REQUEST:
        raise DecisionConfigError(
            f"Decision request exceeds max {MAX_QUESTIONS_PER_REQUEST} questions"
        )
    for key, question in questions.items():
        if not isinstance(key, str) or not QUESTION_KEY_PATTERN.match(key):
            raise DecisionConfigError(
                f"Invalid decision question key {key!r}: must match {QUESTION_KEY_PATTERN.pattern}"
            )
        if not isinstance(question, (NoulQuestion, ChoiceQuestion, ScoreQuestion)):
            raise DecisionConfigError(
                f"Question {key!r} has unsupported type {type(question).__name__}"
            )


def _check_unit_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number, got {type(value).__name__}")
    val = float(value)
    if not math.isfinite(val) or val < 0.0 or val > 1.0:
        raise ValueError(f"{label} must be finite and within [0, 1], got {val!r}")
    return val


@dataclass(frozen=True, slots=True)
class NoulAnswer:
    """Parsed answer for a ``noul`` (binary yes/no) question."""

    probability: float
    confidence: float | None = None
    type: Literal["noul"] = field(default="noul", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "probability",
            _check_unit_float(self.probability, "NoulAnswer.probability"),
        )
        if self.confidence is not None:
            object.__setattr__(
                self,
                "confidence",
                _check_unit_float(self.confidence, "NoulAnswer.confidence"),
            )

    @property
    def noul(self) -> float:
        """Alias for ``probability`` matching wire field naming."""
        return self.probability

    @property
    def effective_confidence(self) -> float:
        """Return server confidence when present, else distance-from-0.5 certainty."""
        if self.confidence is not None:
            return self.confidence
        return max(self.probability, 1.0 - self.probability)

    def as_bool(self, threshold: float = 0.5) -> bool:
        """Evaluate the calibrated probability against *threshold*."""
        return self.probability >= threshold


@dataclass(frozen=True, slots=True)
class ChoiceAnswer:
    """Parsed answer for a ``choice`` (categorical) question."""

    choice: str
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    type: Literal["choice"] = field(default="choice", init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.choice, str) or not self.choice:
            raise ValueError("ChoiceAnswer.choice must be a non-empty string")
        probs = {
            str(k): _check_unit_float(v, f"ChoiceAnswer.probabilities[{k!r}]")
            for k, v in self.probabilities.items()
        }
        object.__setattr__(self, "probabilities", probs)
        if self.confidence is not None:
            object.__setattr__(
                self,
                "confidence",
                _check_unit_float(self.confidence, "ChoiceAnswer.confidence"),
            )

    @property
    def effective_confidence(self) -> float:
        if self.confidence is not None:
            return self.confidence
        if self.choice in self.probabilities:
            return self.probabilities[self.choice]
        if self.probabilities:
            return max(self.probabilities.values())
        return 0.0


@dataclass(frozen=True, slots=True)
class ScoreAnswer:
    """Parsed answer for a ``score`` (ordered rubric) question."""

    score: float
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    legend: tuple[str, ...] = ()
    type: Literal["score"] = field(default="score", init=False)

    def __post_init__(self) -> None:
        if isinstance(self.score, bool) or not isinstance(self.score, (int, float)):
            raise ValueError(
                f"ScoreAnswer.score must be a number, got {type(self.score).__name__}"
            )
        val = float(self.score)
        if not math.isfinite(val):
            raise ValueError(f"ScoreAnswer.score must be finite, got {val!r}")
        object.__setattr__(self, "score", val)
        probs = {
            str(k): _check_unit_float(v, f"ScoreAnswer.probabilities[{k!r}]")
            for k, v in self.probabilities.items()
        }
        object.__setattr__(self, "probabilities", probs)
        if self.confidence is not None:
            object.__setattr__(
                self,
                "confidence",
                _check_unit_float(self.confidence, "ScoreAnswer.confidence"),
            )
        object.__setattr__(self, "legend", tuple(self.legend))

    @property
    def effective_confidence(self) -> float:
        if self.confidence is not None:
            return self.confidence
        if self.probabilities:
            return max(self.probabilities.values())
        return 0.0


type DecisionAnswer = NoulAnswer | ChoiceAnswer | ScoreAnswer


@dataclass(frozen=True, slots=True)
class DecisionResult:
    """Normalized result of one decision model evaluation pass."""

    model: str
    protocol: str
    answers: dict[str, DecisionAnswer]
    usage: RunUsage
    latency_ms: int

    def noul(self, key: str) -> NoulAnswer:
        answer = self.answers.get(key)
        if not isinstance(answer, NoulAnswer):
            raise DecisionResponseError(
                f"Expected noul answer for {key!r}, got {type(answer).__name__}",
                model=self.model,
                protocol=self.protocol,
            )
        return answer

    def choice(self, key: str) -> ChoiceAnswer:
        answer = self.answers.get(key)
        if not isinstance(answer, ChoiceAnswer):
            raise DecisionResponseError(
                f"Expected choice answer for {key!r}, got {type(answer).__name__}",
                model=self.model,
                protocol=self.protocol,
            )
        return answer

    def score(self, key: str) -> ScoreAnswer:
        answer = self.answers.get(key)
        if not isinstance(answer, ScoreAnswer):
            raise DecisionResponseError(
                f"Expected score answer for {key!r}, got {type(answer).__name__}",
                model=self.model,
                protocol=self.protocol,
            )
        return answer
