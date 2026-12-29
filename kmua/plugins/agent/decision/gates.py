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
from typing import Any, Literal

import pyrogram
from pyrogram.client import Client as PyrogramClient

from kmua.common.utils import get_reply_target
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import myfilter, quota, trace

from .tasks import (
    check_memory_worthiness,
    check_nickname_wake,
    effective_decision_timeout,
    evaluate_channel_post,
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
) -> bool:
    """Gate LLM memory extraction using the configured decision model.

    Returns True to run normal LLM extraction, False to skip low-signal batches.
    """
    if not app_config.agent_decision_memory_gate:
        return True
    if not content.strip():
        return False
    decision_spec = await resolve_chat_decision_spec(chat_id)
    if not decision_spec:
        return True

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
            threshold=app_config.agent_decision_memory_threshold,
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
            output=f"gate=memory:{kind} worthy={res.worthy} reason={res.reason}",
        )
        if not res.worthy:
            logger.info(
                f"Skipped {kind} memory extraction (chat={chat_id}, user={user_id}): "
                f"{res.reason}"
            )
        return res.worthy
    except TimeoutError as e:
        trace.mark_trace(session, status="timeout", error=e)
        logger.warning(
            f"Memory gate timed out after {timeout}s (kind={kind}, chat={chat_id}, "
            f"user={user_id}); falling back to LLM extraction"
        )
        return True
    except Exception as e:
        if isinstance(e, DecisionTransportError) and e.timed_out:
            trace.mark_trace(session, status="timeout", error=e)
        else:
            trace.mark_trace(session, status="error", error=e)
        logger.warning(
            f"Memory gate failed (kind={kind}, chat={chat_id}, user={user_id}, "
            f"{e.__class__.__name__}: {e}); falling back to LLM extraction"
        )
        return True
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
