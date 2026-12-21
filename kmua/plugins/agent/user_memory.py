import asyncio
import random
from weakref import WeakValueDictionary

from pydantic_ai import Agent, ModelRetry

from kmua import affection
from kmua.common.memory_store import memttlcache
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import datatype, quota, state, trace

_user_memory_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_user_memory_locks_lock = asyncio.Lock()

_MEMORY_ITEMS_PER_FIELD = 3
_MAX_MEMORY_FACT_CHARS = 500


def _empty_memory() -> datatype.ChatMemoryy:
    return datatype.ChatMemoryy(
        **{field: None for field in datatype.ChatMemoryy.model_fields}
    )


def _memory_items(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    return [item.strip() for item in items if item and item.strip()]


def _merge_memory_field(
    old_value: list[str] | str | None,
    new_value: list[str] | str | None,
) -> list[str]:
    """Merge one field, evicting the oldest entries first.

    Entries the model mentions again move to the newest end, so a full field
    makes room for new information instead of discarding it.
    """
    old_items = _memory_items(old_value)
    new_items = _memory_items(new_value)
    merged = [item for item in old_items if item not in new_items]
    merged.extend(new_items)
    merged = list(dict.fromkeys(merged))
    return merged[-_MEMORY_ITEMS_PER_FIELD:]


async def _get_user_memory_lock(user_id: int) -> asyncio.Lock:
    async with _user_memory_locks_lock:
        lock = _user_memory_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            _user_memory_locks[user_id] = lock
        return lock


async def store_user_memory_fact(
    user_id: int, field: str, content: str
) -> datatype.ChatMemoryy:
    """Merge one fact into a field of a user's long-term memory.

    Uses the same per-user lock as the inference path, so an explicit write
    and a background memory update cannot lose each other's entries.
    """
    text = content.strip()
    if not text:
        raise ValueError("Memory content must not be empty.")
    if len(text) > _MAX_MEMORY_FACT_CHARS:
        raise ValueError(
            f"Memory content is too long (max {_MAX_MEMORY_FACT_CHARS} characters)."
        )
    if field not in datatype.ChatMemoryy.model_fields:
        raise ValueError(f"Unknown memory field: {field}")
    lock = await _get_user_memory_lock(user_id)
    async with lock:
        cached = await memttlcache.get(state.memory_key(user_id))
        memory = (
            cached.model_copy()
            if isinstance(cached, datatype.ChatMemoryy)
            else _empty_memory()
        )
        setattr(
            memory,
            field,
            _merge_memory_field(getattr(memory, field, None), text),
        )
        await memttlcache.set(
            state.memory_key(user_id),
            memory,
            ttl=86400 * 30,
        )
        return memory


async def update_user_memory(
    agent: Agent[None, datatype.UserMemoryResult],
    message_text: str,
    user_id: int,
    subject: quota.Subject,
) -> bool:
    """Update one user's memory.

    Returns True only when the new memory was stored; False means the caller
    should keep its pending message batch for a later retry.
    """
    if not await quota.can_start(subject):
        # 没额度就不更新记忆, 静默跳过: 这是后台工作, 不需要打扰用户。
        logger.debug(f"Skip updating memory for user {user_id}: no quota")
        return False
    lock = await _get_user_memory_lock(user_id)
    async with lock:
        # 防止 spammer 刷记忆
        throttle_key = f"user_memory_update_throttle:{user_id}"
        if await memttlcache.get(throttle_key):
            logger.debug(
                f"Skip updating memory for user {user_id} due to 300s rate limit"
            )
            return False
        await memttlcache.set(throttle_key, True, ttl=300)

        logger.debug(f"Updating memory for user {user_id}")
        old_memory = await memttlcache.get(state.memory_key(user_id))
        if not isinstance(old_memory, datatype.ChatMemoryy):
            old_memory = None
        if old_memory:
            message_text = f"根据已有的记忆和新的聊天消息, 更新对用户的记忆, 并决定对用户的好感变化.\n旧的记忆: {old_memory}\n新的聊天消息: {message_text}"

        # 使用超时控制防止模型调用阻塞事件循环
        session = await trace.start_trace("memory", user_id=user_id)
        try:
            timeout = app_config.agent_model_timeout
            coro = agent.run(
                output_type=datatype.UserMemoryResult,
                user_prompt=(
                    "根据以下聊天记录, 总结出关于用户的重要信息, 并决定对用户的好感变化. "
                    "记录已按聊天分组并标注时间, 注意区分用户在不同聊天中的表现:\n"
                    f" {message_text}"
                ),
            )

            if timeout > 0:
                try:
                    memory_result = await asyncio.wait_for(coro, timeout=timeout)
                except TimeoutError as e:
                    trace.mark_trace(session, status="timeout", error=e)
                    logger.warning(f"update_user_memory timed out for user {user_id}")
                    return False  # 超时后静默返回，不影响主流程
            else:
                memory_result = await coro

            # 这一次模型调用照常花 token, 按触发它的那条消息结算 —— 记忆是这次调用
            # 的产物, 不记的话这段开销在任何地方都看不见。
            await quota.settle(subject, memory_result.usage)
            # 记录只覆盖这次模型调用: 之后的记忆合并与好感度更新都不是它的一部分。
            trace.mark_trace(
                session, usage=memory_result.usage, output=str(memory_result.output)
            )
        except Exception as e:
            trace.mark_trace(session, status="error", error=e)
            raise
        finally:
            trace.finish_trace(session)

        logger.debug(f"Agent memory history: {memory_result.output}")
        result = memory_result.output
        try:
            affection_change = result.get_affection_change()
            if affection_change != 0:
                affection_change += random.randint(-2, 2)
        except ValueError:
            raise ModelRetry(
                "Invalid affection change value from agent, please provide 'affection_option' and 'affection_change_amplitude' fields correctly."
                "The 'affection_option' should be one of 'increase', 'decrease', or 'no_change'."
                "The 'affection_change_amplitude' should be one of 'small', 'medium', or 'large'."
            )
        try:
            if affection_change != 0:
                await affection.update_user_affection(user_id, affection_change)
        except Exception as e:
            logger.exception(f"Error updating user affection: {e}")
        new_memory = result.get_memory()
        for field in datatype.ChatMemoryy.model_fields:
            old_value = getattr(old_memory, field, None) if old_memory else None
            merged = _merge_memory_field(old_value, getattr(new_memory, field, None))
            setattr(new_memory, field, merged)
        await memttlcache.set(
            state.memory_key(user_id),
            new_memory,
            ttl=86400 * 30,  # 30 days
        )
        return True
