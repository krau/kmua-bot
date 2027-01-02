import asyncio
import html
import random
from typing import Any

import pyrogram
import pyrogram.errors
from pydantic_ai import (
    Agent,
    ModelMessage,
    RunContext,
    Tool,
)
from pyrogram import filters
from pyrogram.client import Client as PyrogramClient

from kmua import common, database, i18n
from kmua.common.utils import GROUP_CHAT_TYPES, is_explicit_reply
from kmua.config import app_config
from kmua.logger import logger
from kmua.services import link_parse, manyacg

from . import (
    datatype,
    decision,
    myfilter,
    proactive,
    provider,
    quota,
    runner,
    safety,
    state,
    tools,
    trace,
    utils,
)
from .history import compact_history, load_conversation_history
from .model_log import ModelActivityLog
from .output import TypingKeepAlive
from .prompt import (
    _download_media_with_timeout,
    build_ctx_info,
    format_user_system_reminder,
    get_input_prompt,
    get_user_affection_prompt,
)
from .runner import (
    get_chat_model_override,
    get_chat_prompt_override,
    run_agent,
    set_chat_model_override,
    set_chat_prompt_override,
)
from .simple_reply import word_reply
from .whitelist import is_chat_allowed

agent = None
model = None
small_model = None
multimodal_model = None
struct_model = None
memory_agent: Agent[None, datatype.UserMemoryResult] | None = None
powermemory = None
# Becomes True only after GroupMemoryService.initialize() succeeds. The group
# memory tools are gated on this so a failed/slow init degrades gracefully.
powermemory_ready = False

from .group_memory import GroupMemoryConfig, GroupMemoryService
from .personal_memory import PersonalMemoryConfig, PersonalMemoryService

_group_memory_cfg = GroupMemoryConfig.from_app_config()
if _group_memory_cfg is not None:
    powermemory = GroupMemoryService(_group_memory_cfg)

    async def _init_powermem():
        global powermemory_ready
        assert powermemory is not None
        try:
            await powermemory.initialize()
            powermemory_ready = True
            logger.info("group memory initialized successfully (main DB)")
        except Exception as e:
            logger.exception(
                f"Failed to initialize group memory, group memory tools will be "
                f"disabled: {e.__class__.__name__} - {e}"
            )

    common.spawn(_init_powermem(), name="group-memory-init")

personal_memory: PersonalMemoryService | None = None
_personal_memory_cfg = PersonalMemoryConfig.from_app_config()
if _personal_memory_cfg is not None:
    personal_memory = PersonalMemoryService(_personal_memory_cfg)

    async def _init_personal_mem():
        assert personal_memory is not None
        ok = await personal_memory.initialize()
        if ok:
            logger.info("personal long-term memory initialized successfully (main DB)")

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        common.spawn(_init_personal_mem(), name="personal-memory-init")


_bot_user_wake_locks: dict[int, asyncio.Lock] = {}
# Runs currently executing, keyed by conversation. /clear_sessions cancels
# them so a wiped conversation is not written back to afterwards.
_active_run_tasks: dict[tuple[int, int], asyncio.Task] = {}


async def _queue_interjection(
    message: pyrogram.types.Message, chat_id: int, user_id: int
) -> None:
    """Queue a mid-turn message for the running conversation.

    Delivers straight into the live AgentRun's pending-message queue (same
    event loop), so the very next model request - or the end-of-run redirect
    - carries it. Falls back to the steering queue while a run is starting
    or winding down.
    """
    text = (message.text or message.caption or "").strip()
    if not text:
        return
    if state.enqueue_interjection(chat_id, user_id, text):
        logger.info(
            f"User {user_id} interjected in chat {chat_id}; delivered "
            f"into the running turn"
        )
        return
    await message.reply_text("「回复不过来啦, 请稍等一会吧...」")


async def _run_registered(chat_id: int, user_id: int, coro) -> Any:
    """Run a turn under the task registry; cancellable by session cleanup."""
    key = (chat_id, user_id)
    task = asyncio.create_task(coro)
    _active_run_tasks[key] = task
    try:
        return await task
    except asyncio.CancelledError:
        logger.info(
            f"Agent run cancelled for user {user_id} in chat {chat_id} "
            f"by session cleanup"
        )
        return None
    finally:
        if _active_run_tasks.get(key) is task:
            del _active_run_tasks[key]


# The prompt is re-sent with every model request, so a prompt file is capped
# far below the general media limit.
_PROMPT_FILE_MAX_BYTES = 512 * 1024


def _decode_prompt_file(data: bytes) -> str | None:
    """UTF-8 text, or None when the bytes look binary/garbled."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(char) < 32 and char not in "\n\r\t\f" for char in text):
        return None
    return text.strip()


async def _read_prompt_file(
    client: PyrogramClient, document: pyrogram.types.Document
) -> tuple[str | None, str | None]:
    """Download a replied document and decode it as the new prompt text.

    Returns (text, None) on success, (None, user-facing error) otherwise.
    """
    too_large = (
        f"The file is over the {_PROMPT_FILE_MAX_BYTES} byte limit for a prompt file."
    )
    if not document.file_id:
        return None, "The replied file cannot be downloaded."
    size = document.file_size
    if size is not None and size > _PROMPT_FILE_MAX_BYTES:
        return None, too_large
    file = await _download_media_with_timeout(client, document.file_id)
    if file is None:
        return None, "Failed to download the file."
    data = file.getvalue()
    if len(data) > _PROMPT_FILE_MAX_BYTES:
        return None, too_large
    text = _decode_prompt_file(data)
    if text is None:
        return None, "The file is not UTF-8 text."
    if not text:
        return None, "The file is empty."
    return text, None


async def _chat_label(client: PyrogramClient, chat_id: int) -> str:
    """Human-readable label for a chat id; falls back to the id."""
    try:
        tg_chat = await client.get_chat(chat_id)
    except Exception:
        return str(chat_id)
    title = getattr(tg_chat, "title", None)
    if title:
        return f"{title} ({chat_id})"
    first_name = getattr(tg_chat, "first_name", None)
    if first_name:
        return f"{first_name} ({chat_id})"
    return str(chat_id)


def _split_prompt_args(text: str | None) -> tuple[int | None, str | None]:
    """Split ``/prompt [@chat_id] [text]`` into target chat and prompt text.

    Only a leading ``@`` followed by a numeric id is treated as the target,
    matching the ``/model`` command. The remaining text keeps its internal
    whitespace.
    """
    parts = (text or "").split(maxsplit=1)
    if len(parts) < 2:
        return None, None
    rest = parts[1].strip()
    if not rest:
        return None, None
    head = rest.split(maxsplit=1)
    token = head[0]
    if token.startswith("@"):
        maybe_id = token[1:]
        if maybe_id.lstrip("-").isdigit() and maybe_id not in ("", "-"):
            prompt = head[1].strip() if len(head) > 1 else None
            return int(maybe_id), prompt
    return None, rest


_BOT_WAKE_DELAY_MIN_SECONDS = 0.721
_BOT_WAKE_DELAY_MAX_SECONDS = 12.7


_BOT_WAKE_LOCKS_MAX = 512


def _get_bot_user_wake_lock(user_id: int) -> asyncio.Lock:
    lock = _bot_user_wake_locks.get(user_id)
    if lock is None:
        if len(_bot_user_wake_locks) >= _BOT_WAKE_LOCKS_MAX:
            for uid, existing in list(_bot_user_wake_locks.items()):
                if not existing.locked():
                    del _bot_user_wake_locks[uid]
        lock = asyncio.Lock()
        _bot_user_wake_locks[user_id] = lock
    return lock


async def _clear_memttlcache_prefix(prefix: str) -> int:
    """Delete every memttlcache key starting with prefix; returns the count."""
    return await common.memttlcache.delete_prefix(prefix)


async def _clear_conversation_session(
    chat_id: int, user_id: int, *, is_private: bool
) -> None:
    """Clear one conversation's agent session: history, ask state, spills, the
    recorded session id (so the next run opens a new instance), and (private
    chats only) the session workspace files. Group sandboxes are shared by the
    whole chat and stay untouched.

    ``is_private`` comes from the chat type, never from ``chat_id == user_id``:
    an anonymous admin posts with the group itself as sender, so the two ids
    are equal inside a group."""
    proactive.cancel_proactive(chat_id, user_id, reset_count=True)
    # Archive any buffered dialogue turns into long-term memory before wiping
    # short-term conversation history so /forget does not erase episodic memory.
    try:
        from kmua.plugins.agent import memory as memory_plugin

        await memory_plugin.flush_user_dialogue_turns(user_id, chat_id=chat_id)
    except Exception:
        pass
    await common.memttlcache.delete(state.history_key(chat_id, user_id))
    await state.clear_conversation_session(chat_id, user_id)
    await common.memttlcache.delete(state.prompt_coverage_key(chat_id, user_id))
    await tools.clear_ask_state(chat_id, user_id)
    await safety.delete_spill_session(f"{chat_id}_{user_id}")
    state.clear_steering(chat_id, user_id)
    if is_private:
        from kmua.plugins.agent.tools import workspace as workspace_tools
        from kmua.services import sandbox

        await sandbox.clean_session(str(user_id))
        await workspace_tools.delete_workspace_session(str(user_id))


def _clear_memstore_prefix(prefix: str) -> int:
    data = common.memstore._data
    keys = [key for key in data if key.startswith(prefix)]
    for key in keys:
        del data[key]
    return len(keys)


async def history_processor(
    ctx: RunContext[datatype.ContextDeps], messages: list[ModelMessage]
) -> list[ModelMessage]:
    # Proactive check-ins preserve the existing history prefix and must never
    # trigger an unprompted full-context compaction call.
    if ctx.deps.is_proactive_run:
        return messages

    # Compaction (history.compact_history): runs on the current run's model
    # with the same system prompt as the conversation, so the provider prompt
    # cache is reused. Preserves deferred tool calls and trims multimodal
    # content; skipped entirely when disabled in config. Compaction is pure
    # history rewriting; user-memory extraction is a separate mechanism.
    compressed = await compact_history(
        messages, ctx.model, deps=ctx.deps, agent=agent, usage=ctx.usage
    )

    if not ctx.deps.is_scheduled_run:
        await common.memttlcache.set(
            state.history_key(ctx.deps.chat_id, ctx.deps.user_id),
            compressed,
            ttl=app_config.cachettl_agent_history,
        )

    return compressed


if app_config.agent and app_config.agent_model:
    model = provider.make_chat_model(app_config.agent_model)
    multimodal_model = (
        model
        if not app_config.agent_model_multimodal
        else provider.make_chat_model(app_config.agent_model_multimodal)
    )
    small_model = (
        model
        if not app_config.agent_model_small
        else provider.make_chat_model(app_config.agent_model_small)
    )
    struct_model = (
        model
        if not app_config.agent_struct_model
        else provider.make_chat_model(app_config.agent_struct_model)
    )
    agent = Agent(
        model=model,
        model_settings=provider.make_model_settings(app_config.agent_model_options),
        output_type=[str, datatype.EndTurn, tools.ask_user],
        tools=[
            Tool(
                tools.image_ops,
                prepare=tools.prepare_image_tools,
            ),
            Tool(
                tools.tg,
                prepare=tools.prepare_tg_tools,
                sequential=True,
            ),
            Tool(
                tools.send_anime_photo,
                prepare=tools.prepare_manyacg_tools,
                sequential=True,
            ),
            Tool(
                tools.send_sticker,
                prepare=tools.prepare_sticker_tools,
                sequential=True,
            ),
            Tool(
                tools.time_info
            ),  # Unified IO tools (protocol prefixes: kmua://, work://, telegram://, http(s)://)
            Tool(
                tools.read,
                prepare=tools.prepare_read,
            ),
            Tool(
                tools.write,
                prepare=tools.prepare_write,
            ),
            Tool(
                tools.edit,
                prepare=tools.prepare_edit,
            ),
            Tool(
                tools.list,
                prepare=tools.prepare_list,
            ),
            Tool(
                tools.search,
                prepare=tools.prepare_search,
            ),
            Tool(
                tools.delete,
                prepare=tools.prepare_delete,
            ),
            Tool(
                tools.shell,
                prepare=tools.prepare_shell_tools,
                sequential=True,
            ),
            Tool(
                tools.manage_companion_preference,
                prepare=tools.prepare_companion_tools,
            ),
        ],
        deps_type=datatype.ContextDeps,
        capabilities=safety.build_agent_capabilities(history_processor),
        retries=5,
    )

    @agent.instructions
    async def _dynamic_instructions(ctx: RunContext[datatype.ContextDeps]) -> str:
        return ctx.deps.instructions

    memory_agent = Agent(
        model=struct_model,
        model_settings=provider.make_model_settings(
            app_config.agent_struct_model_options
        ),
        output_type=datatype.UserMemoryResult,
        instructions=app_config.agent_memory_prompt,
        capabilities=[ModelActivityLog(), trace.AgentTraceCapability()],
        retries=5,
    )

    async def _run_agent_for_ask(
        client: PyrogramClient,
        message: pyrogram.types.Message,
        user_id: int,
        chat_id: int,
        user_prompt: str,
    ) -> None:
        """Start a new agent run to handle an ask_user answer (button click)."""
        if not app_config.agent or agent is None or not is_chat_allowed(chat_id):
            return
        proactive.cancel_proactive(chat_id, user_id, reset_count=True)
        if await tools.is_user_blocked(user_id):
            return
        is_private = (
            message.chat and message.chat.type == pyrogram.enums.ChatType.PRIVATE
        )
        if (
            is_private
            and app_config.agent_private_chat_required_channel
            and not await _is_channel_member(
                client, user_id, app_config.agent_private_chat_required_channel
            )
        ):
            return
        user_config = await database.get_user_config(user_id)
        lang = user_config.lang
        subject = quota.subject_for_chat(user_id, message.chat)
        if not await quota.can_start(subject):
            await trace.note_rejection(
                "ask",
                chat_id=chat_id,
                user_id=user_id,
                message_id=message.id,
                reason="quota",
            )
            await quota.notify_exhausted(
                message, subject, await quota.get_state(subject), lang
            )
            return
        history: list[ModelMessage] = await load_conversation_history(
            chat_id, user_id
        )
        is_group_chat = (
            message.chat is not None and message.chat.type in GROUP_CHAT_TYPES
        )
        instructions = (
            app_config.agent_prompt
            if not is_group_chat
            else app_config.agent_group_prompt
            if app_config.agent_group_prompt
            else app_config.agent_prompt
        )
        prompt_override = await runner.get_chat_prompt_override(chat_id)
        if prompt_override:
            instructions = prompt_override

        ask_lock = state.get_conversation_lock(chat_id, user_id)
        if ask_lock.locked() and not state.is_scheduled_running(chat_id, user_id):
            logger.info(
                f"Ask run skipped for user {user_id} in chat {chat_id}: "
                f"turn already in flight"
            )
            return
        await ask_lock.acquire()
        try:
            await _run_registered(
                chat_id,
                user_id,
                runner.run_agent(
                    agi=agent,  # type: ignore
                    client=client,
                    message=message,
                    user_id=user_id,
                    chat_id=chat_id,
                    user_prompt=[user_prompt],
                    history=history,
                    deps=datatype.ContextDeps(
                        user_id=user_id,
                        chat_id=chat_id,
                        message=message,
                        client=client,
                        instructions=instructions,
                        powermemory=powermemory,
                        personal_memory=personal_memory,
                        history=history,
                    ),
                    multimodal_model=multimodal_model,
                    model=model,
                    lang=lang,
                    subject=subject,
                    trace_kind="ask",
                    coverage_meta=state.PromptCoverage(last_message_id=message.id),
                ),
            )
        finally:
            ask_lock.release()

    tools.set_run_callback(_run_agent_for_ask)

    @PyrogramClient.on_message(pyrogram.filters.command("quota"), group=0)
    async def quota_command(client: PyrogramClient, message: pyrogram.types.Message):
        if not app_config.agent:
            return
        user = message.from_user
        chat = message.chat
        if not user or not user.id or not chat or not chat.id:
            return
        # 白名单外不回复: 免得泄露群额度。
        if not is_chat_allowed(chat.id):
            return
        if chat.type == pyrogram.enums.ChatType.PRIVATE:
            lang = (await database.get_user_config(user.id)).lang
        else:
            lang = (await database.get_chat_config(chat.id)).lang
        quota_state = await quota.get_state(quota.subject_of(message))
        await message.reply_text(quota.status_text(quota_state, lang))

    @PyrogramClient.on_message(pyrogram.filters.command("forget"), group=0)
    async def forget_history(client: PyrogramClient, message: pyrogram.types.Message):
        if not app_config.agent:
            return
        user = message.sender_chat or message.from_user
        if not user or user.id is None:
            return
        user_config = await database.get_user_config(user.id)
        chat_id = message.chat.id if message.chat else user.id
        if not chat_id:
            return
        if state.is_running(chat_id, user.id):
            await message.reply_text(
                i18n.t("bot.msg.agent.waiting", locale=user_config.lang)
            )
            return
        if not is_chat_allowed(chat_id):
            return
        await _clear_conversation_session(
            chat_id,
            user.id,
            is_private=bool(
                message.chat and message.chat.type == pyrogram.enums.ChatType.PRIVATE
            ),
        )
        await message.reply_text(
            i18n.t("bot.msg.agent.forgot", locale=user_config.lang)
        )

    @PyrogramClient.on_message(pyrogram.filters.command("clear_sessions"), group=0)
    async def clear_sessions_command(
        client: PyrogramClient, message: pyrogram.types.Message
    ):
        """Owner-only: wipe every agent conversation session (history, pending
        asks, waiting flags, spilled payloads, session ids) for post-upgrade
        resets. Requires an explicit `confirm` argument."""
        if not app_config.agent:
            return
        user = message.from_user
        if not user or not user.id:
            return
        db_user = await database.get_user_by_id(user.id)
        if not db_user:
            return
        if not db_user.is_bot_global_admin and user.id not in app_config.owners:
            return
        raw_args = message.text.split() if message.text else []
        if len(raw_args) < 2 or raw_args[1] != "confirm":
            await message.reply_text(
                "This clears every agent conversation (histories, pending "
                "questions, waiting states, stored overflow data) and "
                "cannot be undone. Run /clear_sessions confirm to proceed."
            )
            return
        proactive.cancel_all_proactive()
        active_runs = [t for t in _active_run_tasks.values() if not t.done()]
        for task in active_runs:
            task.cancel()
        if active_runs:
            await asyncio.gather(*active_runs, return_exceptions=True)
        histories = await _clear_memttlcache_prefix("message_history_with_agent:")
        coverages = await _clear_memttlcache_prefix("agent_prompt_coverage:")
        asks = _clear_memstore_prefix("agent_ask_state:")
        sessions = _clear_memstore_prefix(state.SESSION_KEY_PREFIX)
        steered = state.clear_all_steering()
        state.clear_all_locks()
        spills = await safety.clear_all_spills()
        from kmua.plugins.agent.tools import workspace as workspace_tools
        from kmua.services import sandbox

        shells = await sandbox.cleanup_stale_sessions(0)
        workspaces = await workspace_tools.cleanup_stale_workspaces(0)
        from kmua.database import persistent_file as persistent_file_db

        persisted = await persistent_file_db.delete_all_persistent_files()
        logger.info(
            f"All agent sessions cleared by {user.id}: "
            f"histories={histories} coverages={coverages} asks={asks} "
            f"sessions={sessions} spills={spills} steered={steered} shells={shells} "
            f"workspaces={workspaces} persisted={persisted}"
        )
        await message.reply_text(
            f"Cleared {histories} conversation histories, {coverages} prompt "
            f"cursors, {asks} pending questions, {sessions} session ids, "
            f"{spills} stored overflow entries, {steered} queued messages, "
            f"{shells} shell workspaces, "
            f"{workspaces} workspace databases, {persisted} persisted files "
            f"(chat messages stay)."
        )

    @PyrogramClient.on_callback_query(
        pyrogram.filters.regex(r"^agent_clear_history:(-?\d+):(\d+)$"), group=0
    )
    async def on_clear_history_callback(
        client: PyrogramClient, callback_query: pyrogram.types.CallbackQuery
    ):
        if not app_config.agent:
            return
        data = str(callback_query.data)
        parts = data.split(":")
        target_chat_id = int(parts[1])
        target_user_id = int(parts[2])
        if not is_chat_allowed(target_chat_id):
            return

        caller = callback_query.from_user
        if not caller or caller.id != target_user_id:
            await callback_query.answer(show_alert=True)
            return

        user_config = await database.get_user_config(caller.id)
        lang = user_config.lang

        await _clear_conversation_session(
            target_chat_id,
            target_user_id,
            is_private=bool(
                callback_query.message
                and callback_query.message.chat
                and callback_query.message.chat.type == pyrogram.enums.ChatType.PRIVATE
            ),
        )

        await callback_query.answer(
            i18n.t("bot.msg.agent.forgot", locale=lang), show_alert=False
        )
        if callback_query.message:
            await callback_query.message.edit_reply_markup(reply_markup=None)  # type: ignore

    @PyrogramClient.on_message(pyrogram.filters.command("model"), group=0)
    async def set_model_command(
        client: PyrogramClient, message: pyrogram.types.Message
    ):
        if not app_config.agent:
            return
        assert app_config.agent_model is not None, (
            "Unexcepted None value for agent_model"
        )
        user = message.from_user
        if not user or not user.id:
            return
        db_user = await database.get_user_by_id(user.id)
        if not db_user:
            return
        if not db_user.is_bot_global_admin and user.id not in app_config.owners:
            return
        current_chat_id = message.chat.id if message.chat else None
        if not current_chat_id:
            return
        if not is_chat_allowed(current_chat_id):
            return
        raw_args = message.text.split() if message.text else []
        raw_args = raw_args[1:]

        # If the first argument starts with '@' followed by digits (possibly negative),
        # it specifies the target chat. Otherwise, the current chat is used.
        target_chat_id = current_chat_id
        target_chat_label: str | None = None
        if raw_args and raw_args[0].startswith("@"):
            maybe_id = raw_args[0][1:]
            # Allow negative IDs (group/supergroup chats start with '-')
            if maybe_id.lstrip("-").isdigit() and maybe_id not in ("", "-"):
                target_chat_id = int(maybe_id)
                raw_args = raw_args[1:]
                target_chat_label = await _chat_label(client, target_chat_id)

        if not is_chat_allowed(target_chat_id):
            return

        is_remote = target_chat_id != current_chat_id
        chat_display = target_chat_label or str(target_chat_id)
        chat_desc = f"chat <code>{chat_display}</code>" if is_remote else "this chat"

        # Subcommand dispatch: /model [@chat_id] [main|multimodal|small|decision] [model_spec]
        # /model [@chat_id]                  → show current overrides
        # /model [@chat_id] <spec>           → set both main and multimodal to spec
        # /model [@chat_id] main [spec]      → set/reset main model only
        # /model [@chat_id] multimodal [spec]→ set/reset multimodal model only
        # /model [@chat_id] small [spec]     → set/reset small model only
        # /model [@chat_id] decision [spec]  → set/reset decision model only (use "off" to disable)

        SUBCOMMANDS = {"main", "multimodal", "small", "decision"}

        subcommand: str | None = None
        model_name: str | None = None

        if len(raw_args) == 0:
            subcommand = None
            model_name = None
        elif len(raw_args) == 1:
            arg1 = raw_args[0].strip()
            if arg1 in SUBCOMMANDS:
                subcommand = arg1
                model_name = None
            else:
                subcommand = "both"
                model_name = arg1
        else:
            arg1 = raw_args[0].strip()
            if arg1 in SUBCOMMANDS:
                subcommand = arg1
                model_name = " ".join(raw_args[1:]).strip()
            else:
                # Unrecognised, treat whole remainder as both main+multimodal spec
                subcommand = "both"
                model_name = " ".join(raw_args).strip()

        if subcommand is None:
            cur_main = await get_chat_model_override(target_chat_id, "main")
            cur_mm = await get_chat_model_override(target_chat_id, "multimodal")
            cur_small = await get_chat_model_override(target_chat_id, "small")
            cur_decision = await get_chat_model_override(target_chat_id, "decision")
            global_decision = app_config.agent_decision_model or "disabled"
            followup_decision = app_config.agent_followup_decision_model
            decision_default = (
                f"{global_decision}; followup={followup_decision}"
                if followup_decision and followup_decision != app_config.agent_decision_model
                else global_decision
            )
            lines = [
                f"<b>Current model overrides for {chat_desc}:</b>",
                f"  main:       <code>{cur_main or '(global default: ' + app_config.agent_model + ')'}</code>",
                f"  multimodal: <code>{cur_mm or '(global default: ' + (app_config.agent_model_multimodal or app_config.agent_model) + ')'}</code>",
                f"  small:      <code>{cur_small or '(global default: ' + (app_config.agent_model_small or app_config.agent_model) + ')'}</code>",
                f"  decision:   <code>{cur_decision or '(global default: ' + decision_default + ')'}</code>",
                "",
                "Usage: <code>/model [@chat_id] [main|multimodal|small|decision] [model_spec]</code>",
                "Omit model_spec to reset to global default.",
                "Omit @chat_id to target the current chat.",
            ]
            await message.reply_text(
                "\n".join(lines),
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
            return

        if subcommand == "both":
            prev_main = (
                await get_chat_model_override(target_chat_id, "main")
                or app_config.agent_model
            )
            prev_mm = await get_chat_model_override(target_chat_id, "multimodal") or (
                app_config.agent_model_multimodal or app_config.agent_model
            )
            await set_chat_model_override(target_chat_id, model_name, "main")
            await set_chat_model_override(target_chat_id, model_name, "multimodal")
            await message.reply_text(
                f"Main and multimodal model for {chat_desc} set to <code>{model_name}</code> "
                f"(was: main=<code>{prev_main}</code>, multimodal=<code>{prev_mm}</code>).",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
            logger.info(
                f"Admin {user.id} set main+multimodal model override for chat {target_chat_id}: "
                f"main {prev_main!r} → {model_name!r}, multimodal {prev_mm!r} → {model_name!r}"
            )

        elif subcommand == "main":
            current = await get_chat_model_override(target_chat_id, "main")
            if model_name:
                await set_chat_model_override(target_chat_id, model_name, "main")
                prev = current or app_config.agent_model
                await message.reply_text(
                    f"Main model for {chat_desc} set to <code>{model_name}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} set main model override for chat {target_chat_id}: "
                    f"{prev!r} → {model_name!r}"
                )
            else:
                await set_chat_model_override(target_chat_id, None, "main")
                prev = current or app_config.agent_model
                await message.reply_text(
                    f"Main model for {chat_desc} reset to global default "
                    f"<code>{app_config.agent_model}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} reset main model override for chat {target_chat_id} "
                    f"(was: {current!r})"
                )

        elif subcommand == "multimodal":
            current = await get_chat_model_override(target_chat_id, "multimodal")
            global_default = app_config.agent_model_multimodal or app_config.agent_model
            if model_name:
                await set_chat_model_override(target_chat_id, model_name, "multimodal")
                prev = current or global_default
                await message.reply_text(
                    f"Multimodal model for {chat_desc} set to <code>{model_name}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} set multimodal model override for chat {target_chat_id}: "
                    f"{prev!r} → {model_name!r}"
                )
            else:
                await set_chat_model_override(target_chat_id, None, "multimodal")
                prev = current or global_default
                await message.reply_text(
                    f"Multimodal model for {chat_desc} reset to global default "
                    f"<code>{global_default}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} reset multimodal model override for chat {target_chat_id} "
                    f"(was: {current!r})"
                )

        elif subcommand == "small":
            current = await get_chat_model_override(target_chat_id, "small")
            global_default = app_config.agent_model_small or app_config.agent_model
            if model_name:
                await set_chat_model_override(target_chat_id, model_name, "small")
                prev = current or global_default
                await message.reply_text(
                    f"Small model for {chat_desc} set to <code>{model_name}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} set small model override for chat {target_chat_id}: "
                    f"{prev!r} → {model_name!r}"
                )
            else:
                await set_chat_model_override(target_chat_id, None, "small")
                prev = current or global_default
                await message.reply_text(
                    f"Small model for {chat_desc} reset to global default "
                    f"<code>{global_default}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} reset small model override for chat {target_chat_id} "
                    f"(was: {current!r})"
                )

        elif subcommand == "decision":
            current = await get_chat_model_override(target_chat_id, "decision")
            global_default = app_config.agent_decision_model or "disabled"
            if model_name:
                if model_name.strip().lower() not in decision.DISABLE_DECISION_SENTINELS:
                    try:
                        decision.make_decision_model(model_name)
                    except decision.DecisionConfigError as exc:
                        await message.reply_text(
                            f"Invalid decision model spec <code>{html.escape(model_name)}</code>: "
                            f"{html.escape(str(exc))}",
                            parse_mode=pyrogram.enums.ParseMode.HTML,
                        )
                        return
                await set_chat_model_override(target_chat_id, model_name, "decision")
                prev = current or global_default
                await message.reply_text(
                    f"Decision model for {chat_desc} set to <code>{model_name}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} set decision model override for chat {target_chat_id}: "
                    f"{prev!r} → {model_name!r}"
                )
            else:
                await set_chat_model_override(target_chat_id, None, "decision")
                prev = current or global_default
                await message.reply_text(
                    f"Decision model for {chat_desc} reset to global default "
                    f"<code>{global_default}</code> "
                    f"(was: <code>{prev}</code>).",
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                )
                logger.info(
                    f"Admin {user.id} reset decision model override for chat {target_chat_id} "
                    f"(was: {current!r})"
                )

    @PyrogramClient.on_message(pyrogram.filters.command("prompt"), group=0)
    async def set_prompt_command(
        client: PyrogramClient, message: pyrogram.types.Message
    ):
        if not app_config.agent:
            return
        user = message.from_user
        if not user or not user.id:
            return
        db_user = await database.get_user_by_id(user.id)
        if not db_user:
            return
        if not db_user.is_bot_global_admin and user.id not in app_config.owners:
            return
        current_chat_id = message.chat.id if message.chat else None
        if not current_chat_id:
            return
        if not is_chat_allowed(current_chat_id):
            return

        target_chat_id, prompt_text = _split_prompt_args(message.text)
        if target_chat_id is None:
            target_chat_id = current_chat_id
        if not is_chat_allowed(target_chat_id):
            return

        if target_chat_id != current_chat_id:
            label = await _chat_label(client, target_chat_id)
            chat_desc = f"chat <code>{html.escape(label)}</code>"
        else:
            chat_desc = "this chat"

        replied_document = None
        if is_explicit_reply(message) and message.reply_to_message:
            replied_document = message.reply_to_message.document

        current = await get_chat_prompt_override(target_chat_id)

        if prompt_text is None and replied_document is not None:
            text, error = await _read_prompt_file(client, replied_document)
            if error is not None:
                await message.reply_text(
                    error, parse_mode=pyrogram.enums.ParseMode.HTML
                )
                return
            assert text is not None
            await set_chat_prompt_override(target_chat_id, text)
            file_name = replied_document.file_name or "the replied file"
            await message.reply_text(
                f"Custom prompt set for {chat_desc} from "
                f"<code>{html.escape(file_name)}</code>.",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
            logger.info(
                f"Admin {user.id} set prompt override for chat {target_chat_id} from file "
                f"{file_name!r} ({len(text)} chars, "
                f"replaced existing: {current is not None})"
            )
        elif prompt_text is None:
            if current:
                status = f"Custom prompt is <b>active</b> for {chat_desc}."
            else:
                status = f"Using <b>default</b> prompt for {chat_desc}."
            await message.reply_text(
                f"{status}\n\nUsage:\n"
                "<code>/prompt [@chat_id] &lt;text&gt;</code> — set custom prompt\n"
                "<code>/prompt [@chat_id]</code> replying to a text file — set custom "
                "prompt from the file\n"
                "<code>/prompt [@chat_id] reset</code> — restore default\n"
                "Omit @chat_id to target the current chat.",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
        elif prompt_text.lower() == "reset":
            await set_chat_prompt_override(target_chat_id, None)
            await message.reply_text(
                f"Prompt for {chat_desc} reset to default.",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
            logger.info(
                f"Admin {user.id} reset prompt override for chat {target_chat_id} "
                f"(had custom: {current is not None})"
            )
        else:
            await set_chat_prompt_override(target_chat_id, prompt_text)
            await message.reply_text(
                f"Custom prompt set for {chat_desc}.",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
            logger.info(
                f"Admin {user.id} set prompt override for chat {target_chat_id} "
                f"(replaced existing: {current is not None})"
            )


_filter = (
    myfilter.base_filter
    & (myfilter.reply_me_filter | filters.private | myfilter.mention_me_filter)
    & myfilter.not_bottle_reply_filter
    & ~pyrogram.filters.regex("|".join([r.pattern for r in manyacg.ARTWORK_ALL_REGEX]))
    # WeChat article links are handled by the link parser (group -1).
    & ~pyrogram.filters.regex(r"https?://mp\.weixin\.qq\.com/s/[A-Za-z0-9_-]+")
    # Twitter/X links are handled by the native tweet parser (group -1).
    & ~pyrogram.filters.regex(r"(?:twitter|x)\.com/[^/]+/status/\d+")
    # Coolapk/Tieba links are handled by the link parser (group -1).
    & ~pyrogram.filters.regex(link_parse.SOCIAL_URL_RE.pattern)
)

_chat_command_filter = (
    pyrogram.filters.command("chat") & myfilter.not_bottle_reply_filter
)


_CHANNEL_MEMBER_TTL = 600
_CHANNEL_NON_MEMBER_TTL = 60


def _channel_matches(chat: pyrogram.types.Chat, channel: str) -> bool:
    """Whether the update's chat is the configured channel (id or username)."""
    spec = channel.lstrip("@")
    if spec.lstrip("-").isdigit():
        try:
            return str(chat.id) == spec or chat.id == int(spec)
        except (TypeError, ValueError):
            return False
    return (chat.username or "").lower() == spec.lower()


@PyrogramClient.on_chat_member_updated()
async def _sync_channel_membership(
    client: PyrogramClient, update: pyrogram.types.ChatMemberUpdated
) -> None:
    """Update the membership cache from channel member events.

    Joins arrive in real time (the bot must be an administrator of the
    required channel), so a fresh member is usable immediately with no
    per-message API calls. Leaves produce no such event; they are caught
    lazily by the cached state expiring and re-verifying on the user's next
    message.
    """
    channel = app_config.agent_private_chat_required_channel
    if not channel:
        return
    if not _channel_matches(update.chat, channel):
        return
    member = update.new_chat_member
    if member is None:
        return
    user = member.user
    if not user or not user.id:
        return
    is_member = member.status in (
        pyrogram.enums.ChatMemberStatus.MEMBER,
        pyrogram.enums.ChatMemberStatus.ADMINISTRATOR,
        pyrogram.enums.ChatMemberStatus.OWNER,
    )
    key = f"agent_channel_member:{user.id}:{channel}"
    await common.memttlcache.set(
        key,
        is_member,
        ttl=_CHANNEL_MEMBER_TTL if is_member else _CHANNEL_NON_MEMBER_TTL,
    )


async def _is_channel_member(
    client: PyrogramClient, user_id: int, channel: str
) -> bool:
    cache_key = f"agent_channel_member:{user_id}:{channel}"
    cached = await common.memttlcache.get(cache_key)
    if cached is not None:
        return bool(cached)
    try:
        member = await client.get_chat_member(channel.lstrip("@"), user_id)
    except pyrogram.errors.UserNotParticipant:
        await common.memttlcache.set(cache_key, False, ttl=_CHANNEL_NON_MEMBER_TTL)
        return False
    except Exception as e:
        logger.warning(f"Channel membership check failed for {user_id}: {e}")
        return True
    is_member = member.status in (
        pyrogram.enums.ChatMemberStatus.MEMBER,
        pyrogram.enums.ChatMemberStatus.ADMINISTRATOR,
        pyrogram.enums.ChatMemberStatus.OWNER,
    )
    await common.memttlcache.set(
        cache_key,
        is_member,
        ttl=_CHANNEL_MEMBER_TTL if is_member else _CHANNEL_NON_MEMBER_TTL,
    )
    return is_member


@PyrogramClient.on_message(_filter | _chat_command_filter, group=0)
async def wake_agent(client: PyrogramClient, message: pyrogram.types.Message):
    if not app_config.agent or not agent:
        return await word_reply(client, message)
    user = message.sender_chat or message.from_user
    if not user or not user.id:
        return await word_reply(client, message)
    chat = message.chat
    if not chat or not chat.id:
        return await word_reply(client, message)
    proactive.cancel_proactive(chat.id, user.id, reset_count=True)
    chat_config = None
    if not is_chat_allowed(chat.id):
        return await word_reply(client, message)
    if (
        chat.type == pyrogram.enums.ChatType.PRIVATE
        and app_config.agent_private_chat_required_channel
        and not await _is_channel_member(
            client, user.id, app_config.agent_private_chat_required_channel
        )
    ):
        user_config = await database.get_user_config(user.id)
        channel = app_config.agent_private_chat_required_channel
        await message.reply_text(
            i18n.t("bot.msg.agent.need_join_channel", locale=user_config.lang).format(
                channel=channel
            )
        )
        return
    if chat.type in GROUP_CHAT_TYPES:
        chat_config = await database.get_chat_config(chat)
        if not chat_config.ai_reply:
            return await word_reply(client, message)
    user_data = await database.get_user_by_id(user.id)
    if not user_data:
        return
    is_bot_user = bool(user_data.is_bot)
    if await tools.is_user_blocked(user.id):
        return
    if (
        is_bot_user
        and chat.type in GROUP_CHAT_TYPES
        and chat_config is not None
        and not chat_config.ai_reply_other_bots_enabled
    ):
        return

    conv_lock = state.get_conversation_lock(chat.id, user.id)
    if conv_lock.locked() and not state.is_scheduled_running(chat.id, user.id):
        if is_bot_user:
            return
        await _queue_interjection(message, chat.id, user.id)
        return

    subject = quota.subject_of(message)
    if not await decision.should_wake_on_bare_nickname(
        client,
        message,
        chat_id=chat.id,
        user_id=user.id,
        sender_name=getattr(user, "full_name", None)
        or getattr(user, "title", None)
        or getattr(user, "first_name", None),
        subject=subject,
        has_pending_ask=await tools.get_ask_state(chat.id, user.id) is not None,
    ):
        return

    if not is_bot_user:
        from kmua.plugins.agent import companion

        await companion.note_user_activity(
            user.id, is_private=(chat.type == pyrogram.enums.ChatType.PRIVATE)
        )

    bot_user_wake_lock: asyncio.Lock | None = None
    bot_user_wake_lock_acquired = False
    if is_bot_user:
        bot_user_wake_lock = _get_bot_user_wake_lock(user.id)
        if bot_user_wake_lock.locked():
            return
        await bot_user_wake_lock.acquire()
        bot_user_wake_lock_acquired = True

    typing_keepalive: TypingKeepAlive | None = None
    await conv_lock.acquire()
    try:
        # Check if there's a pending ask — clear it and let the normal flow handle
        # the new message (the ask context is already in history).
        ask_state = await tools.get_ask_state(chat.id, user.id)
        if ask_state is not None:
            await tools.clear_ask_state(chat.id, user.id)
            logger.info(
                f"Cleared pending ask for user {user.id}, proceeding with normal agent run"
            )

        if chat.type == pyrogram.enums.ChatType.PRIVATE:
            lang = (await database.get_user_config(user.id)).lang
        else:
            lang = (await database.get_chat_config(chat.id)).lang

        # 额度闸门排在 typing 之前: 用尽的回复只有一条文字, 不该先亮 typing。
        if not await quota.can_start(subject):
            await trace.note_rejection(
                "chat",
                chat_id=chat.id,
                user_id=user.id,
                message_id=message.id,
                reason="quota",
            )
            await quota.notify_exhausted(
                message, subject, await quota.get_state(subject), lang
            )
            return

        # Start typing once the turn is committed to a real run, so context collection
        # (history, nearby messages, model overrides) runs behind a live typing
        # indicator. The keepalive is caller-owned: entered here and handed to the
        # runner, which reuses it instead of starting its own.
        typing_keepalive = TypingKeepAlive(client, message)
        await typing_keepalive.__aenter__()

        if is_bot_user:
            await asyncio.sleep(
                random.uniform(
                    _BOT_WAKE_DELAY_MIN_SECONDS,
                    _BOT_WAKE_DELAY_MAX_SECONDS,
                )
            )
        chat_id = chat.id
        history: list[ModelMessage] = await load_conversation_history(
            chat_id, user.id
        )
        is_group_chat = chat.type in GROUP_CHAT_TYPES
        instructions = (
            app_config.agent_prompt
            if not is_group_chat
            else app_config.agent_group_prompt
            if app_config.agent_group_prompt
            else app_config.agent_prompt
        )
        prompt_override = await get_chat_prompt_override(chat_id)
        if prompt_override:
            instructions = prompt_override
        affection_prompt = await get_user_affection_prompt(user_data.id)
        if affection_prompt:
            instructions = f"{instructions}\n\n{affection_prompt}" if instructions else affection_prompt
        ctx_info = await build_ctx_info(
            message=message,
            user=user,
            user_data=user_data,
            history=history,
            is_group_chat=is_group_chat,
        )
        # 在群聊场景中获取附近消息作为上下文; 群聊的新格式把 ctx_info 折进首帧
        # 环境信息, 因此 additional_instructions 不再重复携带。
        nearby_count = (
            app_config.agent_group_context_nearby_message_count if is_group_chat else 0
        )
        coverage: state.PromptCoverage | None = await common.memttlcache.get(
            state.prompt_coverage_key(chat.id, user.id)
        )
        user_message_text = message.text or message.caption or ""
        if user_message_text:
            logger.debug(
                f"User {user.id} wake agent in Chat {chat.id}: {user_message_text}"
            )
        user_prompt, _, prompt_media_meta = await get_input_prompt(
            client,
            message,
            include_nearby=nearby_count,
            ctx=ctx_info,
            coverage=coverage,
        )
        stale_steering = state.drain_steering(chat.id, user.id)
        if stale_steering:
            user_prompt = [*user_prompt, "\n".join(stale_steering)]
            logger.info(
                f"User {user.id} has {len(stale_steering)} queued message(s) "
                f"from before, folded into this turn in chat {chat.id}"
            )
        # Operator-configured one-shot reminder (e.g. sponsor thank-you feedback):
        # append to the end of user_prompt to preserve prompt-cache prefix, and
        # clear via CAS only after a real reply is delivered.
        pending_reminder = (
            (await database.get_user_config(user.id)).agent_system_reminder or ""
        ).strip()
        if pending_reminder:
            reminder_block = format_user_system_reminder(pending_reminder)
            if reminder_block:
                user_prompt = [*user_prompt, reminder_block]
        await utils.cache_user_image(message, chat_id, user.id)
        # Interjections arriving mid-run are delivered by the pending-message
        # queue inside the same run (see SteeringInjection); no follow-up
        # run is spawned, so run quotas and the timeout stay continuous.
        delivered = await _run_registered(
            chat_id,
            user.id,
            run_agent(
                agi=agent,
                client=client,
                message=message,
                user_id=user.id,
                chat_id=chat_id,
                user_prompt=user_prompt,
                history=history,
                deps=datatype.ContextDeps(
                    user_id=user.id,
                    chat_id=chat_id,
                    message=message,
                    client=client,
                    instructions=instructions,
                    powermemory=powermemory,
                    personal_memory=personal_memory,
                    history=history,
                ),  # type: ignore
                multimodal_model=multimodal_model,
                model=model,
                lang=lang,
                subject=subject,
                trace_kind="chat",
                typing_keepalive=typing_keepalive,
                coverage_meta=state.PromptCoverage(
                    last_message_id=message.id, sent_media=prompt_media_meta
                ),
            ),
        )
        if pending_reminder and delivered:
            if await database.consume_user_agent_system_reminder(
                user.id, expected=pending_reminder
            ):
                logger.info(
                    f"Delivered and consumed one-shot agent_system_reminder "
                    f"for user {user.id} in chat {chat_id}"
                )
        if app_config.agent_periodic_sticker_interval > 0:
            sticker_ctr: int = await common.memstore.get(
                state.periodic_sticker_counter_key(chat_id, user.id), 0
            )
            await common.memstore.set(
                state.periodic_sticker_counter_key(chat_id, user.id), sticker_ctr + 1
            )
        if app_config.agent_periodic_reaction_interval > 0:
            reaction_ctr: int = await common.memstore.get(
                state.periodic_reaction_counter_key(chat_id, user.id), 0
            )
            await common.memstore.set(
                state.periodic_reaction_counter_key(chat_id, user.id),
                reaction_ctr + 1,
            )
    finally:
        if typing_keepalive is not None:
            await typing_keepalive.__aexit__(None, None, None)
        conv_lock.release()
        if bot_user_wake_lock_acquired and bot_user_wake_lock is not None:
            bot_user_wake_lock.release()
