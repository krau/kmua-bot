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
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from pydantic_ai import Agent, ModelMessage
from pydantic_ai.messages import (
    MULTI_MODAL_CONTENT_TYPES,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.compaction._shared import (
    estimate_context_tokens,
    estimate_token_count,
)
from pydantic_ai_harness.compaction._summary import is_summary_part, summary_request

from kmua.common.memory_store import memttlcache
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import cache_ttl, state, trace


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


_COLD_TOOL_RETURN_MAX_CHARS = 500
_COLD_PRUNE_NOTICE = (
    "Earlier conversation turns were automatically omitted after a long idle "
    "period to keep context compact. Continue naturally using the remaining "
    "recent turns and any injected long-term memories."
)


def _normalize_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def last_history_activity(messages: Sequence[ModelMessage]) -> datetime | None:
    """Return the most recent UTC timestamp recorded anywhere in *messages*."""
    for msg in reversed(messages):
        ts = _normalize_utc(getattr(msg, "timestamp", None))
        if ts is not None:
            return ts
        for part in reversed(getattr(msg, "parts", ())):
            ts = _normalize_utc(getattr(part, "timestamp", None))
            if ts is not None:
                return ts
            meta = getattr(part, "metadata", None)
            if isinstance(meta, dict):
                ts = _normalize_utc(meta.get("created_at"))
                if ts is not None:
                    return ts
    return None


def _strip_all_multimodal(
    messages: Sequence[ModelMessage],
) -> tuple[list[ModelMessage], bool]:
    """Replace all multimodal items in *messages* with text placeholders."""
    result: list[ModelMessage] = []
    any_changed = False
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            result.append(msg)
            continue
        new_parts = list(msg.parts)
        msg_changed = False
        for idx, part in enumerate(new_parts):
            if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                new_content: list[UserContent] = []
                part_changed = False
                for item in part.content:
                    if isinstance(item, MULTI_MODAL_CONTENT_TYPES):
                        new_content.append("[multimodal content removed]")
                        part_changed = True
                    else:
                        new_content.append(item)
                if part_changed:
                    new_parts[idx] = replace(part, content=new_content)
                    msg_changed = True
            elif isinstance(part, ToolReturnPart) and isinstance(
                part.content, MULTI_MODAL_CONTENT_TYPES
            ):
                new_parts[idx] = replace(part, content="[multimodal content removed]")
                msg_changed = True
        if msg_changed:
            result.append(replace(msg, parts=new_parts))
            any_changed = True
        else:
            result.append(msg)
    return result, any_changed


def _fold_large_tool_returns(
    messages: Sequence[ModelMessage], *, max_chars: int = _COLD_TOOL_RETURN_MAX_CHARS
) -> tuple[list[ModelMessage], bool]:
    """Replace oversized text tool returns with a compact placeholder."""
    result: list[ModelMessage] = []
    any_changed = False
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            result.append(msg)
            continue
        new_parts = list(msg.parts)
        msg_changed = False
        for idx, part in enumerate(new_parts):
            if (
                isinstance(part, ToolReturnPart)
                and isinstance(part.content, str)
                and len(part.content) > max_chars
            ):
                new_parts[idx] = replace(
                    part,
                    content=(
                        f"[previous {part.tool_name} output omitted: "
                        f"{len(part.content)} chars]"
                    ),
                )
                msg_changed = True
        if msg_changed:
            result.append(replace(msg, parts=new_parts))
            any_changed = True
        else:
            result.append(msg)
    return result, any_changed


def _is_turn_start(message: ModelMessage) -> bool:
    if not isinstance(message, ModelRequest):
        return False
    has_tool_return = any(
        isinstance(p, (ToolReturnPart, RetryPromptPart)) for p in message.parts
    )
    if has_tool_return:
        return False
    return any(
        isinstance(p, UserPromptPart) or is_summary_part(p) for p in message.parts
    )


def _split_into_turns(messages: Sequence[ModelMessage]) -> list[list[ModelMessage]]:
    """Group messages into protocol-valid turns so tool call/return pairs never split."""
    turns: list[list[ModelMessage]] = []
    current: list[ModelMessage] = []
    for msg in messages:
        if current and _is_turn_start(msg):
            turns.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        turns.append(current)
    return turns


def _reset_response_usage(messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    """Clear stale provider usage anchors on retained responses after pruning."""
    out: list[ModelMessage] = []
    for msg in messages:
        if isinstance(msg, ModelResponse):
            out.append(replace(msg, usage=RequestUsage()))
        else:
            out.append(msg)
    return out


def prune_cold_history(
    messages: Sequence[ModelMessage],
    *,
    now: datetime | None = None,
    idle_seconds: int | None = None,
    max_tokens: int | None = None,
) -> tuple[list[ModelMessage], bool]:
    """Zero-LLM pruning for stale histories whose provider prompt cache is cold.

    When a conversation has been idle for at least ``idle_seconds`` and its
    estimated context size exceeds ``max_tokens``, strip old multimodal blobs,
    fold large historical tool outputs, and drop oldest complete turns until
    within budget. Active (warm) conversations are returned untouched.
    """
    if not messages or _is_only_summary(messages):
        return list(messages), False

    effective_idle = (
        app_config.agent_cold_history_idle_seconds
        if idle_seconds is None
        else idle_seconds
    )
    effective_max = (
        app_config.agent_cold_history_max_tokens
        if max_tokens is None
        else max_tokens
    )
    if effective_idle <= 0 or effective_max <= 0:
        return list(messages), False

    last_ts = last_history_activity(messages)
    if last_ts is None:
        return list(messages), False

    current_time = now if now is not None else datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)
    if (current_time - last_ts).total_seconds() < effective_idle:
        return list(messages), False

    before_tokens = estimate_context_tokens(messages)
    if before_tokens <= effective_max:
        return list(messages), False

    pruned, stripped_media = _strip_all_multimodal(messages)
    changed = stripped_media

    turns = _split_into_turns(pruned)
    if len(turns) > 1:
        folded_older: list[list[ModelMessage]] = []
        for turn in turns[:-1]:
            folded_turn, turn_changed = _fold_large_tool_returns(turn)
            folded_older.append(folded_turn)
            changed = changed or turn_changed
        turns = [*folded_older, turns[-1]]

    deferred_idx = find_deferred_tool_call_index(pruned)
    min_kept_turns = 1
    if deferred_idx is not None:
        # Keep the turn containing the unresolved deferred call (and anything after it).
        seen = 0
        for turn_idx, turn in enumerate(turns):
            seen += len(turn)
            if seen > deferred_idx:
                min_kept_turns = max(1, len(turns) - turn_idx)
                break

    dropped_turns: list[ModelMessage] = []
    flat = [msg for turn in turns for msg in turn]
    while len(turns) > min_kept_turns and estimate_token_count(flat) > effective_max:
        dropped_turns.extend(turns.pop(0))
        changed = True
        flat = [msg for turn in turns for msg in turn]

    # If the remaining turn(s) still exceed budget, fold large tool returns there too.
    if estimate_token_count(flat) > effective_max:
        folded_flat, folded_last = _fold_large_tool_returns(flat)
        if folded_last:
            flat = folded_flat
            changed = True

    if dropped_turns:
        standing_parts = _extract_system_prompts(dropped_turns)
        prefix: list[ModelMessage] = (
            [ModelRequest(parts=standing_parts)] if standing_parts else []
        )
        first_is_summary = (
            bool(flat)
            and isinstance(flat[0], ModelRequest)
            and any(is_summary_part(p) for p in flat[0].parts)
        )
        if not first_is_summary:
            prefix.append(summary_request(_COLD_PRUNE_NOTICE, created_at=current_time))
        flat = [*prefix, *flat]

    if not changed:
        return list(messages), False

    return _reset_response_usage(flat), True


async def load_conversation_history(
    chat_id: int,
    user_id: int,
    *,
    persist_pruned: bool = True,
    model_spec: str | None = None,
) -> list[ModelMessage]:
    """Load cached conversation history, applying cold-cache pruning when stale."""
    raw = await memttlcache.get(state.history_key(chat_id, user_id), [])
    history: list[ModelMessage] = list(raw) if raw else []
    if not history:
        return []
    effective_spec = (
        model_spec
        or await memttlcache.get(state.chat_model_override_key(chat_id, "main"))
        or app_config.agent_model
    )
    idle_seconds, idle_reason = await cache_ttl.resolve_cold_history_idle_seconds(
        effective_spec
    )
    pruned, did_prune = prune_cold_history(history, idle_seconds=idle_seconds)
    if did_prune:
        cache_ttl.invalidate_session(chat_id, user_id)
        before_tokens = estimate_context_tokens(history)
        after_tokens = estimate_token_count(pruned)
        logger.info(
            f"cold-cache prune: chat={chat_id} user={user_id} "
            f"{len(history)} -> {len(pruned)} messages "
            f"({before_tokens} -> ~{after_tokens} est. tokens, "
            f"idle_threshold={idle_seconds}s [{idle_reason}])"
        )
        if persist_pruned:
            try:
                await memttlcache.set(
                    state.history_key(chat_id, user_id),
                    pruned,
                    ttl=app_config.cachettl_agent_history,
                )
            except Exception as e:
                logger.warning(
                    f"Failed to persist cold-pruned history for chat {chat_id} "
                    f"user {user_id}: {e.__class__.__name__} - {e}"
                )
    return pruned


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
        chat_id = getattr(ctx.deps, "chat_id", None)
        user_id = getattr(ctx.deps, "user_id", None)
        async with trace.trace_scope(
            "compaction",
            chat_id=chat_id if isinstance(chat_id, int) else None,
            user_id=user_id if isinstance(user_id, int) else None,
        ) as session:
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
            trace.mark_trace(
                session,
                usage=_usage_delta(usage_before, ctx.usage),
                status="error",
                error=RuntimeError("compaction finished without reaching an end node"),
            )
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
    *,
    force: bool = False,
) -> list[ModelMessage]:
    """Compact conversation history via a full in-place handoff summary.

    When estimated context tokens exceed ``agent_context_window_tokens`` x
    ``agent_context_compress_ratio`` (or unconditionally when ``force=True``,
    used by post-exhaustion warm compaction), the entire prior history
    (everything before an unresolved deferred tool call, and before the current
    fresh user prompt if one is at the tail) is summarized in place on the same
    model and prefix, replacing all prior messages with a single handoff summary.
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
        (force or window > 0)
        and app_config.agent_compaction_summarize
        and model is not None
        and agent is not None
    ):
        target = (
            max(1, int(window * app_config.agent_context_compress_ratio))
            if window > 0
            else 0
        )
        deferred_idx = find_deferred_tool_call_index(messages)
        prefix: list[ModelMessage] = (
            list(messages) if deferred_idx is None else list(messages[:deferred_idx])
        )
        tail: list[ModelMessage] = (
            [] if deferred_idx is None else list(messages[deferred_idx:])
        )

        estimated = estimate_context_tokens(prefix) if prefix else 0
        if prefix and (force or estimated > target):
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
                        f"est. tokens, target={target}, force={force})"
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
    "last_history_activity",
    "load_conversation_history",
    "prune_cold_history",
    "truncate_multimodal",
]
