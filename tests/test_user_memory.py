from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from pydantic_ai.usage import RunUsage
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import common, database
from kmua.database.models import Base, UserData
from kmua.plugins.agent import datatype, quota, state, user_memory
from kmua.plugins.agent import memory as memory_plugin
from kmua.plugins.agent.tools.io.profile import _extended_profile
from kmua.plugins.agent.tools.io.tools import delete, write


@pytest.fixture
async def memory_db(monkeypatch):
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
                    UserData(
                        id=1001,
                        full_name="Alice",
                        username="alice",
                        config={"coins": 1000, "affection": 10},
                    ),
                    UserData(
                        id=2002,
                        full_name="Bob",
                        username="bob",
                        config={"coins": 1000, "affection": 0},
                    ),
                ]
            )

    for uid in (1001, 2002):
        memory_plugin.clear_pending_user_turns(uid)
        for key in (
            state.memory_key(uid),
            f"user_memory_update_throttle:{uid}",
            state.agent_memory_update_key(uid),
            f"gift_recent_event:{uid}",
            f"gift_active_buffs:{uid}",
        ):
            await common.memttlcache.delete(key)

    yield engine
    for uid in (1001, 2002):
        memory_plugin.clear_pending_user_turns(uid)
    await engine.dispose()


def _make_ctx(*, user_id: int, chat_id: int, chat_type: ChatType) -> Any:
    msg = SimpleNamespace(id=1, chat=SimpleNamespace(id=chat_id, type=chat_type))
    deps = datatype.ContextDeps(
        client=SimpleNamespace(me=SimpleNamespace(id=999)),  # type: ignore[arg-type]
        user_id=user_id,
        chat_id=chat_id,
        message=msg,  # type: ignore[arg-type]
    )
    return SimpleNamespace(deps=deps)


def test_user_memory_result_validates_affection_and_consolidates_portrait() -> None:
    # Invalid option/missing amplitude fails inside Pydantic validation (real retries).
    with pytest.raises(ValidationError):
        datatype.UserMemoryResult(
            affection_option="invalid_opt",  # type: ignore[arg-type]
            affection_change_amplitude="small",
        )
    with pytest.raises(ValidationError):
        datatype.UserMemoryResult(
            affection_option="increase",  # type: ignore[arg-type]
            affection_change_amplitude=None,
        )

    existing = datatype.UserMemoryProfile(
        identity="前端开发，住上海",
        personality="说话幽默直接",
        interests=["Rust", "摄影"],
        current_focus=["准备跳槽", "失眠烦恼"],
        relationship="经常一起吐槽",
        notes=["不要剧透番剧"],
    )

    # None preserves untouched fields; non-None replaces stale entries cleanly; clear_fields clears.
    delta = datatype.UserMemoryResult(
        profile_changed=True,
        identity="后端开发，搬到杭州了",
        current_focus=["适应新团队"],
        clear_fields=["notes"],
        affection_option=datatype.AffectionOption.INCREASE,
        affection_change_amplitude=datatype.AffectionChangeAmplitude.SMALL,
    )
    merged = delta.apply_to(existing)
    assert merged.identity == "后端开发，搬到杭州了"
    assert merged.personality == "说话幽默直接"
    assert merged.interests == ["Rust", "摄影"]
    assert merged.current_focus == ["适应新团队"]
    assert merged.relationship == "经常一起吐槽"
    assert merged.notes == []

    # Privacy filter: group chat only renders public fields (personality, interests, relationship).
    group_text = merged.to_text(is_group_chat=True)
    assert "说话幽默直接" in group_text
    assert "Rust" in group_text
    assert "经常一起吐槽" in group_text
    assert "杭州" not in group_text
    assert "新团队" not in group_text

    dm_text = merged.to_text(is_group_chat=False)
    assert "杭州" in dm_text
    assert "新团队" in dm_text


async def test_legacy_cache_migration_and_privacy_scoped_profile_read(memory_db) -> None:
    # Seed legacy 10-field dict in memttlcache (simulating pre-refactor Redis data).
    legacy_payload = {
        "disposition": ["直爽"],
        "interests": ["吉他"],
        "skills": ["Python"],
        "works": ["全栈工程师"],
        "worries": ["最近加班焦虑"],
        "attitudes_to_you": ["很信任"],
        "extra_info": ["不吃香菜"],
    }
    await common.memttlcache.set(state.memory_key(1001), legacy_payload, ttl=3600)

    profile = await user_memory.get_user_memory(1001)
    assert profile is not None
    assert profile.identity == "全栈工程师"
    assert profile.personality == "直爽"
    assert set(profile.interests) == {"吉他", "Python"}
    assert profile.current_focus == ["最近加班焦虑"]
    assert profile.relationship == "很信任"
    assert profile.notes == ["不吃香菜"]
    # Legacy cache key was cleaned up and persisted to DB.
    assert await common.memttlcache.get(state.memory_key(1001)) is None
    assert await database.get_user_memory_row(1001) is not None

    # Private self-read returns all 6 fields.
    dm_ext = await _extended_profile(1001, ("memory",), is_group_chat=False, is_self=True)
    assert dm_ext["memory"]["identity"] == "全栈工程师"
    assert dm_ext["memory"]["current_focus"] == ["最近加班焦虑"]
    assert dm_ext["memory"]["notes"] == ["不吃香菜"]

    # Group read (even for self) and cross-user read MUST filter out private fields!
    grp_ext = await _extended_profile(1001, ("memory",), is_group_chat=True, is_self=True)
    assert set(grp_ext["memory"].keys()) == {"personality", "interests", "relationship"}
    other_ext = await _extended_profile(1001, ("memory",), is_group_chat=False, is_self=False)
    assert set(other_ext["memory"].keys()) == {"personality", "interests", "relationship"}


async def test_io_write_legacy_alias_and_delete_memory_tool(memory_db) -> None:
    ctx = _make_ctx(user_id=1001, chat_id=1001, chat_type=ChatType.PRIVATE)

    # Write using canonical field & legacy alias (`extra_info` -> `notes`, `disposition` -> `personality`).
    assert "Stored in user memory [notes]" in await write(
        ctx, "user://current/memory/extra_info", "不吃香菜"
    )
    assert "Stored in user memory [notes]" in await write(
        ctx, "user://current/memory", "喜欢喝美式"
    )
    assert "Stored in user memory [personality]" in await write(
        ctx, "user://current/memory/disposition", "温和礼貌"
    )

    profile = await user_memory.get_user_memory(1001)
    assert profile is not None
    assert profile.notes == ["不吃香菜", "喜欢喝美式"]
    assert profile.personality == "温和礼貌"

    # Keyword-matched deletion removes only matching item.
    res = await delete(ctx, "user://current/memory/notes?match=香菜")
    assert "Removed 1 item" in res
    profile = await user_memory.get_user_memory(1001)
    assert profile is not None and profile.notes == ["喜欢喝美式"]

    # Cannot delete another user's memory.
    denied = await delete(ctx, "user://2002/memory")
    assert "Only the current user's memory" in denied

    # Full clear deletes DB row cleanly.
    res_all = await delete(ctx, "user://current/memory")
    assert "Cleared all personal memory" in res_all
    assert await user_memory.get_user_memory(1001) is None


async def test_update_user_memory_persists_portrait_and_updates_affection(
    memory_db, monkeypatch
) -> None:
    async def _allow_quota(_subject: quota.Subject) -> bool:
        return True

    async def _noop_settle(_subject: quota.Subject, _usage: Any) -> None:
        return None

    monkeypatch.setattr(quota, "can_start", _allow_quota)
    monkeypatch.setattr(quota, "settle", _noop_settle)

    class _FakeMemoryAgent:
        def __init__(self, output: datatype.UserMemoryResult) -> None:
            self.output = output
            self.prompts: list[str] = []

        async def run(self, *, output_type: Any, user_prompt: str) -> Any:
            self.prompts.append(user_prompt)
            return SimpleNamespace(output=self.output, usage=RunUsage())

    fake_agent = _FakeMemoryAgent(
        datatype.UserMemoryResult(
            profile_changed=True,
            identity="叫小爱，在读计算机",
            interests=["猫猫", "算法"],
            affection_option=datatype.AffectionOption.INCREASE,
            affection_change_amplitude=datatype.AffectionChangeAmplitude.MEDIUM,
        )
    )
    subject = quota.Subject(user_id=1001, chat_id=1001, in_group=False)
    turns_text = memory_plugin.format_dialogue_turns(
        [
            memory_plugin.DialogueTurn(
                chat_id=1001,
                chat_name="",
                is_group=False,
                date=datetime(2026, 12, 21, 8, 0, tzinfo=UTC),
                user_text="叫我小爱就好，我在读计算机，超喜欢猫猫",
                bot_reply="好呀小爱！我记住啦～",
            )
        ]
    )
    assert "对方:" in turns_text and "kmua:" in turns_text
    assert "你(AI):" not in turns_text

    ok = await user_memory.update_user_memory(
        fake_agent,  # type: ignore[arg-type]
        turns_text,
        1001,
        subject,
        turns_count=2,
    )
    assert ok is True
    row = await database.get_user_memory_row(1001)
    assert row is not None and row.turn_count == 2
    profile = await user_memory.get_user_memory(1001)
    assert profile is not None and profile.identity == "叫小爱，在读计算机"
    # Affection increased from 10.
    assert (await database.get_user_config(1001)).affection > 10


async def test_paired_dialogue_idle_and_threshold_triggers(
    memory_db, monkeypatch
) -> None:
    flushed: list[tuple[int, str]] = []

    async def _fake_update(agent: Any, text: str, uid: int, subject: Any, *, turns_count: int = 0) -> bool:
        flushed.append((uid, text))
        return True

    monkeypatch.setattr(memory_plugin, "_get_memory_agent", lambda: object())
    monkeypatch.setattr(memory_plugin, "update_user_memory", _fake_update)
    monkeypatch.setattr(memory_plugin.app_config, "agent", True)
    monkeypatch.setattr(memory_plugin, "_USER_MEMORY_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(memory_plugin, "_USER_MEMORY_TURN_TRIGGER", 4)
    monkeypatch.setattr(memory_plugin, "_USER_MEMORY_IDLE_MIN_TURNS", 2)

    subject = quota.Subject(user_id=1001, chat_id=1001, in_group=False)
    # 1 turn does not trigger idle flush.
    memory_plugin.record_dialogue_turn(
        user_id=1001,
        chat_id=1001,
        chat_name="",
        is_group=False,
        user_text="早安",
        bot_reply="早安呀",
        subject=subject,
    )
    await asyncio.sleep(0.08)
    assert flushed == []

    # 2nd turn reaches IDLE_MIN_TURNS -> flushes automatically after idle window!
    memory_plugin.record_dialogue_turn(
        user_id=1001,
        chat_id=1001,
        chat_name="",
        is_group=False,
        user_text="我今天开始学 Rust 了",
        bot_reply="加油！有报错可以问我",
        subject=subject,
    )
    await asyncio.sleep(0.12)
    assert len(flushed) == 1
    assert flushed[0][0] == 1001
    assert "学 Rust" in flushed[0][1] and "有报错可以问我" in flushed[0][1]


def test_alembic_user_memories_migration_upgrade_and_downgrade() -> None:
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "d7e8f9a0b1c2_add_user_memories_table.py"
    )
    spec = importlib.util.spec_from_file_location("user_memories_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE user_data (id BIGINT PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        insp = sa.inspect(conn)
        assert insp.has_table("user_memories")
        cols = {c["name"] for c in insp.get_columns("user_memories")}
        assert {"user_id", "profile", "turn_count", "created_at", "updated_at"}.issubset(cols)

        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert not sa.inspect(conn).has_table("user_memories")


def test_list_item_char_cap_fifo_and_default_trigger_thresholds() -> None:
    assert memory_plugin._USER_MEMORY_TURN_TRIGGER == 20
    assert memory_plugin._USER_MEMORY_IDLE_MIN_TURNS == 5
    assert memory_plugin._USER_MEMORY_IDLE_SECONDS == 1800
    assert memory_plugin._USER_MEMORY_COOLDOWN_SECONDS == 3600

    long_item = "这是一个很长的条目，" * 25
    profile = datatype.UserMemoryProfile(
        interests=[f"tag-{i}" for i in range(10)] + [long_item],
        current_focus=[f"focus-{i}" for i in range(6)],
    )
    assert len(profile.interests) == 6
    assert len(profile.interests[-1]) <= 180
    assert profile.interests[-1].endswith("…")
    assert profile.interests[0] == "tag-5"  # oldest items evicted FIFO
    assert len(profile.current_focus) == 4
    assert profile.current_focus[0] == "focus-2"

    # Legacy semicolon-joined blobs split into clean clauses instead of brutal mid-word slicing.
    migrated = datatype.UserMemoryProfile.from_legacy_dict(
        {"interests": ["Minecraft 模组；算法建模；加密货币"]}
    )
    assert migrated.interests == ["Minecraft 模组", "算法建模", "加密货币"]


async def test_focus_soft_expiry_touch_renewal_and_dormant_eviction(memory_db) -> None:
    import time
    from datetime import timedelta

    now_ts = time.time()
    # Alice: focus is 40 days old, row updated_at is 10 days old (active user).
    await database.upsert_user_memory(
        1001,
        {
            "identity": "软件工程师",
            "current_focus": ["准备上个月的面试"],
            "_focus_updated_at": int(now_ts - 86400 * 40),
            "_profile_updated_at": int(now_ts - 86400 * 40),
        },
    )
    await database.touch_user_memory_row(
        1001, now=datetime.now(UTC) - timedelta(days=10)
    )
    # Bob: dormant for 200 days.
    await database.upsert_user_memory(
        2002,
        {"identity": "沉睡用户"},
    )
    await database.touch_user_memory_row(
        2002, now=datetime.now(UTC) - timedelta(days=200)
    )

    # Reading for prompt strips stale >30d current_focus, keeps identity, and touches updated_at (>7d old).
    alice_prompt = await user_memory.get_user_memory(1001, for_prompt=True, touch=True)
    assert alice_prompt is not None
    assert alice_prompt.identity == "软件工程师"
    assert alice_prompt.current_focus == []

    # Alice's updated_at was refreshed to ~now.
    alice_row = await database.get_user_memory_row(1001)
    assert alice_row is not None
    alice_ts = alice_row.updated_at
    if alice_ts.tzinfo is None:
        alice_ts = alice_ts.replace(tzinfo=UTC)
    assert (datetime.now(UTC) - alice_ts).total_seconds() < 60

    # 180-day retention sweep evicts dormant Bob but keeps Alice.
    removed = await database.delete_user_memories_before(
        datetime.now(UTC) - timedelta(days=180)
    )
    assert removed == 1
    assert await database.get_user_memory_row(2002) is None
    assert await database.get_user_memory_row(1001) is not None


async def test_portrait_reinjected_after_handoff_compaction(memory_db) -> None:
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from pydantic_ai_harness.compaction._summary import summary_request

    from kmua.plugins.agent import prompt as agent_prompt

    await user_memory.store_user_memory_fact(1001, "identity", "叫小爱")
    fake_user = SimpleNamespace(id=1001, full_name="Alice", username="alice")
    fake_user_data = SimpleNamespace(
        id=1001,
        full_name="Alice",
        username="alice",
        user_config=SimpleNamespace(lang="zh-CN"),
    )

    # 1. Empty history (first turn): injects <user_profile> and user_data, no append_prompt.
    c1 = await agent_prompt.build_ctx_info(
        message=None,  # type: ignore[arg-type]
        user=fake_user,  # type: ignore[arg-type]
        user_data=fake_user_data,
        history=[],
        is_group_chat=False,
    )
    assert c1 is not None and c1.append_prompt is None
    assert "<user_profile>" in c1.to_text() and "叫小爱" in c1.to_text()

    # 2. Normal follow-up turn (no compaction): returns None (preserves KV cache).
    normal_hist = [ModelRequest(parts=[UserPromptPart(content="hello")])]
    c2 = await agent_prompt.build_ctx_info(
        message=None,  # type: ignore[arg-type]
        user=fake_user,  # type: ignore[arg-type]
        user_data=fake_user_data,
        history=normal_hist,
        is_group_chat=False,
    )
    assert c2 is None

    # 3. Right after handoff compaction: automatically re-injects <user_profile> once!
    compacted_hist = [summary_request("Earlier chat summary")]
    c3 = await agent_prompt.build_ctx_info(
        message=None,  # type: ignore[arg-type]
        user=fake_user,  # type: ignore[arg-type]
        user_data=fake_user_data,
        history=compacted_hist,
        is_group_chat=False,
    )
    assert c3 is not None and c3.user_data is None
    assert "<user_profile>" in c3.to_text() and "叫小爱" in c3.to_text()

    # 4. Subsequent turn after <user_profile> was already re-injected: stops repeating!
    post_reinject_hist = [
        summary_request("Earlier chat summary"),
        ModelRequest(parts=[UserPromptPart(content=f"{c3.to_text()}\n继续聊")]),
    ]
    c4 = await agent_prompt.build_ctx_info(
        message=None,  # type: ignore[arg-type]
        user=fake_user,  # type: ignore[arg-type]
        user_data=fake_user_data,
        history=post_reinject_hist,
        is_group_chat=False,
    )
    assert c4 is None


async def test_user_memory_still_consolidates_when_quota_exhausted_without_charging_debt(
    memory_db, monkeypatch
) -> None:
    from kmua import affection as affection_mod

    user_id = 1001
    settled: list[str] = []

    async def _deny_quota(_subject: quota.Subject) -> bool:
        return False

    async def _record_settle(_subject: quota.Subject, _usage: Any) -> None:
        settled.append("settle")

    async def _record_only(_subject: quota.Subject, _usage: Any) -> None:
        settled.append("record_only")

    monkeypatch.setattr(quota, "can_start", _deny_quota)
    monkeypatch.setattr(quota, "settle", _record_settle)
    monkeypatch.setattr(quota, "record_usage_only", _record_only)

    class _FakeMemoryAgent:
        async def run(self, **_kwargs):
            return SimpleNamespace(
                output=datatype.UserMemoryResult(
                    profile_changed=True,
                    relationship="经常交流的老朋友",
                    affection_option=datatype.AffectionOption.INCREASE,
                    affection_change_amplitude=datatype.AffectionChangeAmplitude.MEDIUM,
                ),
                usage=RunUsage(requests=1, input_tokens=500, output_tokens=50),
            )

    before = await affection_mod.get_base_affection(user_id)
    ok = await user_memory.update_user_memory(
        _FakeMemoryAgent(),  # type: ignore[arg-type]
        "对方: 今天聊得很开心\nkmua: 我也是呀~",
        user_id,
        quota.Subject(user_id=user_id, chat_id=user_id, in_group=False),
        turns_count=6,
    )

    assert ok is True
    assert settled == ["record_only"]
    assert await affection_mod.get_base_affection(user_id) > before
    stored = await user_memory.get_user_memory(user_id)
    assert stored is not None and stored.relationship == "经常交流的老朋友"
    assert "与kmua的关系: 经常交流的老朋友" in stored.to_text(is_group_chat=False)
    assert "与kmua的关系: 经常交流的老朋友" in stored.to_text(is_group_chat=True)
