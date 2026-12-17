"""Conversation-history compaction via in-place handoff summary.

When the conversation exceeds ``agent_context_window_tokens`` x
``agent_context_compress_ratio``, the main agent summarizes the entire prior
history in place (same model, system prompt, tool schemas, and verbatim message
prefix for prompt-cache hits) into a single handoff ``CompactionPart`` message.

Two kmua invariants stay intact:
- only the pair-complete prefix before the last deferred (unresolved) tool call
  is compacted (a pending ask_user answer must still resolve);
- on a fresh user turn, the current user prompt is kept verbatim after the
  handoff summary so the model answers it immediately without re-asking;
- multimodal content is trimmed to ``agent_multimodal_max_items`` afterwards.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic_ai import Agent, ModelMessage
from pydantic_ai.messages import (
    MULTI_MODAL_CONTENT_TYPES,
    ModelRequest,
    RetryPromptPart,
    SystemPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.compaction._shared import (
    estimate_context_tokens,
    estimate_token_count,
)
from pydantic_ai_harness.compaction._summary import is_summary_part, summary_request

from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import trace


def find_deferred_tool_call_index(
    messages: Sequence[ModelMessage],
) -> int | None:
    """Find the index of the last message containing an unresolved (deferred) tool call.

    A tool call is deferred if it has no corresponding tool-return or retry-prompt.
    """
    call_positions: dict[str, int] = {}
    resolved_call_ids: set[str] = set()

    for idx, msg in enumerate(messages):
        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                call_positions[part.tool_call_id] = idx
            elif isinstance(part, (ToolReturnPart, RetryPromptPart)):
                if part.tool_call_id:
                    resolved_call_ids.add(part.tool_call_id)

    deferred_indices = [
        idx
        for call_id, idx in call_positions.items()
        if call_id not in resolved_call_ids
    ]
    if not deferred_indices:
        return None
    return max(deferred_indices)


def truncate_multimodal(
    messages: Sequence[ModelMessage],
    max_items: int,
) -> list[ModelMessage]:
    """Remove oldest multimodal content items first, preserving text content."""
    if max_items <= 0:
        return list(messages)

    total = 0
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                total += sum(
                    1
                    for item in part.content
                    if isinstance(item, MULTI_MODAL_CONTENT_TYPES)
                )
            elif isinstance(part, ToolReturnPart) and isinstance(
                part.content, MULTI_MODAL_CONTENT_TYPES
            ):
                total += 1

    to_remove = total - max_items
    if to_remove <= 0:
        return list(messages)

    result: list[ModelMessage] = list(messages)
    for i, msg in enumerate(result):
        if to_remove <= 0:
            break
        if not isinstance(msg, ModelRequest):
            continue

        new_parts = list(msg.parts)
        changed = False

        for j, part in enumerate(new_parts):
            if to_remove <= 0:
                break

            if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                new_content: list[UserContent] = []
                for item in part.content:
                    if to_remove > 0 and isinstance(item, MULTI_MODAL_CONTENT_TYPES):
                        new_content.append("[multimodal content removed]")
                        to_remove -= 1
                    else:
                        new_content.append(item)
                new_parts[j] = UserPromptPart(
                    content=new_content, timestamp=part.timestamp
                )
                changed = True
            elif isinstance(part, ToolReturnPart) and isinstance(
                part.content, MULTI_MODAL_CONTENT_TYPES
            ):
                new_parts[j] = ToolReturnPart(
                    tool_name=part.tool_name,
                    content="[multimodal content removed]",
                    tool_call_id=part.tool_call_id,
                    timestamp=part.timestamp,
                )
                changed = True
                to_remove -= 1

        if changed:
            result[i] = ModelRequest(parts=new_parts)

    return result


_USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "requests",
    "tool_calls",
)


def _usage_snapshot(usage: Any) -> dict[str, int]:
    return {field: int(getattr(usage, field, 0) or 0) for field in _USAGE_FIELDS}


def _usage_delta(before: dict[str, int], usage: Any) -> RunUsage:
    """Token usage added since the snapshot, as its own RunUsage object."""
    after = {field: int(getattr(usage, field, 0) or 0) for field in _USAGE_FIELDS}
    return RunUsage(
        input_tokens=max(0, after["input_tokens"] - before["input_tokens"]),
        output_tokens=max(0, after["output_tokens"] - before["output_tokens"]),
        cache_read_tokens=max(
            0, after["cache_read_tokens"] - before["cache_read_tokens"]
        ),
        cache_write_tokens=max(
            0, after["cache_write_tokens"] - before["cache_write_tokens"]
        ),
        requests=max(0, after["requests"] - before["requests"]),
        tool_calls=max(0, after["tool_calls"] - before["tool_calls"]),
    )


def _is_fresh_user_request(message: ModelMessage) -> bool:
    """True when `message` is a pure user prompt starting a new turn."""
    if not isinstance(message, ModelRequest):
        return False
    has_user_prompt = any(isinstance(p, UserPromptPart) for p in message.parts)
    has_tool_return = any(
        isinstance(p, (ToolReturnPart, RetryPromptPart)) for p in message.parts
    )
    return has_user_prompt and not has_tool_return


def _is_only_summary(messages: Sequence[ModelMessage]) -> bool:
    """True when `messages` already consists solely of a single handoff summary."""
    if len(messages) != 1:
        return False
    only = messages[0]
    return isinstance(only, ModelRequest) and bool(only.parts) and all(
        is_summary_part(p) for p in only.parts
    )


def _extract_system_prompts(messages: Sequence[ModelMessage]) -> list[SystemPromptPart]:
    """Preserve any explicit standing `SystemPromptPart`s from summarized messages."""
    parts: list[SystemPromptPart] = []
    for msg in messages:
        if isinstance(msg, ModelRequest):
            for part in msg.parts:
                if isinstance(part, SystemPromptPart):
                    parts.append(part)
    return parts


@dataclass
class _HandoffContext:
    model: Model
    deps: object | None
    usage: RunUsage


@dataclass
class InPlaceSummarizingCompaction:
    """In-place handoff summarizer running through the main agent itself.

    The summary request is built by the agent's graph from the same system
    prompt, tool schemas, and verbatim history as the conversation — a
    byte-identical cache prefix — plus the handoff instruction. Some
    OpenAI-compatible gateways reject ``tool_choice='none'``, so we use
    ``auto`` and abort before executing any tool call the model may still emit.
    """

    agent: Any = None

    async def _summarize(
        self,
        messages: list[ModelMessage],
        ctx: Any,
        *,
        previous_summary: str | None = None,
    ) -> str:
        if self.agent is None:
            raise RuntimeError("InPlaceSummarizingCompaction requires the main agent")
        instruction = app_config.agent_compaction_summary_instruction
        if previous_summary is not None:
            instruction = (
                f"{instruction}\n\n"
                "Incorporate the new messages above into the existing summary "
                "in <previous-summary> tags: MUST preserve all still-true "
                "information, MUST add new progress, decisions, and context, "
                "MUST move completed items out of In Progress, MUST update "
                "Next Steps, and MAY remove anything no longer relevant. "
                "Keep the same section format.\n\n"
                f"<previous-summary>\n{previous_summary}\n</previous-summary>"
            )
        instruction = (
            f"{instruction}\n\nDo not call any tools; reply directly with the summary."
        )
        # The summary run shares the conversation's usage object (`iter(usage=...)`
        # accumulates into it), so its own tokens are the difference around the call.
        usage_before = _usage_snapshot(ctx.usage)
        async with trace.trace_scope("compaction") as session:
            async with self.agent.iter(
                user_prompt=instruction,
                message_history=list(messages),
                deps=ctx.deps,
                model=ctx.model,
                model_settings=ModelSettings(tool_choice="auto"),
                usage=ctx.usage,
            ) as agent_run:
                async for node in agent_run:
                    if (
                        Agent.is_call_tools_node(node)
                        and node.model_response.tool_calls
                    ):
                        raise RuntimeError(
                            "compaction summary tried to call a tool; refusing to "
                            "execute it"
                        )
                    if Agent.is_end_node(node):
                        output = agent_run.result.output
                        text = output.strip() if isinstance(output, str) else ""
                        trace.mark_trace(
                            session,
                            usage=_usage_delta(usage_before, agent_run.usage),
                            output=text,
                        )
                        return text
        return ""


# Re-entrancy guard: the summary run goes through the main agent, whose
# ProcessHistory would call compact_history again in the same task. The
# ContextVar scopes the flag per task, so concurrent compactions from
# different chats stay independent.
_compacting_ctx: ContextVar[bool] = ContextVar("kmua_compacting", default=False)


async def compact_history(
    messages: Sequence[ModelMessage],
    model: Model | None,
    deps: object | None = None,
    agent: Any | None = None,
    usage: RunUsage | None = None,
) -> list[ModelMessage]:
    """Compact conversation history via a full in-place handoff summary.

    When estimated context tokens exceed ``agent_context_window_tokens`` x
    ``agent_context_compress_ratio``, the entire prior history (everything
    before an unresolved deferred tool call, and before the current fresh user
    prompt if one is at the tail) is summarized in place on the same model and
    prefix, replacing all prior messages with a single handoff summary.
    """
    if not messages:
        return []
    if _compacting_ctx.get():
        # Re-entrant call from the summary run's ProcessHistory (same task):
        # skip, the in-flight compaction is this call's own ancestor.
        return list(messages)

    result: list[ModelMessage] = list(messages)
    window = app_config.agent_context_window_tokens
    if (
        window > 0
        and app_config.agent_compaction_summarize
        and model is not None
        and agent is not None
    ):
        target = max(1, int(window * app_config.agent_context_compress_ratio))
        deferred_idx = find_deferred_tool_call_index(messages)
        prefix: list[ModelMessage] = (
            list(messages) if deferred_idx is None else list(messages[:deferred_idx])
        )
        tail: list[ModelMessage] = (
            [] if deferred_idx is None else list(messages[deferred_idx:])
        )

        estimated = estimate_context_tokens(prefix) if prefix else 0
        if prefix and estimated > target:
            if not tail and _is_fresh_user_request(prefix[-1]):
                to_summarize = prefix[:-1]
                current_turn: list[ModelMessage] = [prefix[-1]]
            else:
                to_summarize = prefix
                current_turn = []

            if to_summarize and not _is_only_summary(to_summarize):
                summarizer = InPlaceSummarizingCompaction(agent=agent)
                ctx = _HandoffContext(
                    model=model,
                    deps=deps,
                    usage=usage if usage is not None else RunUsage(),
                )
                token = _compacting_ctx.set(True)
                try:
                    summary = await summarizer._summarize(to_summarize, ctx)
                except Exception as e:
                    logger.error(
                        f"compact_history failed: {e.__class__.__name__} - {e}"
                    )
                    summary = ""
                finally:
                    _compacting_ctx.reset(token)

                if summary:
                    standing_parts = _extract_system_prompts(to_summarize)
                    standing: list[ModelMessage] = (
                        [ModelRequest(parts=standing_parts)] if standing_parts else []
                    )
                    handoff_msg = summary_request(
                        summary, created_at=datetime.now(UTC)
                    )
                    result = [*standing, handoff_msg, *current_turn, *tail]
                    after_est = estimate_token_count(result)
                    logger.info(
                        f"compaction: handoff summarized {len(messages)} -> "
                        f"{len(result)} messages ({estimated} -> ~{after_est} "
                        f"est. tokens, target={target})"
                    )
                else:
                    logger.warning(
                        "compaction: handoff summary returned empty; keeping history unchanged"
                    )

    if app_config.agent_multimodal_max_items > 0:
        result = truncate_multimodal(result, app_config.agent_multimodal_max_items)
    return result


__all__ = [
    "InPlaceSummarizingCompaction",
    "compact_history",
    "find_deferred_tool_call_index",
    "truncate_multimodal",
]
