"""Production gate orchestrators with tracing, quota settlement, and fail-open fallbacks.

Each gate wraps a domain decision task with consistent production behavior:
- Zero-config fallback: when no decision model is configured (or the gate is
  disabled / overridden to ``off``), returns immediately without extra calls.
- Fail-open resilience: transient decision errors or timeouts are recorded in
  the ``decision_gate`` trace and degrade gracefully to the classic code path.
- Accurate accounting: decision token usage is settled via ``quota.settle``
  (or ``record_usage_only`` for user memory updates when out of quota).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pyrogram
from pyrogram.client import Client as PyrogramClient

from kmua import affection
from kmua.common.utils import get_reply_target
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import myfilter, quota, trace

from .tasks import (
    check_memory_worthiness,
    check_nickname_wake,
    effective_decision_timeout,
    evaluate_channel_post,
    evaluate_companion_opportunity,
    evaluate_dialogue_affection,
    resolve_chat_decision_spec,
)
from .types import DecisionTransportError


async def should_wake_on_bare_nickname(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    *,
    chat_id: int,
    user_id: int,
    sender_name: str | None,
    subject: quota.Subject,
    has_pending_ask: bool = False,
) -> bool:
    """Disambiguate bare-nickname group mentions via the decision model.

    Returns True to proceed with waking the main agent, False to ignore a
    third-person mention.
    """
    if not app_config.agent_decision_wake_disambiguation:
        return True
    if has_pending_ask:
        return True
    if not myfilter.is_bare_nickname_mention(client, message):
        return True
    decision_spec = await resolve_chat_decision_spec(chat_id)
    if not decision_spec:
        return True
    if not await quota.can_start(subject):
        return True

    text = (message.text or message.caption or "").strip()
    if not text:
        return True

    replied_to_sender: str | None = None
    replied_to_text: str | None = None
    reply_target = get_reply_target(message)
    if reply_target is not None:
        replied_text = (reply_target.text or reply_target.caption or "").strip()
        if replied_text:
            replied_to_text = replied_text
            replied_user = reply_target.sender_chat or reply_target.from_user
            if replied_user is not None:
                replied_to_sender = (
                    getattr(replied_user, "full_name", None)
                    or getattr(replied_user, "title", None)
                    or getattr(replied_user, "first_name", None)
                )

    timeout = effective_decision_timeout()
    session = await trace.start_trace(
        "decision_gate",
        chat_id=chat_id,
        user_id=user_id,
        message_id=message.id,
        model_role="decision",
    )
    try:
        coro = check_nickname_wake(
            bot_nickname=app_config.nickname,
            message_text=text,
            sender_name=sender_name,
            replied_to_sender=replied_to_sender,
            replied_to_text=replied_to_text,
            spec=decision_spec,
            threshold=app_config.agent_decision_wake_threshold,
            timeout=timeout if timeout > 0 else None,
        )
        if timeout > 0:
            res = await asyncio.wait_for(coro, timeout=timeout + 0.5)
        else:
            res = await coro

        await quota.settle(subject, res.usage)
        trace.mark_trace(
            session,
            model_name=res.model,
            usage=res.usage,
            output=f"gate=wake should_wake={res.should_wake} reason={res.reason}",
        )
        if not res.should_wake:
            logger.info(
                f"Ignored third-person nickname mention msg {message.id} in "
                f"chat {chat_id} ({res.reason})"
            )
        return res.should_wake
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        logger.warning(
            f"Nickname wake decision timed out after {timeout}s in chat {chat_id}; "
            "falling back to direct wake"
        )
        return True
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        logger.warning(
            f"Nickname wake decision failed in chat {chat_id} "
            f"({e.__class__.__name__}: {e}); falling back to direct wake"
        )
        return True
    finally:
        trace.finish_trace(session)


async def passes_memory_decision_gate(
    *,
    content: str,
    kind: Literal["group", "user"],
    chat_id: int | None,
    user_id: int | None,
    subject: quota.Subject,
    threshold: float | None = None,
    fail_open: bool = True,
    gate_label: str | None = None,
) -> bool:
    """Gate LLM memory extraction using the configured decision model.

    Returns True to run normal LLM extraction, False to skip low-signal batches.
    Set ``fail_open=False`` for strict checks such as cooldown bypass where an
    unconfigured or failing decision model must not grant an early bypass.
    """
    if not app_config.agent_decision_memory_gate:
        return fail_open
    if not content.strip():
        return False
    decision_spec = await resolve_chat_decision_spec(chat_id)
    if not decision_spec:
        return fail_open

    effective_threshold = (
        float(app_config.agent_decision_memory_threshold)
        if threshold is None
        else float(threshold)
    )
    label = gate_label or f"memory:{kind}"
    timeout = effective_decision_timeout()
    session = await trace.start_trace(
        "decision_gate",
        chat_id=chat_id,
        user_id=user_id,
        model_role="decision",
    )
    try:
        coro = check_memory_worthiness(
            content=content,
            kind=kind,
            spec=decision_spec,
            threshold=effective_threshold,
            timeout=timeout if timeout > 0 else None,
        )
        if timeout > 0:
            res = await asyncio.wait_for(coro, timeout=timeout + 0.5)
        else:
            res = await coro

        if kind == "user":
            if await quota.can_start(subject):
                await quota.settle(subject, res.usage)
            else:
                await quota.record_usage_only(subject, res.usage)
        else:
            await quota.settle(subject, res.usage)

        trace.mark_trace(
            session,
            model_name=res.model,
            usage=res.usage,
            output=f"gate={label} worthy={res.worthy} reason={res.reason}",
        )
        if not res.worthy:
            logger.info(
                f"Skipped {label} extraction (chat={chat_id}, user={user_id}): "
                f"{res.reason}"
            )
        return res.worthy
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        action = "falling back to LLM extraction" if fail_open else "skipping"
        logger.warning(
            f"Memory gate timed out after {timeout}s (gate={label}, chat={chat_id}, "
            f"user={user_id}); {action}"
        )
        return fail_open
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        action = "falling back to LLM extraction" if fail_open else "skipping"
        logger.warning(
            f"Memory gate failed (gate={label}, chat={chat_id}, user={user_id}, "
            f"{e.__class__.__name__}: {e}); {action}"
        )
        return fail_open
    finally:
        trace.finish_trace(session)


@dataclass(frozen=True, slots=True)
class DialogueGateOutcome:
    """Result of evaluating a paired user<->bot dialogue batch."""

    evaluated_by_decision: bool
    should_update_memory: bool
    affection_settled: bool
    affection_delta: int = 0
    affection_before: int | None = None
    affection_after: int | None = None
    category: str = "fallback"
    reason: str = ""


async def evaluate_dialogue_batch_gate(
    *,
    content: str,
    user_id: int,
    chat_id: int | None,
    turns_count: int,
    subject: quota.Subject,
    base_affection: int | None = None,
    relationship: str | None = None,
    notes: Sequence[str] | None = None,
) -> DialogueGateOutcome:
    """Jointly settle chat affection and gate user portrait consolidation.

    Behavior:
    - If ``agent_decision_affection`` is disabled, delegates strictly to the
      classic ``passes_memory_decision_gate`` and leaves affection to
      ``memory_agent``.
    - If no decision model is configured (or overridden to ``off``), falls back
      to running ``memory_agent`` for both portrait and affection.
    - Otherwise runs a single 4-question pass (attitude, substantive engagement,
      manipulation, memory worthiness), settles affection immediately with the
      daily positive cap, and skips ``memory_agent`` when no new portrait facts
      are present.
    - Any decision error/timeout fails open to ``memory_agent`` for both tasks.
    """
    if not content.strip():
        return DialogueGateOutcome(
            evaluated_by_decision=False,
            should_update_memory=False,
            affection_settled=False,
            category="empty",
            reason="empty dialogue batch",
        )

    if not app_config.agent_decision_affection:
        worthy = await passes_memory_decision_gate(
            content=content,
            kind="user",
            chat_id=chat_id,
            user_id=user_id,
            subject=subject,
        )
        return DialogueGateOutcome(
            evaluated_by_decision=False,
            should_update_memory=worthy,
            affection_settled=False,
            category="decision_affection_disabled",
            reason="agent_decision_affection disabled",
        )

    decision_spec = await resolve_chat_decision_spec(chat_id)
    if not decision_spec:
        return DialogueGateOutcome(
            evaluated_by_decision=False,
            should_update_memory=True,
            affection_settled=False,
            category="unconfigured",
            reason="no decision model configured",
        )

    timeout = effective_decision_timeout()
    session = await trace.start_trace(
        "decision_gate",
        chat_id=chat_id,
        user_id=user_id,
        model_role="decision",
    )
    try:
        coro = evaluate_dialogue_affection(
            dialogue_text=content,
            turns_count=turns_count,
            base_affection=base_affection,
            relationship=relationship,
            notes=notes,
            spec=decision_spec,
            memory_threshold=app_config.agent_decision_memory_threshold,
            timeout=timeout if timeout > 0 else None,
        )
        if timeout > 0:
            res = await asyncio.wait_for(coro, timeout=timeout + 0.5)
        else:
            res = await coro

        if await quota.can_start(subject):
            await quota.settle(subject, res.usage)
        else:
            await quota.record_usage_only(subject, res.usage)

        before: int | None = None
        after: int | None = None
        if res.affection_delta != 0:
            try:
                before, after = await affection.apply_chat_affection_change(
                    user_id, res.affection_delta
                )
            except Exception as e:
                logger.exception(
                    f"Error applying decision affection change for user {user_id}: {e}"
                )

        should_update_memory = (
            res.memory_worthy if app_config.agent_decision_memory_gate else True
        )
        aff_note = (
            f" affection={before}->{after}"
            if before is not None and after is not None
            else ""
        )
        trace.mark_trace(
            session,
            model_name=res.model,
            usage=res.usage,
            output=(
                f"gate=dialogue_affection cat={res.category} "
                f"delta={res.affection_delta:+d}{aff_note} "
                f"worthy={should_update_memory} reason={res.reason}"
            ),
        )
        logger.info(
            f"Dialogue decision for user {user_id} (chat={chat_id}, turns={turns_count}): "
            f"{res.reason}{aff_note} update_memory={should_update_memory}"
        )
        return DialogueGateOutcome(
            evaluated_by_decision=True,
            should_update_memory=should_update_memory,
            affection_settled=True,
            affection_delta=res.affection_delta,
            affection_before=before,
            affection_after=after,
            category=res.category,
            reason=res.reason,
        )
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        logger.warning(
            f"Dialogue affection decision timed out after {timeout}s "
            f"(chat={chat_id}, user={user_id}); falling back to memory_agent"
        )
        return DialogueGateOutcome(
            evaluated_by_decision=False,
            should_update_memory=True,
            affection_settled=False,
            category="timeout_fallback",
            reason="decision timeout",
        )
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        logger.warning(
            f"Dialogue affection decision failed (chat={chat_id}, user={user_id}, "
            f"{e.__class__.__name__}: {e}); falling back to memory_agent"
        )
        return DialogueGateOutcome(
            evaluated_by_decision=False,
            should_update_memory=True,
            affection_settled=False,
            category="error_fallback",
            reason=f"{e.__class__.__name__}: {e}",
        )
    finally:
        trace.finish_trace(session)


async def screen_channel_post(
    *,
    chat_id: int,
    channel_id: int,
    message_id: int,
    prompts: Any,
    channel_title: str | None,
    channel_desc: str | None,
    subject: quota.Subject,
    has_text: bool | None = None,
) -> tuple[bool, str | None]:
    """Pre-screen a forwarded channel post with the configured decision model.

    Returns ``(should_comment, steering_hint)``.
    """
    if not app_config.agent_decision_channel_comment_gate:
        return True, None
    decision_spec = await resolve_chat_decision_spec(chat_id)
    if not decision_spec:
        return True, None

    timeout = effective_decision_timeout()
    session = await trace.start_trace(
        "decision_gate",
        chat_id=chat_id,
        user_id=channel_id,
        message_id=message_id,
        model_role="decision",
    )
    try:
        coro = evaluate_channel_post(
            prompts=prompts,
            channel_title=channel_title,
            channel_desc=channel_desc,
            has_text=has_text,
            spec=decision_spec,
            comment_threshold=app_config.agent_decision_channel_comment_threshold,
            poll_threshold=app_config.agent_decision_channel_poll_threshold,
            timeout=timeout if timeout > 0 else None,
        )
        if timeout > 0:
            res = await asyncio.wait_for(coro, timeout=timeout + 0.5)
        else:
            res = await coro

        if res.skipped_uninspectable_media:
            trace.mark_trace(
                session,
                model_name=res.model,
                output=f"gate=channel_comment {res.reason}",
            )
            return True, None

        await quota.settle(subject, res.usage)
        trace.mark_trace(
            session,
            model_name=res.model,
            usage=res.usage,
            output=(
                f"gate=channel_comment worth={res.worth_commenting} "
                f"poll={res.should_create_poll} style={res.comment_style} "
                f"reason={res.reason}"
            ),
        )
        if not res.worth_commenting:
            logger.info(
                f"Skipped channel comment in chat {chat_id} for msg {message_id} "
                f"({res.reason})"
            )
            return False, None
        return True, res.steering_hint()
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        logger.warning(
            f"Channel comment decision timed out after {timeout}s in chat {chat_id}; "
            "falling back to comment_agent"
        )
        return True, None
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        logger.warning(
            f"Channel comment decision failed in chat {chat_id} "
            f"({e.__class__.__name__}: {e}); falling back to comment_agent"
        )
        return True, None
    finally:
        trace.finish_trace(session)


@dataclass(frozen=True, slots=True)
class CompanionGateOutcome:
    """Result of screening a proactive companion DM opportunity."""

    should_send: bool
    vibe: str | None = None
    reason: str = ""
    used_decision_model: bool = False


async def screen_companion_opportunity(
    *,
    brief: str,
    track: Literal["periodic", "group_observe"],
    user_id: int,
    fallback_allow: bool = False,
    fallback_vibe: str | None = None,
) -> CompanionGateOutcome:
    """Screen a companion DM opportunity without deducting user quota.

    When no decision model is configured:
    - ``group_observe`` defaults fail-closed (``fallback_allow=False``) so raw
      group chatter never triggers unscreened main-agent runs.
    - ``periodic`` honors ``fallback_allow`` (caller's heuristic check).
    When a decision model is configured but errors/times out, fails closed so
    transient outages never trigger noisy outreach.
    """
    decision_spec = await resolve_chat_decision_spec(user_id)
    if not decision_spec:
        return CompanionGateOutcome(
            should_send=fallback_allow,
            vibe=fallback_vibe if fallback_allow else None,
            reason="no_decision_model_fallback",
            used_decision_model=False,
        )

    threshold = (
        app_config.agent_companion_group_decision_threshold
        if track == "group_observe"
        else app_config.agent_companion_decision_threshold
    )
    max_risk = app_config.agent_companion_max_intrusion_risk
    timeout = effective_decision_timeout()
    subject = quota.Subject(user_id=user_id, chat_id=user_id, in_group=False)
    session = await trace.start_trace(
        "decision_gate",
        chat_id=user_id,
        user_id=user_id,
        model_role="decision",
    )
    try:
        coro = evaluate_companion_opportunity(
            brief=brief,
            track=track,
            spec=decision_spec,
            threshold=threshold,
            max_intrusion_risk=max_risk,
            timeout=timeout if timeout > 0 else None,
        )
        if timeout > 0:
            res = await asyncio.wait_for(coro, timeout=timeout + 0.5)
        else:
            res = await coro

        # Companion DMs never deduct from user free quota; track usage only.
        await quota.record_usage_only(subject, res.usage)
        trace.mark_trace(
            session,
            model_name=res.model,
            usage=res.usage,
            output=(
                f"gate=companion:{track} send={res.should_send} "
                f"vibe={res.vibe} reason={res.reason}"
            ),
        )
        logger.info(
            f"Companion decision (track={track}, user={user_id}): "
            f"send={res.should_send} vibe={res.vibe} reason={res.reason}"
        )
        return CompanionGateOutcome(
            should_send=res.should_send,
            vibe=res.vibe if res.should_send else None,
            reason=res.reason,
            used_decision_model=True,
        )
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        logger.warning(
            f"Companion decision timed out after {timeout}s "
            f"(track={track}, user={user_id}); skipping"
        )
        return CompanionGateOutcome(
            should_send=False,
            reason="decision_timeout",
            used_decision_model=True,
        )
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        logger.warning(
            f"Companion decision failed (track={track}, user={user_id}, "
            f"{e.__class__.__name__}: {e}); skipping"
        )
        return CompanionGateOutcome(
            should_send=False,
            reason=f"decision_error:{e.__class__.__name__}",
            used_decision_model=True,
        )
    finally:
        trace.finish_trace(session)
