"""Agent safety helpers: credential masking and per-run usage ceilings.

Secret masking is built on the pydantic-ai-harness guardrail detectors: vendor
API keys, tokens, and whole private-key blocks are rewritten out of text
before they reach the model (tool returns) or the chat (reply). Redaction
rather than refusal is deliberate - the run keeps working, the secret just
never enters the model context or message history. User input is deliberately
left untouched.

Usage ceilings are pydantic-ai ``UsageLimits``, applied to every main-agent
run so a runaway tool-call loop or an over-long task fails fast instead of
burning tokens.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import Iterator
from contextvars import ContextVar, Token
from datetime import timedelta
from pathlib import Path
from typing import Any

from pydantic_ai import ModelResponse, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.messages import TextPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness.compaction import ClampOversizedMessages, WarnNearLimits
from pydantic_ai_harness.guardrails import (
    GuardrailResult,
    OutputGuardrail,
    ToolGuardrail,
    ToolResultInfo,
)
from pydantic_ai_harness.guardrails.detectors import for_text, redact_secrets
from pydantic_ai_harness.tool_output_limits import (
    Action,
    Band,
    LocalFileOverflowStore,
    Spill,
    ToolOutputLimits,
    Truncate,
)

from kmua.config import app_config
from kmua.logger import logger

from .model_log import ModelActivityLog
from .state import drain_steering
from .trace import AgentTraceCapability, note_steering

_scrub_text_output = for_text(redact_secrets, on_other="allow")

# The model must not refuse a request with a bare "我不接"/"不接". Only match
# when the phrase ends its clause (optionally with a sentence-final particle
# and punctuation) so compounds like "不接受"/"不接触" are left alone.
_REFUSAL_RE = re.compile(r"(?:我)?不接[了啦咯喽嘛呀啊哦呢吧哈哟呗么呐的]*(?=$|[^\w])")
_REFUSAL_RETRY_MESSAGE = (
    "**警告**：你的上一条输出使用了被严厉禁止的拒绝措辞(.不接.)，已被强制拦截并作废，"
    "不会发送给用户。这是一次惩罚性重试。"
    "不要复用原句，也不要再使用任何类似的机械拒绝说法；"
    "请换一种更自然、更说人话、更符合你的角色设定的方式重述你的回应。"
)


def contains_refusal(text: str) -> bool:
    """True when *text* contains a standalone clause-ending refusal phrase."""
    return _REFUSAL_RE.search(text) is not None


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def _response_contains_refusal(response: ModelResponse) -> bool:
    for part in response.parts:
        if isinstance(part, TextPart):
            if part.content and contains_refusal(part.content):
                return True
        elif isinstance(part, ToolCallPart):
            if any(
                contains_refusal(text) for text in _iter_strings(part.args_as_dict())
            ):
                return True
    return False


class RefusalInterception(AbstractCapability[Any]):
    """Reject a model response whose text or tool arguments refuse a request.

    Runs in `after_model_request`, before the response reaches the chat or any
    tool executes, and raises `ModelRetry` so the model rewrites its reply with
    the correction in view.
    """

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        if not _response_contains_refusal(response):
            return response
        logger.warning(
            "Intercepted refusal wording in model output for user "
            f"{getattr(ctx.deps, 'user_id', None)} in chat "
            f"{getattr(ctx.deps, 'chat_id', None)}; retrying"
        )
        raise ModelRetry(_REFUSAL_RETRY_MESSAGE)


def scrub_tool_result(info: ToolResultInfo) -> GuardrailResult:
    """Redact credentials from a tool return before the model sees it.

    Only text returns are rewritten; a structured return (or a binary one) is
    left untouched, since substituting a string for it would change its type.
    """
    if not app_config.agent_secret_masking or not isinstance(info.result, str):
        return GuardrailResult.allow()
    return redact_secrets(info.result)


def scrub_output(output: object) -> GuardrailResult:
    """Redact credentials from the agent reply before it reaches the chat."""
    if not app_config.agent_secret_masking:
        return GuardrailResult.allow()
    return _scrub_text_output(output)


def build_usage_limits() -> UsageLimits | None:
    """Per-run usage ceilings for the main agent; 0/None disables a limit."""
    limits = UsageLimits(
        request_limit=app_config.agent_usage_request_limit or None,
        tool_calls_limit=app_config.agent_usage_tool_calls_limit or None,
        total_tokens_limit=app_config.agent_usage_total_tokens_limit or None,
    )
    if (
        limits.request_limit is None
        and limits.tool_calls_limit is None
        and limits.total_tokens_limit is None
    ):
        return None
    return limits


def build_tool_output_limits() -> ToolOutputLimits | None:
    """Tool-return reduction for the main agent; None when disabled.
    Spill mode registers the harness's read_tool_result tool for paging the
    original payload back; truncation-only mode never spills. The store is
    session-scoped, so handles are only readable from their own conversation.
    """
    over = app_config.agent_tool_output_limit
    if over <= 0:
        return None
    truncate = Truncate(max_chars=app_config.agent_tool_output_max_chars)
    if app_config.agent_tool_output_spill:
        inner = LocalFileOverflowStore(
            base_dir=app_config.cachedir / "overflow",
            cleanup_after=timedelta(hours=6),
        )
        store: _SessionScopedOverflowStore | None = _SessionScopedOverflowStore(inner)
        action: Action = Spill(then=truncate)
    else:
        store = None
        action = truncate
    return ToolOutputLimits(
        bands=[Band(over=over, action=action)],
        strip_ansi=True,
        store=store,
    )


# Spill payloads follow the conversation lifecycle: written under the current
# (chat, user) session prefix, unreadable from any other session, deleted by
# /forget.
_spill_session_ctx: ContextVar[str | None] = ContextVar(
    "kmua_spill_session", default=None
)


def set_spill_session(session: str) -> Token[str | None]:
    """Bind the current task's spill session (set by the runner around runs)."""
    return _spill_session_ctx.set(session)


def reset_spill_session(token: Token[str | None]) -> None:
    _spill_session_ctx.reset(token)


class _SessionScopedOverflowStore:
    """OverflowStore that scopes every payload to the current session.

    ``write`` prefixes the harness-generated key with the session, so handles
    carry their session; ``read`` rejects handles outside the current
    session's prefix. Both require a bound session: unbound access is
    refused, never unscoped, so no payload can be written or read without an
    owner.
    """

    def __init__(self, inner: LocalFileOverflowStore) -> None:
        self._inner = inner

    async def write(self, key: str, data: bytes) -> str:
        session = _spill_session_ctx.get()
        if not session:
            raise OSError("spill write requires a bound session")
        return await self._inner.write(f"{session}/{key}", data)

    async def read(self, handle: str) -> bytes:
        session = _spill_session_ctx.get()
        if not session:
            raise OSError("spill read requires a bound session")
        if not handle.startswith(f"{session}/"):
            raise OSError(f"handle {handle!r} is not in this session")
        return await self._inner.read(handle)


async def delete_spill_session(session: str) -> None:
    """Delete every spilled payload bound to a session (/forget clears the
    conversation, so its spills must go with it)."""
    target = _session_spill_dir(session)
    if target is None:
        return
    await asyncio.to_thread(shutil.rmtree, target, True)


async def clear_all_spills() -> int:
    """Delete every spilled payload directory (all sessions); returns the
    number of sessions cleared. For post-upgrade resets."""
    store = build_tool_output_limits()
    if store is None or not isinstance(store.store, _SessionScopedOverflowStore):
        return 0
    base_dir = store.store._inner.base_dir
    if base_dir is None or not base_dir.exists():
        return 0

    def _clear_sync() -> int:
        count = 0
        for child in base_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
                count += 1
        return count

    return await asyncio.to_thread(_clear_sync)


def _session_spill_dir(session: str) -> Path | None:
    store = build_tool_output_limits()
    if store is None or not isinstance(store.store, _SessionScopedOverflowStore):
        return None
    base_dir = store.store._inner.base_dir
    if base_dir is None:
        return None
    return base_dir / session


def _clamp_max_part_tokens() -> int:
    """Single-part clamp threshold: a fraction of the context window, so a
    smaller-window model tightens the guard automatically. Falls back to a
    fixed 50k when the window is unset (compaction disabled)."""
    window = app_config.agent_context_window_tokens
    if window > 0:
        return max(1, int(window * app_config.agent_clamp_max_part_ratio))
    return 50_000


class SteeringInjection(AbstractCapability[Any]):
    """Deliver queued user interjections through the official pending-message
    queue.

    ``RunContext.enqueue`` with the default ``asap`` priority is drained by
    pydantic-ai's auto-injected PendingMessageDrainCapability: into the very
    next model request, or - when the agent would otherwise end - through a
    redirected request in the SAME run. Quotas, timeout and usage counters
    therefore stay continuous across interjections; nothing is cancelled and
    no follow-up run is spawned.
    """

    async def before_model_request(
        self,
        ctx: RunContext[Any],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        if getattr(ctx.deps, "is_scheduled_run", False):
            return request_context
        pending = drain_steering(ctx.deps.chat_id, ctx.deps.user_id)
        if not pending:
            return request_context
        for text in pending:
            ctx.enqueue(text, priority="asap")
        note_steering(pending)
        logger.info(
            f"Queued {len(pending)} steering message(s) into the run for "
            f"user {ctx.deps.user_id} in chat {ctx.deps.chat_id}"
        )
        return request_context


def build_agent_capabilities(history_processor: Any) -> list[Any]:
    """Assemble the main agent's capabilities from config.

    ``ProcessHistory`` is always present; the safety capabilities follow the
    ``agent_secret_masking`` / ``agent_tool_output_limit`` switches; spill
    mode registers the harness's read_tool_result tool.
    """
    caps: list[Any] = [
        ProcessHistory(history_processor),
        ModelActivityLog(),
        AgentTraceCapability(),
        SteeringInjection(),
        RefusalInterception(),
    ]
    if app_config.agent_secret_masking:
        caps.append(ToolGuardrail(result_guard=scrub_tool_result))
        caps.append(OutputGuardrail(guard=scrub_output))
    limits = build_tool_output_limits()
    if limits is not None:
        caps.append(limits)
    # Runaway-generation guard: clamp a single oversized response text or
    # tool-call args before the next request can exceed the context cap.
    caps.append(ClampOversizedMessages(max_part_tokens=_clamp_max_part_tokens()))
    # Warn the model to wrap up as explicit usage ceilings approach, so a
    # long task concludes instead of being hard-cut by UsageLimits. With no
    # configured ceiling the capability is omitted entirely.
    if (
        app_config.agent_usage_request_limit
        or app_config.agent_usage_total_tokens_limit
    ):
        caps.append(
            WarnNearLimits(
                max_iterations=app_config.agent_usage_request_limit or None,
                max_total_tokens=app_config.agent_usage_total_tokens_limit or None,
            )
        )
    return caps


__all__ = [
    "RefusalInterception",
    "build_agent_capabilities",
    "build_tool_output_limits",
    "build_usage_limits",
    "contains_refusal",
    "scrub_output",
    "scrub_tool_result",
]
