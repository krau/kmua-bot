from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.tools import ToolDefinition
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import common, database
from kmua.config import app_config
from kmua.database.agent_trace import AgentRunDraft, AgentRunEventDraft
from kmua.database.models import Base, ChatData, UserData
from kmua.plugins.agent import datatype, state
from kmua.plugins.agent.tools.io.prepares import (
    prepare_list,
    prepare_read,
    prepare_search,
)
from kmua.plugins.agent.tools.io.tools import list as io_list
from kmua.plugins.agent.tools.io.tools import read as io_read
from kmua.plugins.agent.tools.io.tools import search as io_search


@pytest.fixture
async def session_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    for mod in (
        "kmua.database.db.AsyncSessionFactory",
        "kmua.database.user.AsyncSessionFactory",
        "kmua.database.chat.AsyncSessionFactory",
        "kmua.database.association.AsyncSessionFactory",
    ):
        monkeypatch.setattr(mod, session_factory)

    async with session_factory() as ss:
        async with ss.begin():
            ss.add_all(
                [
                    UserData(id=1001, full_name="Alice", username="alice"),
                    UserData(id=2002, full_name="Bob", username="bob"),
                    ChatData(id=-100123, title="Python 交流群"),
                ]
            )

    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)

    # Alice DM session (older)
    await database.record_trace(
        [
            AgentRunDraft(
                kind="chat",
                status="ok",
                session_id="alice_dm_sess",
                chat_id=1001,
                user_id=1001,
                started_at=t0,
                finished_at=t0 + timedelta(seconds=2),
                duration_ms=2000,
                output_text="好的，我会记住你周三下午要交周报。",
                events=(
                    AgentRunEventDraft(
                        seq=1,
                        kind="model_request",
                        payload={
                            "messages": [
                                {
                                    "kind": "request",
                                    "parts": [
                                        {
                                            "part_kind": "user-prompt",
                                            "content": [
                                                "[当前消息|发送者:Alice|消息ID:10]\n"
                                                "用户信息: 姓名: Alice, 用户名: @alice\n"
                                                "关于用户的画像与记忆:\n身份称呼: 后端开发\n"
                                                "周三下午要交周报，别让我忘了"
                                            ],
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ),
            ),
            # Alice group session (newer) — contains unrelated group history that must be stripped
            AgentRunDraft(
                kind="chat",
                status="ok",
                session_id="alice_grp_sess",
                chat_id=-100123,
                user_id=1001,
                started_at=t0 + timedelta(hours=2),
                finished_at=t0 + timedelta(hours=2, seconds=3),
                duration_ms=3000,
                output_text="这个 asyncio gather 异常可以通过 return_exceptions=True 捕获。",
                events=(
                    AgentRunEventDraft(
                        seq=1,
                        kind="model_request",
                        payload={
                            "messages": [
                                {
                                    "kind": "request",
                                    "parts": [
                                        {
                                            "part_kind": "user-prompt",
                                            "content": (
                                                "# 群聊 - Python 交流群\n"
                                                "## 历史消息\n"
                                                "路人甲: 昨天去吃火锅 secret_bystander_token\n"
                                                "## 当前消息\n"
                                                "当前用户: Alice(1001)\n"
                                                "关于用户的记忆: (性格与风格: 直接)\n"
                                                '消息内容: "帮我看看 asyncio.gather 报错怎么处理"\n'
                                                "消息 ID: 88"
                                            ),
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ),
            ),
            # Internal non-conversation run (memory) for Alice — must be excluded!
            AgentRunDraft(
                kind="memory",
                status="ok",
                session_id="alice_mem_internal",
                chat_id=1001,
                user_id=1001,
                started_at=t0 + timedelta(hours=3),
                finished_at=t0 + timedelta(hours=3, seconds=1),
                duration_ms=1000,
                output_text="internal_memory_only_marker",
            ),
            # Bob's private session — must NEVER be visible to Alice!
            AgentRunDraft(
                kind="chat",
                status="ok",
                session_id="bob_dm_sess",
                chat_id=2002,
                user_id=2002,
                started_at=t0 + timedelta(hours=4),
                finished_at=t0 + timedelta(hours=4, seconds=1),
                duration_ms=1000,
                output_text="bob_private_secret_reply",
                events=(
                    AgentRunEventDraft(
                        seq=1,
                        kind="model_request",
                        payload={
                            "messages": [
                                {
                                    "kind": "request",
                                    "parts": [
                                        {
                                            "part_kind": "user-prompt",
                                            "content": "bob_private_secret_prompt asyncio",
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ),
            ),
        ]
    )

    await common.memstore.delete(state.session_key(1001, 1001))
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)
    yield engine
    await engine.dispose()


def _make_ctx(
    *,
    user_id: int = 1001,
    chat_id: int = 1001,
    chat_type: ChatType = ChatType.PRIVATE,
    is_scheduled_run: bool = False,
) -> Any:
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=chat_id, type=chat_type))
    deps = datatype.ContextDeps(
        client=SimpleNamespace(me=SimpleNamespace(id=999)),  # type: ignore[arg-type]
        user_id=user_id,
        chat_id=chat_id,
        message=msg,  # type: ignore[arg-type]
        is_scheduled_run=is_scheduled_run,
    )
    return SimpleNamespace(deps=deps)


async def test_session_protocol_blocked_in_groups_and_scheduled_runs(session_db) -> None:
    grp_ctx = _make_ctx(user_id=1001, chat_id=-100123, chat_type=ChatType.SUPERGROUP)
    dm_ctx = _make_ctx(user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE)
    sched_ctx = _make_ctx(
        user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE, is_scheduled_run=True
    )

    assert "only available in private chats" in await io_list(grp_ctx, "session://")
    assert "only available in private chats" in await io_read(grp_ctx, "session://latest")
    assert "only available in private chats" in await io_search(
        grp_ctx, "asyncio", path="session://"
    )

    assert "disabled during scheduled runs" in await io_list(sched_ctx, "session://")

    # Tool prepare hides session:// cleanly (no orphan lines) in groups and scheduled runs.
    for fn, prep in (
        (io_list, prepare_list),
        (io_read, prepare_read),
        (io_search, prepare_search),
    ):
        grp_def = await prep(grp_ctx, ToolDefinition(name=fn.__name__, description=fn.__doc__ or ""))
        assert grp_def is not None
        assert "session://" not in (grp_def.description or "")
        assert "private chat only" not in (grp_def.description or "")

        dm_def = await prep(dm_ctx, ToolDefinition(name=fn.__name__, description=fn.__doc__ or ""))
        assert dm_def is not None and "session://" in (dm_def.description or "")

        sched_def = await prep(
            sched_ctx, ToolDefinition(name=fn.__name__, description=fn.__doc__ or "")
        )
        if sched_def is not None:
            assert "session://" not in (sched_def.description or "")


async def test_session_list_read_and_search_cover_dm_and_groups_with_strict_user_isolation(
    session_db,
) -> None:
    dm_ctx = _make_ctx(user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE)

    # list("session://") returns both Alice's group session and DM session, never Bob's or internal runs.
    listed = await io_list(dm_ctx, "session://")
    assert "alice_grp_sess" in listed
    assert "群聊「Python 交流群」" in listed
    assert "alice_dm_sess" in listed
    assert "私聊" in listed
    assert "bob_dm_sess" not in listed
    assert "alice_mem_internal" not in listed

    # read("session://latest") opens the newest session (Alice's group session) and strips bystander history.
    latest_text = await io_read(dm_ctx, "session://latest")
    assert "alice_grp_sess" in latest_text
    assert "asyncio.gather" in latest_text
    assert "return_exceptions=True" in latest_text
    assert "secret_bystander_token" not in latest_text

    # read("session://alice_dm_sess") cleans injected ContextInfo headers.
    dm_text = await io_read(dm_ctx, "session://alice_dm_sess")
    assert "周三下午要交周报" in dm_text
    assert "用户信息:" not in dm_text

    # Reading Bob's session by exact ID is strictly rejected.
    bob_err = await io_read(dm_ctx, "session://bob_dm_sess")
    assert "Session not found" in bob_err

    # search("session://") finds hits across BOTH group and DM sessions of Alice, never Bob or bystander noise.
    hits_grp = await io_search(dm_ctx, "asyncio", path="session://", case_sensitive=False)
    assert "alice_grp_sess" in hits_grp
    assert "群聊「Python 交流群」" in hits_grp
    assert "bob_dm_sess" not in hits_grp

    hits_dm = await io_search(dm_ctx, "周报", path="session://")
    assert "alice_dm_sess" in hits_dm
    assert "私聊" in hits_dm

    hits_bystander = await io_search(dm_ctx, "secret_bystander_token", path="session://")
    assert "No past sessions matched" in hits_bystander

    # Invalid regex returns clear error.
    bad_rx = await io_search(dm_ctx, "[unclosed", path="session://", use_regex=True)
    assert "Invalid regular expression" in bad_rx


async def test_session_protocol_disabled_when_trace_off(session_db, monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)
    dm_ctx = _make_ctx(user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE)
    assert "agent_trace_enabled is off" in await io_list(dm_ctx, "session://")
    dm_def = await prepare_read(
        dm_ctx, ToolDefinition(name="read", description=io_read.__doc__ or "")
    )
    assert dm_def is not None and "session://" not in (dm_def.description or "")


async def test_session_strips_legacy_10_field_and_user_profile_memory_and_clips_long_turns(
    session_db,
) -> None:
    t1 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    long_log = "LOG_LINE_" + ("A" * 1800) + "_TAIL_END"
    await database.record_trace(
        [
            AgentRunDraft(
                kind="chat",
                status="ok",
                session_id="alice_legacy_mem_sess",
                chat_id=1001,
                user_id=1001,
                started_at=t1,
                finished_at=t1 + timedelta(seconds=1),
                duration_ms=1000,
                output_text="好的，帮你看下。",
                events=(
                    AgentRunEventDraft(
                        seq=1,
                        kind="model_request",
                        payload={
                            "messages": [
                                {
                                    "kind": "request",
                                    "parts": [
                                        {
                                            "part_kind": "user-prompt",
                                            "content": (
                                                "[当前消息|发送者:Alice|消息ID:50]\n"
                                                "用户信息: 姓名: Alice, 用户名: @alice\n"
                                                "关于用户的记忆: (性格: 直爽\n"
                                                "对你的态度: 亲近但爱吐槽 legacy_mem_token\n"
                                                "兴趣爱好: Minecraft 模组\n"
                                                "正在做的事情: 折腾机器人\n"
                                                "工作/职业: 开发者\n"
                                                "愿望/目标: 买手办\n"
                                                "担忧/烦恼: 怕代码报错\n"
                                                "技能/专长: Python\n"
                                                "与你的经历: 聊过很多次\n"
                                                "其他补充信息: 爱喝美式)\n"
                                                "附加提示: 你很喜欢这个用户\n"
                                                "<user_profile>\n身份称呼: 小爱 new_profile_token\n</user_profile>\n"
                                                "真正的问题：帮我看看今天的天气"
                                            ),
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ),
            ),
            AgentRunDraft(
                kind="chat",
                status="ok",
                session_id="alice_legacy_mem_sess",
                chat_id=1001,
                user_id=1001,
                started_at=t1 + timedelta(minutes=1),
                finished_at=t1 + timedelta(minutes=1, seconds=1),
                duration_ms=1000,
                output_text="收到日志。",
                events=(
                    AgentRunEventDraft(
                        seq=1,
                        kind="model_request",
                        payload={
                            "messages": [
                                {
                                    "kind": "request",
                                    "parts": [
                                        {
                                            "part_kind": "user-prompt",
                                            "content": long_log,
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ),
            ),
        ]
    )

    dm_ctx = _make_ctx(user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE)
    transcript = await io_read(dm_ctx, "session://alice_legacy_mem_sess")
    assert "真正的问题：帮我看看今天的天气" in transcript
    assert "legacy_mem_token" not in transcript
    assert "new_profile_token" not in transcript
    assert "对你的态度:" not in transcript
    assert "兴趣爱好:" not in transcript
    assert "工作/职业:" not in transcript
    # Long turn is clipped in multi-turn session view...
    assert "已截断" in transcript
    assert "_TAIL_END" not in transcript

    # ...and search does NOT falsely match stripped legacy or new memory blocks.
    assert "No past sessions matched" in await io_search(
        dm_ctx, "legacy_mem_token", path="session://"
    )
    assert "No past sessions matched" in await io_search(
        dm_ctx, "new_profile_token", path="session://"
    )

    # Reading the single run directly returns the full unclipped message.
    runs = await database.list_user_session_runs_with_events(1001, "alice_legacy_mem_sess")
    second_run_id = runs[1][0].id
    single = await io_read(dm_ctx, f"session://run/{second_run_id}")
    assert "_TAIL_END" in single
