from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pyrogram
import pyrogram.enums
import pyrogram.errors
import pytest
from pydantic_ai import Agent, ModelRetry
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage

from kmua.common.memory_store import memstore, memttlcache
from kmua.config import app_config
from kmua.plugins.agent import datatype, proactive, quota, runner, state
from kmua.plugins.agent.tools.ask import AskState, ask_user
from kmua.plugins.agent.tools.io.prepares import (
    prepare_delete,
    prepare_edit,
    prepare_read,
    prepare_write,
)
from kmua.plugins.agent.tools.schedule import (
    manage_scheduled_tasks,
    prepare_schedule_tools,
)
from kmua.plugins.agent.tools.tg_ops import tg


@pytest.fixture(autouse=True)
async def _reset_proactive_state():
    proactive.cancel_all_proactive()
    yield
    proactive.cancel_all_proactive()


def _make_quota_state(*, free_left: int, credits: int = 0, exempt: bool = False):
    free_limit = 300
    free_used = max(0, free_limit - free_left)
    acc = quota.AccountState(
        scope=quota.SCOPE_USER,
        scope_id=1001,
        requests_today=1,
        free_used_credits=free_used,
        free_limit_credits=free_limit,
        billed_credits=0,
        credits=credits,
        input_tokens_today=1000,
        output_tokens_today=100,
        cache_read_tokens_today=0,
        cache_write_tokens_today=0,
    )
    return quota.QuotaState(accounts=[acc], exempt=exempt)


async def _async_return(val):
    return val


def _fake_db_user(
    user_id: int, *, is_blocked: bool = False, is_bot: bool = False, name: str = "Alice"
):
    return SimpleNamespace(
        id=user_id,
        full_name=name,
        username=name.lower(),
        is_blocked=is_blocked,
        is_bot=is_bot,
    )


async def test_schedule_proactive_scope_and_cancellation(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_allow_groups", False)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 60)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 1)
    monkeypatch.setattr(proactive, "is_chat_allowed", lambda _cid: True)

    dm_subject = quota.Subject(user_id=1001, chat_id=1001, in_group=False)
    grp_subject = quota.Subject(user_id=1001, chat_id=-100999, in_group=True)

    # Group chat is skipped by default.
    assert (
        proactive.schedule_proactive(
            chat_id=-100999,
            user_id=1001,
            is_group_chat=True,
            expected_session_id="sess-1",
            expected_history_len=2,
            instructions="sys",
            lang="zh",
            subject=grp_subject,
        )
        is None
    )

    # Private DM arms a timer and cancels cleanly when user returns.
    task = proactive.schedule_proactive(
        chat_id=1001,
        user_id=1001,
        is_group_chat=False,
        expected_session_id="sess-1",
        expected_history_len=2,
        instructions="sys",
        lang="zh",
        subject=dm_subject,
    )
    assert task is not None and not task.done()
    assert proactive.cancel_proactive(1001, 1001, reset_count=True) is True
    await asyncio.sleep(0)
    assert task.cancelled()

    # Enabling group opt-in allows group chats too.
    monkeypatch.setattr(app_config, "agent_proactive_allow_groups", True)
    grp_task = proactive.schedule_proactive(
        chat_id=-100999,
        user_id=1001,
        is_group_chat=True,
        expected_session_id="sess-2",
        expected_history_len=2,
        instructions="sys",
        lang="zh",
        subject=grp_subject,
    )
    assert grp_task is not None
    proactive.cancel_proactive(-100999, 1001, reset_count=True)


async def test_proactive_preserves_cache_prefix_and_chains_max_consecutive(
    monkeypatch,
) -> None:
    chat_id, user_id = 2002, 2002
    history = [
        ModelRequest(parts=[UserPromptPart(content="今晚吃啥")]),
        ModelResponse(parts=[TextPart(content="吃火锅呗")]),
    ]
    await memstore.set(state.session_key(chat_id, user_id), "sess-abc")
    await memttlcache.set(state.history_key(chat_id, user_id), history)

    captured: list[dict[str, object]] = []

    async def fake_run_agent(**kwargs) -> None:
        captured.append(dict(kwargs))

    class _FakeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.PRIVATE, first_name="Alice"
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    from kmua.plugins.agent import tools

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 0)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 2)
    monkeypatch.setattr(app_config, "agent_proactive_min_remaining_credits", 30)
    monkeypatch.setattr(app_config, "agent_private_chat_required_channel", "")
    monkeypatch.setattr(proactive, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(
        proactive.database,
        "get_user_by_id",
        lambda uid: _async_return(_fake_db_user(uid)),
    )
    monkeypatch.setattr(tools, "is_user_blocked", lambda _uid: _async_return(False))
    monkeypatch.setattr(tools, "get_ask_state", lambda _c, _u: _async_return(None))
    monkeypatch.setattr(
        quota, "get_state", lambda _s: _async_return(_make_quota_state(free_left=120))
    )
    monkeypatch.setattr(
        proactive,
        "_get_runtime_pipeline",
        lambda: (
            _FakeClient(),
            SimpleNamespace(name="main-agent"),
            SimpleNamespace(model_name="main-model"),
            SimpleNamespace(model_name="mm-model"),
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)

    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False)
    exact_instructions = "base prompt\n\naffection prompt"
    task = proactive.schedule_proactive(
        chat_id=chat_id,
        user_id=user_id,
        is_group_chat=False,
        expected_session_id="sess-abc",
        expected_history_len=len(history),
        instructions=exact_instructions,
        lang="zh",
        subject=subject,
    )
    assert task is not None
    await task

    # With max_consecutive=2, the 1st run chains the 2nd check-in automatically.
    second_task = proactive._pending_tasks.get((chat_id, user_id))
    assert second_task is not None
    await second_task
    assert (chat_id, user_id) not in proactive._pending_tasks

    assert len(captured) == 2
    run_kwargs = captured[0]
    deps = run_kwargs["deps"]
    assert deps.instructions == exact_instructions
    assert deps.is_scheduled_run is False
    assert deps.is_proactive_run is True
    assert run_kwargs["history"] == history
    assert run_kwargs["persist_history"] is True
    assert run_kwargs["persist_history_if_silent"] is False
    assert run_kwargs["show_typing"] is False
    assert run_kwargs["trace_kind"] == "proactive"

    # Once user returns (reset_count=True), scheduling is allowed again.
    proactive.cancel_proactive(chat_id, user_id, reset_count=True)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 1)
    task3 = proactive.schedule_proactive(
        chat_id=chat_id,
        user_id=user_id,
        is_group_chat=False,
        expected_session_id="sess-abc",
        expected_history_len=len(history),
        instructions=exact_instructions,
        lang="zh",
        subject=subject,
    )
    assert task3 is not None
    await task3
    assert len(captured) == 3


async def test_cancel_proactive_does_not_abort_inflight_delivery(monkeypatch) -> None:
    """Once sleep finishes and execution commits, cancel_proactive must not
    kill the in-flight run mid-delivery (prevents unbilled ghost messages)."""
    chat_id, user_id = 2505, 2505
    history = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[TextPart(content="yo")]),
    ]
    await memstore.set(state.session_key(chat_id, user_id), "sess-inflight")
    await memttlcache.set(state.history_key(chat_id, user_id), history)

    entered_run = asyncio.Event()
    allow_finish = asyncio.Event()
    completed = False

    async def fake_run_agent(**_kwargs) -> None:
        nonlocal completed
        entered_run.set()
        await allow_finish.wait()
        completed = True

    class _FakeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.PRIVATE, first_name="Alice"
            )

    async def fake_run_registered(_cid: int, _uid: int, coro):
        return await coro

    from kmua.plugins.agent import tools

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 0)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 2)
    monkeypatch.setattr(app_config, "agent_proactive_min_remaining_credits", 30)
    monkeypatch.setattr(app_config, "agent_private_chat_required_channel", "")
    monkeypatch.setattr(proactive, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(
        proactive.database,
        "get_user_by_id",
        lambda uid: _async_return(_fake_db_user(uid)),
    )
    monkeypatch.setattr(tools, "is_user_blocked", lambda _uid: _async_return(False))
    monkeypatch.setattr(tools, "get_ask_state", lambda _c, _u: _async_return(None))
    monkeypatch.setattr(
        quota, "get_state", lambda _s: _async_return(_make_quota_state(free_left=120))
    )
    monkeypatch.setattr(
        proactive,
        "_get_runtime_pipeline",
        lambda: (
            _FakeClient(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            fake_run_registered,
        ),
    )
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)

    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False)
    task = proactive.schedule_proactive(
        chat_id=chat_id,
        user_id=user_id,
        is_group_chat=False,
        expected_session_id="sess-inflight",
        expected_history_len=len(history),
        instructions="sys",
        lang="zh",
        subject=subject,
    )
    assert task is not None
    await entered_run.wait()

    # Detached from _pending_tasks yet still strongly referenced in _inflight_tasks.
    assert (chat_id, user_id) not in proactive._pending_tasks
    assert task in proactive._inflight_tasks

    # User sends a message while proactive run is already executing:
    # cancel_proactive resets count and does NOT cancel the committed run.
    assert proactive.cancel_proactive(chat_id, user_id, reset_count=True) is False
    allow_finish.set()
    await task
    await asyncio.sleep(0)
    assert task not in proactive._inflight_tasks
    assert completed is True
    # Because user reset counters mid-run, no 2nd consecutive timer is chained.
    assert (chat_id, user_id) not in proactive._pending_tasks


async def test_proactive_eligibility_and_error_guards(monkeypatch) -> None:
    chat_id, user_id = 3003, 3003
    history = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[TextPart(content="hello")]),
    ]
    await memstore.set(state.session_key(chat_id, user_id), "sess-guard")
    await memttlcache.set(state.history_key(chat_id, user_id), history)

    ran = 0

    async def fake_run_agent(**_kwargs) -> None:
        nonlocal ran
        ran += 1

    from kmua.plugins.agent import tools

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 0)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 2)
    monkeypatch.setattr(app_config, "agent_proactive_min_remaining_credits", 30)
    monkeypatch.setattr(app_config, "agent_private_chat_required_channel", "")
    monkeypatch.setattr(proactive, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(tools, "is_user_blocked", lambda _uid: _async_return(False))
    monkeypatch.setattr(runner, "run_agent", fake_run_agent)

    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False)

    async def _fire(expected_len: int = 2) -> None:
        t = proactive.schedule_proactive(
            chat_id=chat_id,
            user_id=user_id,
            is_group_chat=False,
            expected_session_id="sess-guard",
            expected_history_len=expected_len,
            instructions="sys",
            lang="zh",
            subject=subject,
        )
        assert t is not None
        await t

    # 1. DB-banned user -> skipped.
    monkeypatch.setattr(
        proactive.database,
        "get_user_by_id",
        lambda uid: _async_return(_fake_db_user(uid, is_blocked=True)),
    )
    monkeypatch.setattr(tools, "get_ask_state", lambda _c, _u: _async_return(None))
    monkeypatch.setattr(
        quota, "get_state", lambda _s: _async_return(_make_quota_state(free_left=150))
    )
    await _fire()
    assert ran == 0

    # 2. Low remaining quota (15 < 30) -> skipped.
    monkeypatch.setattr(
        proactive.database,
        "get_user_by_id",
        lambda uid: _async_return(_fake_db_user(uid)),
    )
    monkeypatch.setattr(
        quota, "get_state", lambda _s: _async_return(_make_quota_state(free_left=15))
    )
    await _fire()
    assert ran == 0

    # 3. Pending ask_user state -> skipped.
    monkeypatch.setattr(
        quota, "get_state", lambda _s: _async_return(_make_quota_state(free_left=150))
    )
    monkeypatch.setattr(
        tools,
        "get_ask_state",
        lambda _c, _u: _async_return(AskState(options=["a", "b"], question="pick?")),
    )
    await _fire()
    assert ran == 0

    # 4. History length changed -> skipped.
    monkeypatch.setattr(tools, "get_ask_state", lambda _c, _u: _async_return(None))
    await _fire(expected_len=len(history) + 2)
    assert ran == 0

    # 5. Transcribe mode with untranscribed BinaryContent -> skipped.
    monkeypatch.setattr(app_config, "agent_multimodal_mode", "transcribe")
    mm_history = [
        ModelRequest(
            parts=[
                UserPromptPart(
                    content=[BinaryContent(data=b"\x89PNG", media_type="image/png")]
                )
            ]
        ),
        ModelResponse(parts=[TextPart(content="nice pic")]),
    ]
    await memttlcache.set(state.history_key(chat_id, user_id), mm_history)
    await _fire(expected_len=len(mm_history))
    assert ran == 0
    monkeypatch.setattr(app_config, "agent_multimodal_mode", "native")
    await memttlcache.set(state.history_key(chat_id, user_id), history)

    # 6. client.get_chat raises PeerIdInvalid -> handled cleanly, no crash.
    class _FailingClient:
        async def get_chat(self, _cid: int):
            raise pyrogram.errors.PeerIdInvalid()

    monkeypatch.setattr(
        proactive,
        "_get_runtime_pipeline",
        lambda: (
            _FailingClient(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            lambda _c, _u, coro: coro,
        ),
    )
    await _fire()
    assert ran == 0

    # 7. Mismatched ChatType -> skipped cleanly.
    class _WrongTypeClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.SUPERGROUP, title="grp"
            )

    monkeypatch.setattr(
        proactive,
        "_get_runtime_pipeline",
        lambda: (
            _WrongTypeClient(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            lambda _c, _u, coro: coro,
        ),
    )
    await _fire()
    assert ran == 0

    # 8. Required channel non-member -> skipped cleanly.
    class _OkClient:
        async def get_chat(self, cid: int):
            return pyrogram.types.Chat(
                id=cid, type=pyrogram.enums.ChatType.PRIVATE, first_name="Alice"
            )

    monkeypatch.setattr(
        proactive,
        "_get_runtime_pipeline",
        lambda: (
            _OkClient(),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),
            None,
            lambda _c, _u, coro: coro,
        ),
    )
    monkeypatch.setattr(
        proactive, "_check_channel_requirement", lambda _c, _u: _async_return(False)
    )
    await _fire()
    assert ran == 0


async def test_runner_persist_history_if_silent_and_spoke_via_tool(monkeypatch) -> None:
    chat_id, user_id = 4004, 4004
    original_history = [
        ModelRequest(parts=[UserPromptPart(content="晚安")]),
        ModelResponse(parts=[TextPart(content="晚安~")]),
    ]
    await memttlcache.set(state.history_key(chat_id, user_id), original_history)

    typing_started = 0
    sent_texts: list[str] = []
    reply_succeeds = True

    class _FakeTyping:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            nonlocal typing_started
            typing_started += 1
            return self

        async def __aexit__(self, *_a):
            pass

        async def stop(self):
            pass

    async def fake_reply_output(_client, _message, text: str, **_kw) -> bool:
        if not reply_succeeds:
            return False
        sent_texts.append(text)
        return True

    class _FakeEndNode:
        pass

    class _FakeAgentRun:
        def __init__(self, output_val, extra_messages):
            self.next_node = _FakeEndNode()
            self.result = SimpleNamespace(output=output_val)
            self.usage = RunUsage(input_tokens=1000, output_tokens=20)
            self._new = extra_messages
            self._all = [*original_history, *extra_messages]

        def new_messages(self):
            return self._new

        def all_messages(self):
            return self._all

    next_run_box: list[_FakeAgentRun] = []

    @asynccontextmanager
    async def fake_iter(*_a, **_kw):
        yield next_run_box[0]

    monkeypatch.setattr(runner, "TypingKeepAlive", _FakeTyping)
    monkeypatch.setattr(runner, "reply_output", fake_reply_output)
    monkeypatch.setattr(runner, "_iter_with_spill_session", fake_iter)
    monkeypatch.setattr(Agent, "is_end_node", staticmethod(lambda _n: True))
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(quota, "can_start", lambda _s: _async_return(True))
    monkeypatch.setattr(quota, "settle", lambda _s, _u: _async_return(None))

    chat = pyrogram.types.Chat(
        id=chat_id, type=pyrogram.enums.ChatType.PRIVATE, first_name="Bob"
    )
    user = pyrogram.types.User(id=user_id, first_name="Bob")
    msg = pyrogram.types.Message(id=0, chat=chat, from_user=user, text="nudge")
    deps = datatype.ContextDeps(
        user_id=user_id,
        chat_id=chat_id,
        message=msg,
        client=SimpleNamespace(),  # type: ignore[arg-type]
        instructions="sys",
        history=list(original_history),
        is_proactive_run=True,
    )
    model = SimpleNamespace(model_name="deepseek-v4.1-flash")
    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False)

    async def _run_once() -> None:
        await runner.run_agent(
            agi=SimpleNamespace(),  # type: ignore[arg-type]
            client=SimpleNamespace(),  # type: ignore[arg-type]
            message=msg,
            user_id=user_id,
            chat_id=chat_id,
            user_prompt=["nudge"],
            history=list(original_history),
            deps=deps,
            multimodal_model=model,
            model=model,
            lang="zh",
            subject=subject,
            trace_kind="proactive",
            persist_history=True,
            persist_history_if_silent=False,
            show_typing=False,
        )

    # Case 1: silent EndTurn -> history untouched, no typing, no reply sent.
    silent_msgs = [
        ModelRequest(parts=[UserPromptPart(content="nudge")]),
        ModelResponse(parts=[]),
    ]
    next_run_box[:] = [_FakeAgentRun(datatype.EndTurn(reason="convo ended"), silent_msgs)]
    await _run_once()
    assert typing_started == 0
    assert sent_texts == []
    assert await memttlcache.get(state.history_key(chat_id, user_id)) == original_history

    # Case 2: failed tool call (tg sendReaction Error:) + EndTurn -> NOT persisted.
    failed_tool_msgs = [
        ModelRequest(parts=[UserPromptPart(content="nudge")]),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="tg",
                    args={"method": "sendReaction", "params": {"emoji": "👍"}},
                    tool_call_id="c1",
                )
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="tg",
                    content="Error: sendReaction requires an explicit message_id",
                    tool_call_id="c1",
                )
            ]
        ),
    ]
    next_run_box[:] = [
        _FakeAgentRun(datatype.EndTurn(reason="failed"), failed_tool_msgs)
    ]
    await _run_once()
    assert await memttlcache.get(state.history_key(chat_id, user_id)) == original_history

    # Case 3: reply_output fails (returns False) -> NOT persisted.
    reply_succeeds = False
    undelivered_msgs = [
        ModelRequest(parts=[UserPromptPart(content="nudge")]),
        ModelResponse(parts=[TextPart(content="还在吗")]),
    ]
    next_run_box[:] = [_FakeAgentRun("还在吗", undelivered_msgs)]
    await _run_once()
    assert await memttlcache.get(state.history_key(chat_id, user_id)) == original_history

    # Case 4: proactive message delivered -> persisted to history, still no typing.
    reply_succeeds = True
    spoken_msgs = [
        ModelRequest(parts=[UserPromptPart(content="nudge")]),
        ModelResponse(parts=[TextPart(content="刚才那个试出来了吗？")]),
    ]
    next_run_box[:] = [_FakeAgentRun("刚才那个试出来了吗？", spoken_msgs)]
    await _run_once()
    assert typing_started == 0
    assert sent_texts == ["刚才那个试出来了吗？"]
    assert await memttlcache.get(state.history_key(chat_id, user_id)) == [
        *original_history,
        *spoken_msgs,
    ]


def test_spoke_via_tool_filtering() -> None:
    ok_sticker = [
        ModelResponse(
            parts=[ToolCallPart(tool_name="send_sticker", args={}, tool_call_id="s1")]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="send_sticker", content="Sticker sent.", tool_call_id="s1"
                )
            ]
        ),
    ]
    assert runner._spoke_via_tool(ok_sticker) is True

    ok_image = [
        ModelResponse(
            parts=[ToolCallPart(tool_name="image_ops", args={}, tool_call_id="i1")]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="image_ops", content="Image sent.", tool_call_id="i1"
                )
            ]
        ),
    ]
    assert runner._spoke_via_tool(ok_image) is True

    non_msg_tg = [
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="tg",
                    args={"method": "blockUser", "params": {"duration_minutes": 5}},
                    tool_call_id="b1",
                )
            ]
        ),
        ModelRequest(
            parts=[ToolReturnPart(tool_name="tg", content="OK", tool_call_id="b1")]
        ),
    ]
    assert runner._spoke_via_tool(non_msg_tg) is False


def test_available_credits_math_across_account_shapes() -> None:
    # Exempt -> unlimited (None)
    assert proactive._available_credits(_make_quota_state(free_left=0, exempt=True)) is None

    # Negative debt with remaining free daily allowance -> only free_left counts
    assert proactive._available_credits(_make_quota_state(free_left=50, credits=-20)) == 50

    # Group pool respects reserve and per-user borrow cap
    user_acc = quota.AccountState(
        scope=quota.SCOPE_USER,
        scope_id=1001,
        requests_today=1,
        free_used_credits=290,
        free_limit_credits=300,
        billed_credits=0,
        credits=0,
        input_tokens_today=0,
        output_tokens_today=0,
        cache_read_tokens_today=0,
        cache_write_tokens_today=0,
    )
    chat_acc = quota.AccountState(
        scope=quota.SCOPE_CHAT,
        scope_id=-1001,
        requests_today=1,
        free_used_credits=100,
        free_limit_credits=600,
        billed_credits=0,
        credits=0,
        input_tokens_today=0,
        output_tokens_today=0,
        cache_read_tokens_today=0,
        cache_write_tokens_today=0,
    )
    qstate = quota.QuotaState(
        accounts=[user_acc, chat_acc],
        exempt=False,
        chat_borrow_used=140,
        chat_borrow_limit=150,
        chat_system_reserve=120,
    )
    # user free_left=10 + chat borrow_left=min(380, 10)=10 -> 20
    assert proactive._available_credits(qstate) == 20


async def test_proactive_keeps_tool_definitions_identical_while_blocking_at_runtime(
    monkeypatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_schedules_enabled", True)
    monkeypatch.setattr(app_config, "agent_workspace_enabled", True)

    chat = pyrogram.types.Chat(
        id=1001, type=pyrogram.enums.ChatType.PRIVATE, first_name="Alice"
    )
    live_ctx = SimpleNamespace(
        deps=datatype.ContextDeps(
            client=SimpleNamespace(),  # type: ignore[arg-type]
            user_id=1001,
            chat_id=1001,
            message=pyrogram.types.Message(id=42, chat=chat, text="hi"),
            is_scheduled_run=False,
            is_proactive_run=False,
        )
    )
    proactive_ctx = SimpleNamespace(
        deps=datatype.ContextDeps(
            client=SimpleNamespace(),  # type: ignore[arg-type]
            user_id=1001,
            chat_id=1001,
            message=pyrogram.types.Message(id=0, chat=chat, text="nudge"),
            is_scheduled_run=False,
            is_proactive_run=True,
        )
    )

    # Tool definitions stay byte-for-byte identical so KV prompt cache hits.
    for prep in (
        prepare_read,
        prepare_write,
        prepare_edit,
        prepare_delete,
        prepare_schedule_tools,
    ):
        td_live = ToolDefinition(name="t", description="work://\npersist://\nuser://")
        td_pro = ToolDefinition(name="t", description="work://\npersist://\nuser://")
        out_live = await prep(live_ctx, td_live)  # type: ignore[arg-type]
        out_pro = await prep(proactive_ctx, td_pro)  # type: ignore[arg-type]
        assert (out_live is None) == (out_pro is None)
        if out_live is not None and out_pro is not None:
            assert out_live.description == out_pro.description

    # Runtime guards still block unexpected side effects.
    with pytest.raises(ModelRetry, match="disabled during proactive check-ins"):
        await ask_user(proactive_ctx, question="要继续吗?", options=["要", "不要"])  # type: ignore[arg-type]

    block_res = await tg(proactive_ctx, "blockUser", {"duration_minutes": 10})  # type: ignore[arg-type]
    assert "disabled during proactive check-ins" in block_res

    group_chat = pyrogram.types.Chat(
        id=-1001001, type=pyrogram.enums.ChatType.SUPERGROUP, title="grp"
    )
    group_proactive_ctx = SimpleNamespace(
        deps=datatype.ContextDeps(
            client=SimpleNamespace(),  # type: ignore[arg-type]
            user_id=1001,
            chat_id=-1001001,
            message=pyrogram.types.Message(id=0, chat=group_chat, text="nudge"),
            is_scheduled_run=False,
            is_proactive_run=True,
        )
    )
    cross_res = await tg(
        group_proactive_ctx, "sendMessage", {"chat_id": 1001, "text": "hi"}  # type: ignore[arg-type]
    )
    assert "Cross-chat" in cross_res

    sched_res = await manage_scheduled_tasks(proactive_ctx, operation="list")  # type: ignore[arg-type]
    assert "disabled during proactive check-ins" in sched_res


async def test_proactive_semaphore_rebinds_across_event_loops() -> None:
    sem1 = proactive._get_semaphore()
    # Simulate stale loop reference from a prior event loop.
    proactive._proactive_sem_loop = object()  # type: ignore[assignment]
    sem2 = proactive._get_semaphore()
    assert sem2 is not sem1
    async with sem2:
        pass


def test_proactive_prompt_uses_system_reminder_and_is_stripped_in_sessions() -> None:
    from kmua.plugins.agent.tools.io.sessions import _clean_user_prompt

    prompt = proactive.build_proactive_prompt(240)
    assert prompt.startswith("<system_reminder>\n")
    assert prompt.endswith("\n</system_reminder>")
    assert "EndTurn" in prompt
    assert _clean_user_prompt(prompt, is_group=False) == ""


async def test_before_middleware_keeps_proactive_timer_on_utility_commands(
    monkeypatch,
) -> None:
    from kmua.plugins.middlewares import before

    chat_id, user_id = 5005, 5005
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 60)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 1)
    monkeypatch.setattr(proactive, "is_chat_allowed", lambda _cid: True)
    monkeypatch.setattr(
        before.database,
        "ensure_user_synced",
        lambda u: _async_return((u.id, False)),
    )
    monkeypatch.setattr(
        before, "_maybe_grant_daily_coins", lambda _uid: _async_return(None)
    )

    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=False)
    task = proactive.schedule_proactive(
        chat_id=chat_id,
        user_id=user_id,
        is_group_chat=False,
        expected_session_id="sess-cmd",
        expected_history_len=2,
        instructions="sys",
        lang="zh",
        subject=subject,
    )
    assert task is not None

    chat = pyrogram.types.Chat(
        id=chat_id, type=pyrogram.enums.ChatType.PRIVATE, first_name="Alice"
    )
    user = pyrogram.types.User(id=user_id, first_name="Alice", is_bot=False)

    # Utility slash command (/gift) must NOT cancel the armed proactive timer.
    cmd_msg = pyrogram.types.Message(id=10, chat=chat, from_user=user, text="/gift")
    await before.on_m(SimpleNamespace(), cmd_msg)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert not task.done()
    assert (chat_id, user_id) in proactive._pending_tasks

    # Regular conversational message cancels the timer cleanly.
    plain_msg = pyrogram.types.Message(id=11, chat=chat, from_user=user, text="收到啦")
    await before.on_m(SimpleNamespace(), plain_msg)  # type: ignore[arg-type]
    await task
    await asyncio.sleep(0)
    assert task.done()
    assert (chat_id, user_id) not in proactive._pending_tasks
    assert task not in proactive._inflight_tasks
