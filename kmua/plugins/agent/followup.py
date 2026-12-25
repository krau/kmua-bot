import asyncio

import pyrogram
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelMessage
from pyrogram.client import Client as PyrogramClient

from kmua import common, database, enums
from kmua.common.memory_store import memttlcache
from kmua.common.utils import GROUP_CHAT_TYPES, is_explicit_reply
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import datatype, jev, provider, quota, state, trace
from kmua.plugins.agent.history import load_conversation_history
from kmua.plugins.agent.prompt import (
    build_ctx_info,
    get_input_prompt,
    get_user_affection_prompt,
)
from kmua.plugins.agent.runner import (
    get_chat_model_override,
    run_agent,
)

from .agent import (
    _queue_interjection,
    _run_registered,
    agent,
    model,
    multimodal_model,
    powermemory,
    small_model,
)
from .tools import block as tools
from .whitelist import is_chat_allowed


class RelevanceCheck(BaseModel):
    relevance: bool = Field(description="是否相关")
    reason: str = Field(description="判断依据说明")


if small_model:
    _default_relevance_check_agent = Agent(
        model=small_model or model,
        model_settings=provider.make_model_settings(
            app_config.agent_model_small_options
        ),
        output_type=RelevanceCheck,
        system_prompt="你是一个对话相关性判断助手。判断用户的新消息是否是对之前对话的延续。",
        capabilities=[trace.AgentTraceCapability()],
        retries=2,
    )
else:
    _default_relevance_check_agent = None


def _make_relevance_check_agent(
    override_model_spec: str | None,
) -> Agent[None, RelevanceCheck] | None:
    """Relevance-check agent using the per-chat small model override when set,
    else the module-level default (which uses the global small_model)."""
    if override_model_spec:
        return Agent(
            model=provider.make_chat_model(override_model_spec),
            model_settings=provider.make_model_settings(
                app_config.agent_model_small_options
            ),
            output_type=RelevanceCheck,
            system_prompt="你是一个对话相关性判断助手。判断用户的新消息是否是对之前对话的延续。",
            capabilities=[trace.AgentTraceCapability()],
            retries=2,
        )
    return _default_relevance_check_agent


async def _follow_up_filter_func(
    _, client: PyrogramClient, message: pyrogram.types.Message
) -> bool:
    if not app_config.agent or not app_config.agent_follow_up:
        return False
    if not _default_relevance_check_agent and not app_config.agent_followup_jev_model:
        return False
    if not message or not message.chat:
        return False
    chat = message.chat
    if chat.type not in GROUP_CHAT_TYPES:
        return False
    if not chat.id:
        return False
    if not is_chat_allowed(chat.id):
        return False
    text = message.text or message.caption
    if not text or len(text.strip()) == 0:
        return False
    if (
        message.entities is not None
        and message.entities[0].type == pyrogram.enums.MessageEntityType.BOT_COMMAND
    ):
        return False
    if text.startswith("/") or text.startswith("\\"):
        return False
    user = message.sender_chat or message.from_user
    if (
        not user
        or not user.id
        or message.outgoing
        or message.service
        or message.automatic_forward
        or is_explicit_reply(message)  # 已经是用户主动回复的消息，不处理
        or (
            user.id
            in (
                enums.ChatID.ANONYMOUS_ADMIN,
                enums.ChatID.SERVICE_CHAT,
                enums.ChatID.FAKE_CHANNEL,
            )
        )
    ):
        return False
    # 检查是否有 @ 提及（如果有则说明是主动提及，不需要 follow-up 处理）
    if message.entities:
        has_mention = any(
            entity.type == pyrogram.enums.MessageEntityType.MENTION
            or entity.type == pyrogram.enums.MessageEntityType.TEXT_MENTION
            for entity in message.entities
        )
        if has_mention:
            return False
    if chat is not None and chat.id is not None and state.is_running(chat.id, user.id):
        # Mid-turn: the message is an interjection, not a follow-up trigger.
        # Deliver it straight into the live run (budget-checked), so the
        # running turn picks it up on its next model request.
        text = (message.text or message.caption or "").strip()
        if not text:
            return False
        if app_config.nickname and app_config.nickname in text:
            return False
        if not state.enqueue_interjection(chat.id, user.id, text):
            logger.warning(
                f"Follow-up interjection dropped for user {user.id} in "
                f"chat {chat.id}: interjection budget exhausted"
            )
        return False
    return True


follow_up_filter = pyrogram.filters.create(_follow_up_filter_func)


@PyrogramClient.on_message(follow_up_filter, group=10)
async def handle_follow_up_message(
    client: PyrogramClient, message: pyrogram.types.Message
):
    if not app_config.agent or agent is None or model is None:
        return
    chat = message.chat
    user = message.sender_chat or message.from_user
    assert chat is not None and chat.id is not None, "Invalid chat in follow-up"
    assert user is not None and user.id is not None, "Invalid user in follow-up"
    if not is_chat_allowed(chat.id):
        return
    # Fast O(1) gate: 99%+ of group messages are in chats where the bot has not
    # replied in the last 5 minutes; exit before touching memttlcache/Redis or
    # writing per-message lock keys.
    if not state.has_recent_bot_reply(chat.id):
        return
    bot_reply = await common.memttlcache.get(state.bot_last_reply_key(chat.id))
    if not bot_reply or not isinstance(bot_reply, datatype.BotLastReply):
        return
    if not message.date:
        return
    time_diff = message.date.timestamp() - bot_reply.timestamp
    if time_diff < 0 or time_diff > 300:
        return
    if message.id - bot_reply.message_id > 3:
        return
    if await tools.is_user_blocked(user.id):
        return
    if await common.memttlcache.get(
        state.message_follow_up_lock_key(chat.id, message.id)
    ):
        return
    await common.memttlcache.set(
        state.message_follow_up_lock_key(chat.id, message.id), True, ttl=60
    )
    chat_config = await database.get_chat_config(chat.id)
    if not chat_config.ai_reply:
        return
    subject = quota.subject_of(message)
    if not await quota.can_start(subject):
        # 额度没了就不做相关性判断: 那本身就是一次模型调用。
        await trace.note_rejection(
            "followup",
            chat_id=chat.id,
            user_id=user.id,
            message_id=message.id,
            reason="quota",
        )
        return
    user_data = await database.get_user_by_id(user.id)
    if not user_data:
        return
    reply_to_user = await database.get_user_by_id(bot_reply.reply_to_user_id)
    if not reply_to_user:
        return
    message_text = message.text or message.caption
    # 使用 full_output（模型的完整输出）而不是 reply_text（可能只是最后一条消息）
    bot_full_output = (
        bot_reply.full_output if bot_reply.full_output else bot_reply.reply_text
    )
    relevance_check_prompt = f"""
在群聊场景中发生如下原始对话:
用户: {bot_reply.original_user_message}
Bot回复: {bot_full_output}

现在收到了某用户发送的新消息: {message_text}

判断这条新消息是否是对Bot回复的评论、疑问、补充、反驳或相关讨论.
注意：
- 即使是不同用户发送的消息也可能相关
- 新消息与原先话题必须存在明显的关联性才算相关, 如果不能确定, 一律判定为不相关
"""
    session: trace.TraceSession | None = None
    try:
        # 使用小模型超时控制防止相关性检查阻塞事件循环
        timeout = app_config.agent_small_model_timeout
        jev_model_spec = app_config.agent_followup_jev_model
        if jev_model_spec:
            # 实验性: jev 只输出概率不生成文本, 因而不走 pydantic-ai。
            coro = jev.check_relevance(
                relevance_check_prompt,
                spec=jev_model_spec,
                threshold=app_config.agent_followup_jev_threshold,
                timeout=timeout if timeout > 0 else None,
            )
        else:
            small_model_override = await get_chat_model_override(chat.id, "small")
            relevance_check_agent = _make_relevance_check_agent(small_model_override)
            if not relevance_check_agent:
                return
            coro = relevance_check_agent.run(
                user_prompt=relevance_check_prompt,
            )

        session = await trace.start_trace(
            "followup_relevance",
            chat_id=chat.id,
            user_id=user.id,
            message_id=message.id,
            model_role="small",
        )
        if jev_model_spec:
            trace.mark_trace(session, model_name=jev_model_spec)

        if timeout > 0:
            try:
                relevance_result = await asyncio.wait_for(coro, timeout=timeout)
            except TimeoutError as e:
                trace.mark_trace(session, status="timeout", error=e)
                logger.warning(f"Follow-up relevance check timed out after {timeout}s")
                return
        else:
            relevance_result = await coro

        # 相关性判断本身就是一次模型调用, 跑完即刻按它的用量结算; 判为不相关也记 ——
        # token 已经花掉了, 不记的话这段开销在面板上就看不见。
        await quota.settle(subject, relevance_result.usage)
        trace.mark_trace(
            session,
            usage=relevance_result.usage,
            output=(
                f"relevance={relevance_result.output.relevance} "  # type: ignore[union-attr]
                f"reason={relevance_result.output.reason}"  # type: ignore[union-attr]
            ),
        )
        if not relevance_result.output.relevance:  # type: ignore[union-attr]
            return
    except Exception as e:
        trace.mark_trace(session, status="error", error=e)
        logger.error(
            f"Error checking follow-up relevance: {e.__class__.__name__} - {e}"
        )
        return
    finally:
        trace.finish_trace(session)
    logger.info(
        f"Detected follow-up message {message.id} (reason: {relevance_result.output.reason})"  # type: ignore[union-attr]
    )
    from kmua.plugins.agent import proactive

    proactive.cancel_proactive(chat.id, user.id, reset_count=True)
    follow_lock = state.get_conversation_lock(chat.id, user.id)
    if follow_lock.locked() and not state.is_scheduled_running(chat.id, user.id):
        await _queue_interjection(message, chat.id, user.id)
        return
    await follow_lock.acquire()
    try:
        await message.reply_chat_action(pyrogram.enums.ChatAction.TYPING)
        instructions = (
            app_config.agent_group_prompt
            if app_config.agent_group_prompt
            else app_config.agent_prompt
        )
        chat_prompt = await memttlcache.get(state.chat_prompt_override_key(chat.id))
        if chat_prompt:
            instructions = chat_prompt
        affection_prompt = await get_user_affection_prompt(user_data.id)
        if affection_prompt:
            instructions = f"{instructions}\n\n{affection_prompt}" if instructions else affection_prompt
        history: list[ModelMessage] = await load_conversation_history(
            chat.id, user.id
        )
        ctx_info = await build_ctx_info(
            message=message,
            user=user,
            user_data=user_data,
            history=history,
            is_group_chat=chat.type in GROUP_CHAT_TYPES,
        )
        follow_up_prompt, _, _ = await get_input_prompt(
            client, message, include_nearby=0, ctx=None
        )
        addtional_instructions = ctx_info.to_text() if ctx_info else ""
        # 使用 full_output（模型的完整输出）而不是 reply_text
        bot_full_output = (
            bot_reply.full_output if bot_reply.full_output else bot_reply.reply_text
        )
        addtional_instructions += f"""
场景信息: 在群聊中刚才有用户与你进行了对话，内容如下:
用户[{reply_to_user.full_name}]: {bot_reply.original_user_message}
你的回复: {bot_full_output}
---
现在又有用户[{user_data.full_name}]对这个话题继续讨论，请自然地参与对话。
"""
        await _run_registered(
            chat.id,
            user.id,
            run_agent(
                agi=agent,
                additional_instructions=addtional_instructions,
                client=client,
                message=message,
                user_id=user.id,
                chat_id=chat.id,
                user_prompt=follow_up_prompt,
                history=history,
                deps=datatype.ContextDeps(
                    user_id=user.id,
                    chat_id=chat.id,
                    message=message,
                    client=client,
                    instructions=instructions,
                    powermemory=powermemory,
                    history=history,
                ),
                multimodal_model=multimodal_model,
                model=model,
                lang=chat_config.lang,
                subject=subject,
                trace_kind="followup",
                coverage_meta=state.PromptCoverage(last_message_id=message.id),
            ),
        )

    except Exception as e:
        logger.exception(
            f"Error handling follow-up message: {e.__class__.__name__} - {e}"
        )
    finally:
        follow_lock.release()
