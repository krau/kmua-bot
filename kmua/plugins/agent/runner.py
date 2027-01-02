import asyncio
import re
from collections import Counter
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pydantic_ai
import pyrogram
from pydantic_ai import (
    Agent,
    UserContent,
)
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.compaction._shared import estimate_context_tokens
from pyrogram.client import Client as PyrogramClient
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua.common.memory_store import memstore, memttlcache
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.i18n import i18n
from kmua.logger import logger
from kmua.plugins.agent import (
    cache_ttl,
    datatype,
    provider,
    quota,
    safety,
    state,
    trace,
)
from kmua.plugins.agent.cache_stats import cache_stats_from_usage, log_run_cache_stats
from kmua.plugins.agent.datatype import AskUserOutput, EndTurn
from kmua.plugins.agent.history import (
    _is_only_summary,
    compact_history,
    last_history_activity,
)
from kmua.plugins.agent.output import TypingKeepAlive, reply_output
from kmua.plugins.agent.prompt import (
    check_needs_multimodal,
    transcribe_multimodal_content,
    transcribe_multimodal_history,
)
from kmua.plugins.agent.whitelist import is_chat_allowed


async def get_chat_model_override(chat_id: int, role: str = "main") -> str | None:
    return await memttlcache.get(state.chat_model_override_key(chat_id, role))


async def set_chat_model_override(
    chat_id: int, model_spec: str | None, role: str = "main"
) -> None:
    """Set the per-chat model override for the given role; None clears it."""
    key = state.chat_model_override_key(chat_id, role)
    if model_spec is None:
        await memttlcache.delete(key)
    else:
        await memttlcache.set(key, model_spec)


async def get_chat_prompt_override(chat_id: int) -> str | None:
    return await memttlcache.get(state.chat_prompt_override_key(chat_id))


async def set_chat_prompt_override(chat_id: int, prompt: str | None) -> None:
    """Set the per-chat system prompt override; None clears it."""
    key = state.chat_prompt_override_key(chat_id)
    if prompt is None:
        await memttlcache.delete(key)
    else:
        await memttlcache.set(key, prompt)


_COMMUNICATIVE_TOOLS = frozenset(
    {"tg", "send_sticker", "send_anime_photo", "image_ops"}
)
_NON_MESSAGING_TG_METHODS = frozenset({"blockUser", "giveGift"})
_TG_CAPTION_METHODS = frozenset(
    {"sendPhoto", "sendDocument", "sendAudio", "sendVideo", "sendVoice", "sendAnimation"}
)


def _tool_return_succeeded(content: Any) -> bool:
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith("Error:") or '"success": false' in stripped.lower():
            return False
        if stripped.startswith("Failed"):
            return False
    return True


_DEDUP_STRIP_RE = re.compile(r"[\s\W_]+")


def _normalize_for_dedup(text: str) -> str:
    """Normalize text for duplicate-reply checks by ignoring whitespace and punctuation."""
    stripped = _DEDUP_STRIP_RE.sub("", text.casefold())
    if stripped:
        return stripped
    return "".join(text.split())


def _tg_send_message_for_chat(part: Any, current_chat_id: int) -> str:
    """Extract `tg.sendMessage` text targeted at `current_chat_id`, else empty."""
    args_dict = (
        part.args_as_dict()
        if hasattr(part, "args_as_dict")
        else (part.args if isinstance(getattr(part, "args", None), dict) else {})
    )
    if not isinstance(args_dict, dict) or args_dict.get("method") != "sendMessage":
        return ""
    params = args_dict.get("params")
    if not isinstance(params, dict):
        return ""
    raw_target = params.get("chat_id")
    if raw_target is not None:
        try:
            if int(raw_target) != current_chat_id:
                return ""
        except (TypeError, ValueError):
            return ""
    text = params.get("text")
    return str(text).strip() if text else ""


def _collect_current_chat_sent_texts(
    full_output_parts: Sequence[str],
    new_messages: Sequence[ModelMessage],
    current_chat_id: int,
) -> list[str]:
    """Collect all text already delivered to `current_chat_id` in this run."""
    tg_candidates: dict[str, str] = {}
    for msg in new_messages:
        for part in getattr(msg, "parts", ()):
            if (
                getattr(part, "part_kind", None) == "tool-call"
                and getattr(part, "tool_name", None) == "tg"
            ):
                call_id = getattr(part, "tool_call_id", None)
                if isinstance(call_id, str) and call_id:
                    text = _tg_send_message_for_chat(part, current_chat_id)
                    if text:
                        tg_candidates[call_id] = text

    succeeded_ids: set[str] = set()
    if tg_candidates:
        for msg in new_messages:
            for part in getattr(msg, "parts", ()):
                if getattr(part, "part_kind", None) != "tool-return":
                    continue
                call_id = getattr(part, "tool_call_id", None)
                if call_id in tg_candidates and _tool_return_succeeded(
                    getattr(part, "content", None)
                ):
                    succeeded_ids.add(call_id)

    delivered = [p for p in full_output_parts if isinstance(p, str) and p.strip()]
    for call_id, text in tg_candidates.items():
        if call_id in succeeded_ids:
            delivered.append(text)
    return delivered


def _is_duplicate_final_output(
    output: str,
    delivered_texts: Sequence[str],
) -> bool:
    """True when `output` merely repeats text already delivered to this chat.

    Catches punctuation tweaks (e.g. an added comma after `tg.sendMessage`) and
    concatenated recaps of earlier direct text + `tg.sendMessage` bubbles while
    still allowing genuinely new follow-up lines through.
    """
    norm_out = _normalize_for_dedup(output)
    if not norm_out or not delivered_texts:
        return False

    norm_delivered: list[str] = []
    delivered_units: set[str] = set()
    for item in delivered_texts:
        norm_item = _normalize_for_dedup(item)
        if not norm_item:
            continue
        norm_delivered.append(norm_item)
        delivered_units.add(norm_item)
        for line in item.splitlines():
            norm_line = _normalize_for_dedup(line)
            if norm_line:
                delivered_units.add(norm_line)

    if not norm_delivered:
        return False
    if norm_out in delivered_units:
        return True

    combined = "".join(norm_delivered)
    if norm_out == combined:
        return True

    out_lines = [
        norm_line
        for line in output.splitlines()
        if (norm_line := _normalize_for_dedup(line))
    ]
    if out_lines and all(line in delivered_units for line in out_lines):
        return True

    if len(norm_out) >= 4 and norm_out in combined:
        return True

    return False


def _tg_call_text(part: Any) -> str:
    """Extract user-visible text from a `tg` tool-call part, or empty string."""
    args_dict = (
        part.args_as_dict()
        if hasattr(part, "args_as_dict")
        else (part.args if isinstance(getattr(part, "args", None), dict) else {})
    )
    if not isinstance(args_dict, dict):
        return ""
    method = args_dict.get("method")
    params = args_dict.get("params")
    if not isinstance(params, dict):
        return ""
    if method == "sendMessage":
        text = params.get("text")
        return str(text).strip() if text else ""
    if method in _TG_CAPTION_METHODS:
        caption = params.get("caption")
        return str(caption).strip() if caption else ""
    if method == "sendPoll":
        question = params.get("question")
        return f"[Poll] {str(question).strip()}" if question else ""
    return ""


def _collect_delivered_output(
    full_output_parts: Sequence[str],
    new_messages: Sequence[ModelMessage],
) -> str:
    """Collect all user-visible text delivered in this run in chronological order.

    Covers both direct text outputs (delivered via `reply_output`) and text sent
    through successful `tg` tool calls (`sendMessage`, media captions, polls).
    """
    tg_candidates: dict[str, str] = {}
    for msg in new_messages:
        for part in getattr(msg, "parts", ()):
            if getattr(part, "part_kind", None) != "tool-call":
                continue
            if getattr(part, "tool_name", None) != "tg":
                continue
            call_id = getattr(part, "tool_call_id", None)
            if not isinstance(call_id, str) or not call_id:
                continue
            text = _tg_call_text(part)
            if text:
                tg_candidates[call_id] = text

    succeeded_tg_texts: dict[str, str] = {}
    if tg_candidates:
        for msg in new_messages:
            for part in getattr(msg, "parts", ()):
                if getattr(part, "part_kind", None) != "tool-return":
                    continue
                call_id = getattr(part, "tool_call_id", None)
                if call_id not in tg_candidates:
                    continue
                if _tool_return_succeeded(getattr(part, "content", None)):
                    succeeded_tg_texts[call_id] = tg_candidates[call_id]

    remaining_direct: Counter[str] = Counter(
        p for p in full_output_parts if isinstance(p, str) and p.strip()
    )
    collected: list[str] = []
    for msg in new_messages:
        for part in getattr(msg, "parts", ()):
            kind = getattr(part, "part_kind", None)
            if kind == "text":
                content = getattr(part, "content", None)
                if isinstance(content, str) and remaining_direct.get(content, 0) > 0:
                    collected.append(content.strip())
                    remaining_direct[content] -= 1
            elif kind == "tool-call":
                call_id = getattr(part, "tool_call_id", None)
                if isinstance(call_id, str) and call_id in succeeded_tg_texts:
                    collected.append(succeeded_tg_texts.pop(call_id))

    for part_text in full_output_parts:
        if isinstance(part_text, str) and remaining_direct.get(part_text, 0) > 0:
            collected.append(part_text.strip())
            remaining_direct[part_text] -= 1

    return "\n\n".join(p for p in collected if p)


def _spoke_via_tool(new_messages: list[ModelMessage]) -> bool:
    """True when at least one communicative tool call succeeded in `new_messages`."""
    candidate_ids: set[str] = set()
    for msg in new_messages:
        for part in getattr(msg, "parts", ()):
            if getattr(part, "part_kind", None) != "tool-call":
                continue
            tool_name = getattr(part, "tool_name", None)
            if tool_name not in _COMMUNICATIVE_TOOLS:
                continue
            if tool_name == "tg":
                args_dict = (
                    part.args_as_dict()
                    if hasattr(part, "args_as_dict")
                    else (part.args if isinstance(getattr(part, "args", None), dict) else {})
                )
                if args_dict.get("method") in _NON_MESSAGING_TG_METHODS:
                    continue
            call_id = getattr(part, "tool_call_id", None)
            if isinstance(call_id, str) and call_id:
                candidate_ids.add(call_id)
    if not candidate_ids:
        return False
    for msg in new_messages:
        for part in getattr(msg, "parts", ()):
            if getattr(part, "part_kind", None) != "tool-return":
                continue
            if getattr(part, "tool_call_id", None) not in candidate_ids:
                continue
            content = getattr(part, "content", None)
            if isinstance(content, str):
                stripped = content.strip()
                if stripped.startswith("Error:") or '"success": false' in stripped.lower():
                    continue
                if stripped.startswith("Failed"):
                    continue
            return True
    return False


class QuotaExhaustedError(RuntimeError):
    """Raised by `run_agent(raise_on_error=True)` when quota is exhausted."""


@asynccontextmanager
async def _iter_with_spill_session(
    agi: Agent[Any, Any],
    *,
    chat_id: int,
    user_id: int,
    model: Any,
    model_settings: Any,
    user_prompt: Any,
    instructions: Any,
    message_history: Any,
    deps: Any,
    usage_limits: Any,
    allow_interjection: bool = True,
):
    """Run agi.iter with the current (chat, user) bound as the spill session,
    so spilled tool outputs are scoped to this conversation."""
    token = safety.set_spill_session(f"{chat_id}_{user_id}")
    try:
        async with agi.iter(
            model=model,
            model_settings=model_settings,
            user_prompt=user_prompt,
            instructions=instructions,
            message_history=message_history,
            deps=deps,
            usage_limits=usage_limits,
        ) as agent_run:
            # Interjections enqueue straight into this run (see
            # state.get_active_run), so the pending-message drain delivers
            # them on the next model request without a hook round-trip.
            if allow_interjection:
                state.register_active_run(chat_id, user_id, agent_run)
            yield agent_run
    finally:
        if allow_interjection:
            state.unregister_active_run(chat_id, user_id)
        safety.reset_spill_session(token)


_COVERAGE_MAX_MEDIA = 256
_WARM_COMPACTION_TIMEOUT_SECONDS = 60.0
_warm_compaction_tasks: set[asyncio.Task[None]] = set()
_warm_compacting_keys: set[tuple[int, int]] = set()


async def _warm_compact_after_exhaustion(
    *,
    agi: Agent[Any, Any],
    model: Any,
    deps: Any,
    messages: list[ModelMessage],
    chat_id: int,
    user_id: int,
    expected_session_id: str | None,
) -> None:
    """Compact a long history right after quota exhaustion while KV cache is still warm.

    Runs in the background without charging extra debt to the exhausted user,
    and writes back only if the conversation has not advanced or been cleared.
    """
    key = (chat_id, user_id)
    try:
        with trace.detached_trace():
            compacted = await asyncio.wait_for(
                compact_history(
                    messages,
                    model,
                    deps=deps,
                    agent=agi,
                    usage=RunUsage(),
                    force=True,
                ),
                timeout=_WARM_COMPACTION_TIMEOUT_SECONDS,
            )
        if compacted == messages:
            return
        if state.is_running(chat_id, user_id):
            logger.debug(
                f"Skip warm compaction writeback for chat {chat_id} user {user_id}: "
                "new turn in flight"
            )
            return
        current_session = await memstore.get(state.session_key(chat_id, user_id))
        if expected_session_id is not None and current_session != expected_session_id:
            logger.debug(
                f"Skip warm compaction writeback for chat {chat_id} user {user_id}: "
                "session changed"
            )
            return
        current_history = await memttlcache.get(state.history_key(chat_id, user_id))
        if not current_history or len(current_history) != len(messages):
            logger.debug(
                f"Skip warm compaction writeback for chat {chat_id} user {user_id}: "
                "history changed"
            )
            return
        await memttlcache.set(
            state.history_key(chat_id, user_id),
            compacted,
            ttl=app_config.cachettl_agent_history,
        )
        cache_ttl.invalidate_session(chat_id, user_id)
        logger.info(
            f"post-exhaustion warm compaction saved for chat {chat_id} user {user_id}: "
            f"{len(messages)} -> {len(compacted)} messages"
        )
    except Exception as e:
        logger.warning(
            f"post-exhaustion warm compaction failed for chat {chat_id} "
            f"user {user_id}: {e.__class__.__name__} - {e}"
        )
    finally:
        _warm_compacting_keys.discard(key)


async def _maybe_schedule_warm_compaction(
    *,
    agi: Agent[Any, Any],
    model: Any,
    deps: Any,
    messages: list[ModelMessage],
    chat_id: int,
    user_id: int,
    subject: quota.Subject,
) -> asyncio.Task[None] | None:
    """Spawn background warm compaction when quota just ran out on a large history."""
    min_tokens = app_config.agent_exhausted_warm_compact_min_tokens
    if (
        min_tokens <= 0
        or not app_config.agent_compaction_summarize
        or not messages
        or _is_only_summary(messages)
    ):
        return None
    key = (chat_id, user_id)
    if key in _warm_compacting_keys:
        return None
    if estimate_context_tokens(messages) < min_tokens:
        return None
    if await quota.can_start(subject):
        return None

    expected_session_id = await memstore.get(state.session_key(chat_id, user_id))
    _warm_compacting_keys.add(key)
    task = asyncio.create_task(
        _warm_compact_after_exhaustion(
            agi=agi,
            model=model,
            deps=deps,
            messages=list(messages),
            chat_id=chat_id,
            user_id=user_id,
            expected_session_id=(
                expected_session_id if isinstance(expected_session_id, str) else None
            ),
        ),
        name=f"warm-compact-{chat_id}-{user_id}",
    )
    _warm_compaction_tasks.add(task)
    task.add_done_callback(_warm_compaction_tasks.discard)
    return task


async def advance_prompt_coverage(
    chat_id: int, user_id: int, update: state.PromptCoverage
) -> None:
    """Merge one turn's delivered content into the conversation coverage cursor.

    Called only after the run's history was persisted, so a failed turn
    leaves the cursor untouched and the next turn re-sends its prompt fully.
    """
    key = state.prompt_coverage_key(chat_id, user_id)
    cov = await memttlcache.get(key)
    if cov is None:
        cov = state.PromptCoverage()
    cov.last_message_id = max(cov.last_message_id, update.last_message_id)
    for unique, number in update.sent_media.items():
        cov.sent_media[unique] = number
    new_max = max(update.sent_media.values(), default=0)
    cov.next_number = max(cov.next_number, new_max + 1)
    if len(cov.sent_media) > _COVERAGE_MAX_MEDIA:
        # keep only this turn's media: recency beats completeness
        cov.sent_media = dict(update.sent_media)
    await memttlcache.set(key, cov, ttl=app_config.cachettl_agent_history)


async def _stop_typing_keepalive(
    typing_keepalive: TypingKeepAlive | None,
) -> None:
    """Stop a caller-owned typing task without masking the agent outcome."""
    if typing_keepalive is None:
        return
    stop = getattr(typing_keepalive, "stop", None)
    if stop is None:
        return
    try:
        await stop()
    except Exception as e:
        logger.debug(f"Failed to stop typing keepalive: {e.__class__.__name__} - {e}")


async def run_agent(
    agi: Agent[Any, Any],
    client: PyrogramClient,
    message: pyrogram.types.Message,
    user_id: int,
    chat_id: int,
    user_prompt: list[UserContent],
    history: list[ModelMessage],
    deps: Any,
    multimodal_model: Any,
    model: Any,
    lang: str,
    subject: quota.Subject,
    trace_kind: str,
    additional_instructions: str | None = None,
    typing_keepalive: TypingKeepAlive | None = None,
    coverage_meta: state.PromptCoverage | None = None,
    persist_history: bool = True,
    persist_history_if_silent: bool = True,
    show_typing: bool = True,
    timeout: float | None = None,
    raise_on_error: bool = False,
    output_footer_md: str | None = None,
    charge_quota: bool = True,
) -> str | None:
    """Run the agent with an overall wall-clock timeout guard.

    ``typing_keepalive`` is normally started by the caller before context
    collection. The runner owns cleanup on every exit, including cancellation,
    timeout, and model errors, so an error reply cannot leave a live indicator.

    ``subject`` names who pays for this call. It has no default because only the
    caller knows who spoke: the message inside an ask-user callback is the bot's
    own, so deriving the subject from it would charge the bot.

    ``trace_kind`` names this run in the recorded trace (they are not all
    conversations), and has no default for the same reason as ``subject``.
    """
    effective_timeout = app_config.agent_run_timeout if timeout is None else timeout
    session = await trace.start_trace(
        trace_kind,
        chat_id=chat_id,
        user_id=user_id,
        message_id=message.id,
        streaming=app_config.agent_streaming,
    )
    # 额度闸门: 只预检, 不扣费(用量跑完才知道), 扣减在 impl 里按实际用量完成。
    if not is_chat_allowed(chat_id):
        trace.finish_trace(session, status="rejected", reject_reason="whitelist")
        await _stop_typing_keepalive(typing_keepalive)
        return
    if charge_quota and not await quota.can_start(subject):
        trace.finish_trace(session, status="rejected", reject_reason="quota")
        await _stop_typing_keepalive(typing_keepalive)
        if raise_on_error:
            raise QuotaExhaustedError("quota_exhausted")
        await quota.notify_exhausted(
            message, subject, await quota.get_state(subject), lang
        )
        return
    try:
        coro = _run_agent_impl(
            agi=agi,
            client=client,
            message=message,
            user_id=user_id,
            chat_id=chat_id,
            user_prompt=user_prompt,
            history=history,
            deps=deps,
            multimodal_model=multimodal_model,
            model=model,
            lang=lang,
            additional_instructions=additional_instructions,
            typing_keepalive=typing_keepalive,
            coverage_meta=coverage_meta,
            subject=subject,
            session=session,
            trace_kind=trace_kind,
            persist_history=persist_history,
            persist_history_if_silent=persist_history_if_silent,
            show_typing=show_typing,
            raise_on_error=raise_on_error,
            output_footer_md=output_footer_md,
            charge_quota=charge_quota,
        )
        if not effective_timeout or effective_timeout <= 0:
            return await coro
        try:
            return await asyncio.wait_for(coro, timeout=effective_timeout)
        except TimeoutError as e:
            trace.mark_trace(session, status="timeout", error=e)
            await _stop_typing_keepalive(typing_keepalive)
            logger.warning(
                f"Agent run timed out after {effective_timeout}s for user {user_id} in chat {chat_id}"
            )
            if raise_on_error:
                raise
            try:
                err_text = i18n.t(
                    "bot.msg.agent.errors.interrupted", locale=lang
                ).format(error="Timeout")
                await message.reply_text(err_text)
            except Exception as e:
                logger.error(
                    f"Failed to send timeout notice: {e.__class__.__name__} - {e}"
                )
    except asyncio.CancelledError:
        trace.mark_trace(session, status="cancelled")
        raise
    finally:
        await _stop_typing_keepalive(typing_keepalive)
        trace.finish_trace(session)


async def _run_agent_impl(
    agi: Agent[Any, Any],
    client: PyrogramClient,
    message: pyrogram.types.Message,
    user_id: int,
    chat_id: int,
    user_prompt: list[UserContent],
    history: list[ModelMessage],
    deps: Any,
    multimodal_model: Any,
    model: Any,
    lang: str,
    subject: quota.Subject,
    additional_instructions: str | None = None,
    typing_keepalive: TypingKeepAlive | None = None,
    coverage_meta: state.PromptCoverage | None = None,
    session: trace.TraceSession | None = None,
    trace_kind: str = "chat",
    persist_history: bool = True,
    persist_history_if_silent: bool = True,
    show_typing: bool = True,
    raise_on_error: bool = False,
    output_footer_md: str | None = None,
    charge_quota: bool = True,
) -> str | None:
    """Run the agent; single execution path shared by the wake and follow-up flows.

    Only a run that produced output is metered: the two success branches call
    `quota.settle` with the run's own usage, and the error handlers below swallow the
    exception (to reply to the user) without settling, so a failed run costs nothing.
    """

    if not is_chat_allowed(chat_id):
        trace.mark_trace(session, status="rejected", reject_reason="whitelist")
        return

    needs_multimodal = check_needs_multimodal(user_prompt, history)

    override_name = await get_chat_model_override(chat_id, "main")
    multimodal_override = await get_chat_model_override(chat_id, "multimodal")
    effective_multimodal = (
        provider.make_chat_model(multimodal_override)
        if multimodal_override
        else multimodal_model
    )
    deps.multimodal_model = effective_multimodal
    if app_config.agent_multimodal_mode == "transcribe":
        if needs_multimodal:
            sanitized_history = await transcribe_multimodal_history(
                effective_multimodal, history, subject
            )
            if sanitized_history is not history:
                history = sanitized_history
                deps.history = history
                # Persist the migration even when the main model later fails;
                # otherwise the same binary would be retried on every turn.
                if persist_history and persist_history_if_silent:
                    try:
                        await memttlcache.set(
                            state.history_key(chat_id, user_id),
                            history,
                            ttl=app_config.cachettl_agent_history,
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to cache sanitized agent history: "
                            f"{e.__class__.__name__} - {e}"
                        )
            user_prompt = await transcribe_multimodal_content(
                effective_multimodal, user_prompt, subject
            )
        # A text-model run must never receive historical or current media,
        # including when the transcription provider is unavailable.
        needs_multimodal = False
    if override_name:
        if needs_multimodal and effective_multimodal:
            use_model = effective_multimodal
        else:
            use_model = provider.make_chat_model(override_name)
    else:
        use_model = effective_multimodal if needs_multimodal else model

    # Pair the per-model config options with the model actually used. Override
    # models (per-chat /command) have no options of their own and fall back to
    # the main model's settings.
    if use_model is effective_multimodal:
        model_settings = provider.make_model_settings(
            app_config.agent_model_multimodal_options
        )
        effective_model_spec = (
            multimodal_override
            or app_config.agent_model_multimodal
            or app_config.agent_model
        )
    else:
        model_settings = provider.make_model_settings(app_config.agent_model_options)
        effective_model_spec = override_name or app_config.agent_model

    prev_last_activity = last_history_activity(history) if history else None
    prev_history_len = len(history)
    run_started_at = datetime.now(UTC)

    is_background_run = bool(
        getattr(deps, "is_scheduled_run", False)
        or getattr(deps, "is_proactive_run", False)
        or getattr(deps, "is_companion_run", False)
    )
    try:
        ctx = typing_keepalive
        ctx_owned = ctx is None and show_typing
        if ctx is None and show_typing:
            ctx = TypingKeepAlive(client, message)
            await ctx.__aenter__()
        try:
            async with _iter_with_spill_session(
                agi,
                chat_id=chat_id,
                user_id=user_id,
                model=use_model,
                model_settings=model_settings,
                instructions=additional_instructions,
                user_prompt=user_prompt,
                message_history=history if persist_history else list(history),
                deps=deps,
                usage_limits=safety.build_usage_limits(),
                allow_interjection=not is_background_run,
            ) as agent_run:
                replied_texts: set[str] = set()
                full_output_parts: list[str] = []
                output: Any = None
                node = agent_run.next_node
                while not Agent.is_end_node(node):
                    if app_config.agent_streaming and Agent.is_model_request_node(node):
                        # Consume the provider stream internally; Telegram only
                        # receives completed text blocks below.
                        async with node.stream(agent_run.ctx) as request_stream:
                            async for _ in request_stream:
                                pass
                    if Agent.is_call_tools_node(node):
                        if is_background_run:
                            # Autonomous background runs (scheduled tasks, companion
                            # DMs, proactive check-ins) must not leak progress
                            # narration ("let me check the logs...") emitted before
                            # tool calls; only the final output or explicit `tg`
                            # tool sends are delivered.
                            for part in node.model_response.parts:
                                if part.part_kind == "text" and part.content:
                                    logger.debug(
                                        f"Suppressed intermediate text in background "
                                        f"run (kind={trace_kind}, chat={chat_id}, "
                                        f"user={user_id}, chars={len(part.content)})"
                                    )
                        else:
                            for part in node.model_response.parts:
                                if part.part_kind == "text" and part.content:
                                    if "final_result" in part.content:
                                        logger.warning(
                                            f"The stupid agent returned 'final_result' as text🤡 for user {user_id}"
                                        )
                                    elif part.content not in replied_texts:
                                        delivered = await reply_output(
                                            client,
                                            message,
                                            part.content,
                                            record_last_reply=not is_background_run,
                                            footer_md=output_footer_md,
                                        )
                                        if delivered is not False:
                                            full_output_parts.append(part.content)
                                            replied_texts.add(part.content)
                    # next() runs the full capability lifecycle, which drains
                    # end-of-run pending messages into a redirect.
                    node = await agent_run.next(node)
                assert agent_run.result is not None, "Agent run ended without result"
                logger.info(f"Agent run end for user {user_id} in chat {chat_id}")
                logger.debug(f"Agent run end with result: {agent_run.result.output}")
                output = agent_run.result.output
                if isinstance(output, str) and "final_result" in output:
                    logger.warning(
                        f"The stupid agent returned 'final_result' as text🤡 for user {user_id}"
                    )
                elif isinstance(output, (EndTurn, AskUserOutput)):
                    logger.debug(
                        f"Agent returned {type(output).__name__} for user {user_id}"
                    )
                elif isinstance(output, str) and output:
                    already_delivered = _collect_current_chat_sent_texts(
                        full_output_parts, list(agent_run.new_messages()), chat_id
                    )
                    if output in replied_texts or _is_duplicate_final_output(
                        output, already_delivered
                    ):
                        logger.info(
                            f"Skipped duplicate final output for user {user_id} in "
                            f"chat {chat_id} (already delivered in this run)"
                        )
                    else:
                        delivered = await reply_output(
                            client,
                            message,
                            output,
                            record_last_reply=not is_background_run,
                            footer_md=output_footer_md,
                        )
                        if delivered is not False:
                            full_output_parts.append(output)
                # 结算排在收尾动作之前: 收尾失败不该让这次调用免费。
                if charge_quota:
                    await quota.settle(subject, agent_run.usage)
                else:
                    await quota.record_usage_only(subject, agent_run.usage)
                trace.mark_trace(
                    session,
                    usage=agent_run.usage,
                    output=output,
                    model_name=use_model.model_name,
                    model_role=(
                        "multimodal" if use_model is effective_multimodal else "main"
                    ),
                )
                # Save full output for follow-up detection
                full_output = "\n".join(full_output_parts)
                if (
                    not is_background_run
                    and full_output
                    and message.chat
                    and message.chat.type in GROUP_CHAT_TYPES
                ):
                    bot_reply = await memttlcache.get(state.bot_last_reply_key(chat_id))
                    if bot_reply and isinstance(bot_reply, datatype.BotLastReply):
                        bot_reply.full_output = full_output
                        await memttlcache.set(
                            state.bot_last_reply_key(chat_id),
                            bot_reply,
                            ttl=300,
                        )
                        state.mark_bot_replied(chat_id, ttl=300.0)
                new_messages = list(agent_run.new_messages())
                delivered_output = _collect_delivered_output(
                    full_output_parts, new_messages
                )
                spoke = bool(full_output_parts) or _spoke_via_tool(new_messages)
                saved_messages: list[ModelMessage] | None = None
                if persist_history and (persist_history_if_silent or spoke):
                    saved_messages = list(agent_run.all_messages())
                    await memttlcache.set(
                        state.history_key(chat_id, user_id),
                        saved_messages,
                        ttl=app_config.cachettl_agent_history,
                    )
                if coverage_meta is not None:
                    await advance_prompt_coverage(chat_id, user_id, coverage_meta)

                # Feed the first model response's cache hit stats into the
                # adaptive per-model KV cache TTL estimator.
                try:
                    responses = [
                        m for m in new_messages if isinstance(m, ModelResponse)
                    ]
                    if responses:
                        first_in, first_cached, _ = cache_stats_from_usage(
                            responses[0].usage
                        )
                        last_in, _, _ = cache_stats_from_usage(responses[-1].usage)
                        cur_session = (
                            session.session_id
                            if session is not None and session.session_id
                            else await memstore.get(state.session_key(chat_id, user_id))
                        )
                        cache_ttl.record_turn_observation(
                            chat_id=chat_id,
                            user_id=user_id,
                            session_id=(
                                cur_session if isinstance(cur_session, str) else None
                            ),
                            model_spec=effective_model_spec,
                            model_name=use_model.model_name,
                            prev_last_activity=prev_last_activity,
                            run_started_at=run_started_at,
                            run_finished_at=datetime.now(UTC),
                            first_input_tokens=first_in,
                            first_cache_read_tokens=first_cached,
                            last_input_tokens=last_in,
                        )
                        if (
                            saved_messages is not None
                            and len(saved_messages) < prev_history_len
                        ):
                            # In-place compaction shrank the prefix; reset anchor.
                            cache_ttl.invalidate_session(chat_id, user_id)
                except Exception as e:
                    logger.debug(f"cache_ttl observation skipped: {e}")
                warm_compact_task: asyncio.Task[None] | None = None
                if (
                    persist_history
                    and not is_background_run
                    and saved_messages is not None
                ):
                    warm_compact_task = await _maybe_schedule_warm_compaction(
                        agi=agi,
                        model=use_model,
                        deps=deps,
                        messages=saved_messages,
                        chat_id=chat_id,
                        user_id=user_id,
                        subject=subject,
                    )
                is_bot_sender = (
                    trace_kind != "ask"
                    and message.from_user is not None
                    and getattr(message.from_user, "is_bot", False)
                )
                if (
                    persist_history
                    and not is_background_run
                    and not additional_instructions
                    and saved_messages is not None
                    and full_output
                    and not isinstance(output, (EndTurn, AskUserOutput))
                    and warm_compact_task is None
                    and not is_bot_sender
                ):
                    from kmua.plugins.agent import proactive

                    expected_session = await memstore.get(
                        state.session_key(chat_id, user_id)
                    )
                    is_group = bool(
                        message.chat and message.chat.type in GROUP_CHAT_TYPES
                    )
                    proactive_idle, proactive_reason = (
                        await cache_ttl.resolve_proactive_idle_seconds(
                            effective_model_spec
                        )
                    )
                    proactive.schedule_proactive(
                        chat_id=chat_id,
                        user_id=user_id,
                        is_group_chat=is_group,
                        expected_session_id=(
                            expected_session
                            if isinstance(expected_session, str)
                            else None
                        ),
                        expected_history_len=len(saved_messages),
                        instructions=getattr(deps, "instructions", "") or "",
                        lang=lang,
                        subject=subject,
                        thread_id=getattr(message, "message_thread_id", None),
                        model_spec=effective_model_spec,
                        idle_seconds=proactive_idle,
                        idle_reason=proactive_reason,
                    )
                if not is_background_run and full_output and message is not None:
                    try:
                        from kmua.plugins.agent import memory as memory_plugin

                        is_group = bool(
                            message.chat and message.chat.type in GROUP_CHAT_TYPES
                        )
                        chat_name = (
                            (getattr(message.chat, "title", None) or f"chat {chat_id}")
                            if is_group
                            else ""
                        )
                        memory_plugin.record_dialogue_turn(
                            user_id=user_id,
                            chat_id=chat_id,
                            chat_name=chat_name,
                            is_group=is_group,
                            user_text=message.text or message.caption or "",
                            bot_reply=full_output,
                            subject=subject,
                            date=getattr(message, "date", None),
                        )
                    except Exception as e:
                        logger.debug(f"record_dialogue_turn skipped: {e}")
                log_run_cache_stats(use_model.model_name, agent_run.usage)
                return delivered_output or None
        finally:
            if ctx is not None and ctx_owned:
                await ctx.__aexit__(None, None, None)
    except TypeError as e:
        trace.mark_trace(session, status="error", error=e)
        await _stop_typing_keepalive(typing_keepalive)
        # https://github.com/pydantic/pydantic-ai/issues/527
        # https://github.com/pydantic/pydantic-ai/issues/1813
        # https://github.com/pydantic/pydantic-ai/issues/1746
        logger.exception(f"Agent run error: {e}")
        if raise_on_error:
            raise
        err_text = i18n.t("bot.msg.agent.errors.too_fast", locale=lang)
        await message.reply_text(err_text)
    except (
        pydantic_ai.exceptions.ModelHTTPError,
        pydantic_ai.exceptions.ModelAPIError,
    ) as e:
        trace.mark_trace(session, status="error", error=e)
        await _stop_typing_keepalive(typing_keepalive)
        logger.error(f"Agent HTTP error: {e.__class__.__name__}: {e}")
        if raise_on_error:
            raise
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        text=i18n.t("bot.button.agent.clear_history", locale=lang),
                        callback_data=f"agent_clear_history:{chat_id}:{user_id}",
                    )
                ]
            ]
        )
        status_code = getattr(e, "status_code", None)
        if status_code == 400:
            await message.reply_text(
                i18n.t("bot.msg.agent.errors.model_http_400", locale=lang),
                reply_markup=markup,
            )
        elif status_code:
            await message.reply_text(
                i18n.t("bot.msg.agent.errors.model_http", locale=lang).format(
                    code=status_code
                ),
            )
        else:
            await message.reply_text(
                i18n.t("bot.msg.agent.errors.interrupted", locale=lang).format(
                    error="Error"
                ),
                reply_markup=markup,
            )
    except Exception as e:
        trace.mark_trace(session, status="error", error=e)
        await _stop_typing_keepalive(typing_keepalive)
        logger.error(f"Agent run error: {e.__class__.__name__} - {e}")
        if raise_on_error:
            raise
        err_text = i18n.t("bot.msg.agent.errors.interrupted", locale=lang).format(
            error="Error"
        )
        await message.reply_text(err_text)
