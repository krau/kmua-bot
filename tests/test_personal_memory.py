"""Tests for personal agent memory: core card upgrades, vector vault, IO tools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic_ai.usage import RunUsage
from pyrogram.enums import ChatType
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from kmua import common
from kmua.config import app_config, runtime_config
from kmua.database import db as db_mod
from kmua.database.models import Base, UserMemoryItem
from kmua.plugins.agent import (
    datatype,
    memory,
    quota,
    user_memory,
)
from kmua.plugins.agent.personal_memory import (
    PersonalMemoryConfig,
    PersonalMemoryService,
    _ConsolidationOp,
    _ConsolidationPlan,
    _ExtractedPersonalBatch,
    _ExtractedPersonalItem,
)
from kmua.plugins.agent.tools.io import profile as io_profile


def _fake_vec(text: str, dims: int = 8) -> list[float]:
    """Deterministic toy embedding with near-orthogonal topic axes for tests."""
    lower = text.casefold()
    v = [0.01] * dims
    if any(k in lower for k in ("nas", "服务器", "部署", "server", "docker")):
        v[0] = 1.0
    if any(k in lower for k in ("猫", "团子", "橘猫", "cat")):
        v[1] = 1.0
    if any(k in lower for k in ("rust", "代码", "编译", "code")):
        v[2] = 1.0
    if any(k in lower for k in ("咖啡", "拿铁", "coffee", "耶加雪菲")):
        v[3] = 1.0
    if any(k in lower for k in ("模型", "liquid", "gemini", "d1.3")):
        v[4] = 1.0
    return v


@pytest.fixture
async def sqlite_vault_service(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[PersonalMemoryService]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[Base.metadata.tables["user_memory_items"]],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(db_mod, "AsyncSessionFactory", factory)
    monkeypatch.setattr(runtime_config, "db_is_postgres", False)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    cfg = PersonalMemoryConfig(
        llm_spec="test/llm",
        embed_spec="test/embed",
        embed_dims=8,
    )
    svc = PersonalMemoryService(cfg)
    svc._ready = True

    async def _fake_embed(
        texts: list[str], *, is_query: bool = False
    ) -> tuple[list[list[float]], RunUsage | None]:
        return (
            [_fake_vec(t, dims=8) for t in texts],
            RunUsage(requests=1, input_tokens=10 * len(texts)),
        )

    monkeypatch.setattr(svc, "_embed_texts", _fake_embed)
    yield svc
    await engine.dispose()


# ----------------------------------------- 1. Core card preferences & open_loops


def test_core_profile_supports_preferences_and_open_loops_with_privacy_split() -> None:
    profile = datatype.UserMemoryProfile(
        identity="后端工程师",
        personality="直接高效",
        interests=["Rust", "手冲咖啡"],
        preferences=["代码回复不要写废话注释", "先给结论再展开"],
        open_loops=["[2026-12-31] 迁移家里 NAS 的备份脚本"],
        current_focus=["折腾个人 Agent 记忆系统"],
        relationship="配合默契",
        notes=["时区 Asia/Shanghai"],
    )
    assert datatype.resolve_memory_field("rules") == "preferences"
    assert datatype.resolve_memory_field("loops") == "open_loops"

    dm_text = profile.to_text(is_group_chat=False)
    assert "交互规则与偏好: 代码回复不要写废话注释；先给结论再展开" in dm_text
    assert "待跟进事项: [2026-12-31] 迁移家里 NAS 的备份脚本" in dm_text

    group_text = profile.to_text(is_group_chat=True)
    assert "交互偏好: 代码回复不要写废话注释；先给结论再展开" in group_text
    assert "待跟进事项" not in group_text
    assert "NAS" not in group_text

    # Legacy dict carrying both old keys and new preference/loop aliases preserves all
    migrated = datatype.UserMemoryProfile.from_any(
        {
            "works": "独立开发者",
            "extra_info": "夜猫子",
            "rules": ["直接给代码"],
            "todos": ["[2026-12-31] 升级内核"],
        }
    )
    assert migrated.identity == "独立开发者"
    assert migrated.notes == ["夜猫子"]
    assert migrated.preferences == ["直接给代码"]
    assert migrated.open_loops == ["[2026-12-31] 升级内核"]


def test_profile_and_memory_result_strip_literal_null_placeholders() -> None:
    profile = datatype.UserMemoryProfile(
        identity="null",
        personality=" None ",
        relationship="N/A",
        interests=["Rust", "null", "undefined", "手冲咖啡"],
        notes="null",  # type: ignore[arg-type]
    )
    assert profile.identity is None
    assert profile.personality is None
    assert profile.relationship is None
    assert profile.interests == ["Rust", "手冲咖啡"]
    assert profile.notes == []

    result = datatype.UserMemoryResult.model_validate(
        {
            "profile_changed": True,
            "identity": "null",
            "personality": "NONE",
            "interests": ["摄影", "null"],
            "preferences": "null",
            "affection_option": "no_change",
            "affection_change_amplitude": "null",
        }
    )
    assert result.identity is None
    assert result.personality is None
    assert result.interests == ["摄影"]
    assert result.preferences is None
    assert result.affection_change_amplitude is None


# ----------------------------------------- 2. Vault CRUD, privacy, thresholds, SUPERSEDE


@pytest.mark.asyncio
async def test_vault_add_search_privacy_thresholds_and_delete(
    sqlite_vault_service: PersonalMemoryService,
) -> None:
    svc = sqlite_vault_service
    uid = 42001

    id_priv = await svc.add_direct(
        user_id=uid,
        content="2026-12-20 家里新买的 NAS 部署 docker 备份脚本遇到权限坑",
        kind="episode",
        visibility="private",
        importance=0.8,
        happened_at=datetime(2026, 12, 20, tzinfo=UTC),
    )
    id_shared = await svc.add_direct(
        user_id=uid,
        content="养了一只叫团子的橘猫",
        kind="fact",
        visibility="shared",
        importance=0.85,
    )

    # Exact duplicate add_direct returns existing id without creating a duplicate row
    dup_id = await svc.add_direct(
        user_id=uid,
        content="养了一只叫团子的橘猫",
        kind="fact",
        visibility="shared",
    )
    assert dup_id == id_shared

    # Private chat search finds relevant NAS item and filters orthogonal cat item
    dm_hits = await svc.search(
        user_id=uid, query="上次 NAS 服务器部署怎么样了", is_group_chat=False, limit=5
    )
    assert [h.id for h in dm_hits] == [id_priv]
    assert "2026-12-20" in dm_hits[0].format_line()

    # Unrelated query scores ~0.50 (< default 0.65 threshold) -> empty result
    unrelated_hits = await svc.search(
        user_id=uid, query="今天适合喝什么咖啡", is_group_chat=False, limit=5
    )
    assert unrelated_hits == []

    # Group chat search MUST NOT leak private items
    group_hits = await svc.search(
        user_id=uid, query="NAS 服务器部署", is_group_chat=True, limit=5, min_score=0.0
    )
    assert all(h.id != id_priv for h in group_hits)
    assert all(h.visibility == "shared" for h in group_hits)

    # Group chat search still finds shared items
    cat_hits = await svc.search(
        user_id=uid, query="家里养的橘猫叫什么", is_group_chat=True, limit=5
    )
    assert [h.id for h in cat_hits] == [id_shared]

    # Delete by id and keyword
    assert await svc.delete_item(uid, id_priv) is True
    assert await svc.delete_item(uid, id_priv) is False
    removed = await svc.delete_matching(uid, "团子")
    assert removed == 1


@pytest.mark.asyncio
async def test_vault_extract_and_atomic_supersede_uses_short_indices(
    sqlite_vault_service: PersonalMemoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = sqlite_vault_service
    uid = 42002

    old_id = await svc.add_direct(
        user_id=uid,
        content="线上决策模型正在使用 Gemini Decision",
        kind="project",
        visibility="private",
        importance=0.75,
        happened_at=datetime(2026, 12, 28, tzinfo=UTC),
    )

    class _FakeExtractAgent:
        async def run(self, user_prompt: str) -> Any:
            return SimpleNamespace(
                output=_ExtractedPersonalBatch(
                    items=[
                        _ExtractedPersonalItem(
                            content="线上决策模型已经从 Gemini 换成 Liquid d1.3",
                            kind="project",
                            visibility="shared",  # DM must downgrade to private!
                            importance=0.85,
                            happened_date="2026-12-29",
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=200, output_tokens=40),
            )

    seen_prompts: list[str] = []

    class _FakeConsolidateAgent:
        async def run(self, user_prompt: str) -> Any:
            seen_prompts.append(user_prompt)
            return SimpleNamespace(
                output=_ConsolidationPlan(
                    operations=[
                        _ConsolidationOp(
                            action="SUPERSEDE",
                            content="线上决策模型已经从 Gemini 换成 Liquid d1.3",
                            kind="project",
                            visibility="shared",
                            importance=0.85,
                            happened_date="2026-12-29",
                            target_idx=1,
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=220, output_tokens=45),
            )

    svc._extract_agent = _FakeExtractAgent()  # type: ignore[assignment]
    svc._consolidate_agent = _FakeConsolidateAgent()  # type: ignore[assignment]
    monkeypatch.setattr(svc, "_ensure_clients", lambda: None)

    res = await svc.extract_and_store(
        user_id=uid,
        dialogue_text="对方: 我把决策模型换成 Liquid d1.3 了",
        is_group_chat=False,
        source_chat_id=uid,
    )
    assert res.superseded == 1
    assert len(res.item_ids) == 1
    new_id = res.item_ids[0]
    assert new_id != old_id
    # Prompt used compact idx=1, never exposing raw 18-digit Snowflake IDs to LLM
    assert "idx=1" in seen_prompts[0]
    assert str(old_id) not in seen_prompts[0]

    hits = await svc.search(
        user_id=uid, query="现在用什么决策模型", is_group_chat=False, limit=5
    )
    assert [h.id for h in hits] == [new_id]
    assert hits[0].visibility == "private"
    assert "Liquid d1.3" in hits[0].content

    async with db_mod.AsyncSessionFactory() as s:
        old_row = (
            await s.execute(sa.select(UserMemoryItem).where(UserMemoryItem.id == old_id))
        ).scalar_one()
        assert old_row.superseded_by == new_id


@pytest.mark.asyncio
async def test_group_consolidation_cannot_see_or_promote_private_dm_memory(
    sqlite_vault_service: PersonalMemoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critical privacy regression: group-chat consolidation must never read private items."""
    svc = sqlite_vault_service
    uid = 42009

    priv_id = await svc.add_direct(
        user_id=uid,
        content="私密计划：家里 NAS 服务器密码和备份方案",
        kind="project",
        visibility="private",
        importance=0.9,
    )

    class _GroupExtract:
        async def run(self, user_prompt: str) -> Any:
            return SimpleNamespace(
                output=_ExtractedPersonalBatch(
                    items=[
                        _ExtractedPersonalItem(
                            content="在群里聊了聊 NAS 服务器折腾经验",
                            kind="episode",
                            visibility="shared",
                            importance=0.6,
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=100, output_tokens=30),
            )

    consolidate_called = False

    class _ShouldNotSeePrivate:
        async def run(self, user_prompt: str) -> Any:
            nonlocal consolidate_called
            consolidate_called = True
            raise AssertionError(
                f"Group consolidation should not have seen private item: {user_prompt}"
            )

    svc._extract_agent = _GroupExtract()  # type: ignore[assignment]
    svc._consolidate_agent = _ShouldNotSeePrivate()  # type: ignore[assignment]
    monkeypatch.setattr(svc, "_ensure_clients", lambda: None)

    res = await svc.extract_and_store(
        user_id=uid,
        dialogue_text="对方: 我也在折腾 NAS",
        is_group_chat=True,
        source_chat_id=-100999,
    )
    assert consolidate_called is False
    assert res.added == 1

    # Private row stays intact and private; group search only returns the new shared row
    async with db_mod.AsyncSessionFactory() as s:
        priv_row = (
            await s.execute(sa.select(UserMemoryItem).where(UserMemoryItem.id == priv_id))
        ).scalar_one()
        assert priv_row.visibility == "private"
        assert priv_row.superseded_by is None


@pytest.mark.asyncio
async def test_clear_epoch_aborts_inflight_vault_write(
    sqlite_vault_service: PersonalMemoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = sqlite_vault_service
    uid = 42010

    class _SlowExtract:
        async def run(self, user_prompt: str) -> Any:
            # Simulate user clearing all memory while extraction LLM is in flight
            user_memory._user_clear_epochs[uid] = (
                user_memory.get_user_clear_epoch(uid) + 1
            )
            return SimpleNamespace(
                output=_ExtractedPersonalBatch(
                    items=[
                        _ExtractedPersonalItem(
                            content="应该被放弃的过时私密记忆",
                            kind="fact",
                            visibility="private",
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=50, output_tokens=20),
            )

    svc._extract_agent = _SlowExtract()  # type: ignore[assignment]
    svc._consolidate_agent = _SlowExtract()  # type: ignore[assignment]
    monkeypatch.setattr(svc, "_ensure_clients", lambda: None)

    res = await svc.extract_and_store(
        user_id=uid, dialogue_text="对方: 记住我叫老王", is_group_chat=False
    )
    assert res.added == 0
    async with db_mod.AsyncSessionFactory() as s:
        count = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(UserMemoryItem)
                .where(UserMemoryItem.user_id == uid)
            )
        ).scalar_one()
        assert count == 0


# ----------------------------------------- 3. IO tool security & lifecycle guards


@pytest.mark.asyncio
async def test_io_user_memory_write_search_delete_and_guards(
    sqlite_vault_service: PersonalMemoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_user_long_memory", True)
    svc = sqlite_vault_service
    uid = 42004
    fake_msg = SimpleNamespace(chat=SimpleNamespace(id=uid, type=ChatType.PRIVATE))
    deps = datatype.ContextDeps(
        client=SimpleNamespace(),  # type: ignore[arg-type]
        user_id=uid,
        chat_id=uid,
        message=fake_msg,  # type: ignore[arg-type]
        personal_memory=svc,
    )
    ctx = SimpleNamespace(deps=deps)

    # Oversized vault payload (> 500 chars) must be rejected
    with pytest.raises(ValueError, match="too long"):
        await io_profile._write_user_memory(
            ctx,  # type: ignore[arg-type]
            "/current/memory/project",
            "x" * 600,
        )

    # Supports `preference` as well as `project`
    pref_out = await io_profile._write_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory/preference",
        "写 Rust 代码喜欢显式错误处理",
    )
    assert "Stored personal preference memory" in pref_out

    write_out = await io_profile._write_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory/project",
        "正在重构 Rust 异步爬虫项目的并发调度器",
    )
    assert "Stored personal project memory" in write_out

    search_out = await io_profile._search_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory?kind=project",
        "Rust 项目进展",
        max_results=5,
    )
    assert "Rust 异步爬虫" in search_out

    # Cross-user access denied
    with pytest.raises(ValueError, match="Only the current user"):
        await io_profile._search_user_memory(
            ctx,  # type: ignore[arg-type]
            "/999999/memory",
            "Rust",
        )

    # Proactive run cannot delete user memories
    deps.is_proactive_run = True
    pro_del = await io_profile._delete_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory",
    )
    assert "disabled during proactive" in pro_del
    deps.is_proactive_run = False

    # Scheduled run cannot search or write user memories
    deps.is_scheduled_run = True
    assert "disabled during scheduled" in await io_profile._search_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory",
        "Rust",
    )
    assert "disabled during scheduled" in await io_profile._write_user_memory(
        ctx,  # type: ignore[arg-type]
        "/current/memory/fact",
        "test",
    )
    deps.is_scheduled_run = False

    # Delete specific item by id
    item_id = search_out.split("[#", 1)[1].split(" ", 1)[0]
    del_out = await io_profile._delete_user_memory(
        ctx,  # type: ignore[arg-type]
        f"/current/memory/item/{item_id}",
    )
    assert f"Deleted personal memory item #{item_id}" in del_out


@pytest.mark.asyncio
async def test_flush_per_chat_preserves_other_chat_turns_and_skips_vault_on_portrait_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = 42015
    memory.clear_pending_user_turns(uid)
    memory._dialogue_memory_inflight.discard(uid)
    cooldown_key = memory.state.agent_memory_update_key(uid)
    await common.memttlcache.delete(cooldown_key)

    monkeypatch.setattr(memory, "_get_memory_agent", lambda: object())
    now = datetime.now(UTC)
    memory._dialogue_turns_buf[uid] = [
        memory.DialogueTurn(
            chat_id=uid,
            chat_name="",
            is_group=False,
            date=now,
            user_text="DM turn",
            bot_reply="DM reply",
        ),
        memory.DialogueTurn(
            chat_id=-1001,
            chat_name="G1",
            is_group=True,
            date=now,
            user_text="Group turn",
            bot_reply="Group reply",
        ),
    ]
    memory._dialogue_last_subject[uid] = quota.Subject(
        user_id=uid, chat_id=-1001, in_group=True
    )

    # Flush only chat_id=-1001 -> DM turn stays untouched in buffer
    captured_batches: list[list[memory.DialogueTurn]] = []

    async def _fake_run(
        user_id: int,
        batch: list[memory.DialogueTurn],
        subject: quota.Subject,
        ck: str,
    ) -> None:
        captured_batches.append(batch)
        memory._dialogue_memory_inflight.discard(user_id)

    monkeypatch.setattr(memory, "_run_dialogue_memory_update", _fake_run)
    spawned: list[asyncio.Task[Any]] = []
    orig_spawn = common.spawn
    monkeypatch.setattr(
        common,
        "spawn",
        lambda coro, *, name=None: (t := orig_spawn(coro, name=name), spawned.append(t))[0],
    )

    ok = await memory.flush_user_dialogue_turns(uid, chat_id=-1001)
    assert ok is True
    await asyncio.gather(*spawned)
    assert len(captured_batches) == 1
    assert [t.chat_id for t in captured_batches[0]] == [-1001]
    assert [t.chat_id for t in memory._dialogue_turns_buf[uid]] == [uid]
    memory.clear_pending_user_turns(uid)


@pytest.mark.asyncio
async def test_recent_vault_item_included_in_consolidation_even_when_low_similarity(
    sqlite_vault_service: PersonalMemoryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recent agent io.write summaries must enter consolidation candidates to prevent duplicates."""
    svc = sqlite_vault_service
    uid = 42020
    now = datetime.now(UTC)

    # Simulate an agent io.write summary with orthogonal toy vector (no topic keyword overlap)
    recent_id = await svc.add_direct(
        user_id=uid,
        content="2027-01-01 跨年夜约定每天晚上互道晚安并互推一首日系歌",
        kind="episode",
        visibility="private",
        importance=0.85,
        happened_at=now,
    )

    class _ExtractWithDifferentTopic:
        async def run(self, user_prompt: str) -> Any:
            return SimpleNamespace(
                output=_ExtractedPersonalBatch(
                    items=[
                        _ExtractedPersonalItem(
                            content="平时喜欢听咖啡馆风格轻音乐，跨年夜互相推了歌",
                            kind="preference",
                            visibility="private",
                            importance=0.65,
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=80, output_tokens=20),
            )

    seen_prompts: list[str] = []

    class _ConsolidateDedups:
        async def run(self, user_prompt: str) -> Any:
            seen_prompts.append(user_prompt)
            return SimpleNamespace(
                output=_ConsolidationPlan(
                    operations=[
                        _ConsolidationOp(
                            action="NONE",
                            content="平时喜欢听咖啡馆风格轻音乐，跨年夜互相推了歌",
                            kind="preference",
                            visibility="private",
                            target_idx=1,
                        )
                    ]
                ),
                usage=RunUsage(requests=1, input_tokens=90, output_tokens=20),
            )

    svc._extract_agent = _ExtractWithDifferentTopic()  # type: ignore[assignment]
    svc._consolidate_agent = _ConsolidateDedups()  # type: ignore[assignment]
    monkeypatch.setattr(svc, "_ensure_clients", lambda: None)

    res = await svc.extract_and_store(
        user_id=uid,
        dialogue_text="对方: 跨年夜互推歌曲很开心",
        is_group_chat=False,
        now=now,
    )
    assert len(seen_prompts) == 1
    assert "跨年夜约定每天晚上互道晚安" in seen_prompts[0]
    assert res.added == 0
    assert recent_id > 0

    # Group consolidation must STILL never see that recent private item
    group_consolidate_called = False

    class _GroupShouldNotSeeRecentPrivate:
        async def run(self, user_prompt: str) -> Any:
            nonlocal group_consolidate_called
            group_consolidate_called = True
            raise AssertionError(f"Leaked recent private item to group: {user_prompt}")

    svc._consolidate_agent = _GroupShouldNotSeeRecentPrivate()  # type: ignore[assignment]
    res_grp = await svc.extract_and_store(
        user_id=uid,
        dialogue_text="对方: 在群里聊了咖啡",
        is_group_chat=True,
        source_chat_id=-100888,
        now=now,
    )
    assert group_consolidate_called is False
    assert res_grp.added == 1


def test_format_dialogue_turns_normalizes_local_and_aware_timestamps_to_utc() -> None:
    from datetime import timedelta, timezone

    tz_plus8 = timezone(timedelta(hours=8))
    aware_plus8 = datetime(2027, 1, 1, 8, 35, tzinfo=tz_plus8)
    turn = memory.DialogueTurn(
        chat_id=1001,
        chat_name="",
        is_group=False,
        date=aware_plus8,
        user_text="早安",
        bot_reply="早安呀",
    )
    formatted = memory.format_dialogue_turns([turn])
    assert "2027-01-01 00:35 UTC 对方: 早安" in formatted

    # Naive local datetime should match .astimezone(UTC), never print raw local wall time as UTC
    naive_local = datetime(2027, 1, 1, 8, 35)
    expected_utc = naive_local.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    turn_naive = memory.DialogueTurn(
        chat_id=1001,
        chat_name="",
        is_group=False,
        date=naive_local,
        user_text="测试时区",
        bot_reply="收到",
    )
    assert expected_utc in memory.format_dialogue_turns([turn_naive])
