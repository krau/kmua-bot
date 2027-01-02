"""Unit tests for personal companion proactive DM engine, decision gate, and tool."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pyrogram.enums
import pytest
import sqlalchemy as sa
from pydantic_ai.usage import RunUsage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from kmua import database
from kmua.config import app_config, runtime_config
from kmua.database import db as db_mod
from kmua.database.agent_companion import (
    CompanionActivitySnapshot,
    CompanionStateSnapshot,
)
from kmua.database.models import (
    AgentCompanionState,
    AgentRun,
    AgentRunEvent,
    Base,
    UserData,
)
from kmua.plugins.agent import companion, decision, quota
from kmua.plugins.agent.decision.types import (
    ChoiceAnswer,
    DecisionInput,
    DecisionQuestion,
    DecisionResult,
    NoulAnswer,
)
from kmua.plugins.agent.tools.companion import (
    manage_companion_preference,
    prepare_companion_tools,
)


@pytest.fixture
async def sqlite_companion_db(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[
                    cast(sa.Table, UserData.__table__),
                    cast(sa.Table, AgentRun.__table__),
                    cast(sa.Table, AgentRunEvent.__table__),
                    cast(sa.Table, AgentCompanionState.__table__),
                ],
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(db_mod, "AsyncSessionFactory", factory)
    monkeypatch.setattr(runtime_config, "db_is_postgres", False)
    monkeypatch.setattr(runtime_config, "db_is_sqlite", True)
    monkeypatch.setattr(runtime_config, "db_is_mysql", False)
    companion.cancel_all_companion()
    yield factory
    companion.cancel_all_companion()
    await engine.dispose()


class _FakeDecisionModel:
    protocol = "fake"
    model_name = "fake-decision"
    supports_multimodal = False

    def __init__(self, answers: dict[str, Any]) -> None:
        self._answers = answers

    async def decide(
        self,
        input_data: DecisionInput,
        questions: Mapping[str, DecisionQuestion],
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> DecisionResult:
        return DecisionResult(
            answers=dict(self._answers),
            model=self.model_name,
            protocol=self.protocol,
            usage=RunUsage(requests=1, input_tokens=120, output_tokens=20),
            latency_ms=42,
        )


def test_evaluate_pacing_adaptive_backoff_and_caps() -> None:
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    day = "2027-01-02"

    # Fresh user: tier 0 allows up to default_max_per_day (3) and 3h interval.
    fresh = CompanionStateSnapshot(user_id=1)
    v0 = companion.evaluate_pacing(
        fresh,
        now=now,
        day_bucket=day,
        default_max_per_day=3,
        max_per_day_cap=5,
        default_min_interval_hours=3.0,
    )
    assert v0.allowed is True
    assert v0.effective_max_per_day == 3
    assert v0.effective_min_interval_hours == 3.0

    # One unanswered DM in flight => effective_ignored=1 => capped at 1/day, >=12h.
    one_pending = CompanionStateSnapshot(
        user_id=1,
        daily_bucket=day,
        daily_count=1,
        last_sent_at=now - timedelta(hours=5),
        pending_reply_since=now - timedelta(hours=5),
    )
    v1_same_day = companion.evaluate_pacing(
        one_pending,
        now=now,
        day_bucket=day,
        default_max_per_day=3,
        max_per_day_cap=5,
        default_min_interval_hours=3.0,
    )
    assert v1_same_day.allowed is False
    assert v1_same_day.reason == "daily_limit_reached"
    assert v1_same_day.effective_max_per_day == 1
    assert v1_same_day.effective_min_interval_hours == 12.0

    # Next day but still within 12h interval => blocked by min_interval_cooldown.
    v1_next_day_too_soon = companion.evaluate_pacing(
        one_pending,
        now=now,
        day_bucket="2027-01-03",
        default_max_per_day=3,
        max_per_day_cap=5,
        default_min_interval_hours=3.0,
    )
    assert v1_next_day_too_soon.allowed is False
    assert v1_next_day_too_soon.reason == "min_interval_cooldown"

    # Two ignored (1 settled + 1 pending) => 48h cooldown.
    two_ignored = CompanionStateSnapshot(
        user_id=1,
        consecutive_ignored=1,
        pending_reply_since=now - timedelta(hours=24),
        last_sent_at=now - timedelta(hours=24),
        daily_bucket="2027-01-01",
        daily_count=1,
    )
    v2 = companion.evaluate_pacing(
        two_ignored,
        now=now,
        day_bucket=day,
        default_max_per_day=3,
        max_per_day_cap=5,
        default_min_interval_hours=3.0,
    )
    assert v2.allowed is False
    assert v2.reason == "min_interval_cooldown"
    assert v2.effective_min_interval_hours == 48.0

    # Three ignored => should mark dormant.
    three_ignored = CompanionStateSnapshot(
        user_id=1,
        consecutive_ignored=2,
        pending_reply_since=now - timedelta(hours=60),
        last_sent_at=now - timedelta(hours=60),
    )
    v3 = companion.evaluate_pacing(
        three_ignored,
        now=now,
        day_bucket=day,
        default_max_per_day=3,
        max_per_day_cap=5,
        default_min_interval_hours=3.0,
    )
    assert v3.allowed is False
    assert v3.should_mark_dormant is True

    # Disabled / muted always block regardless of other fields.
    disabled = CompanionStateSnapshot(user_id=1, enabled=False)
    assert (
        companion.evaluate_pacing(
            disabled,
            now=now,
            day_bucket=day,
            default_max_per_day=3,
            max_per_day_cap=5,
            default_min_interval_hours=3.0,
        ).reason
        == "disabled_by_user"
    )
    muted = CompanionStateSnapshot(user_id=1, muted_until=now + timedelta(hours=4))
    assert (
        companion.evaluate_pacing(
            muted,
            now=now,
            day_bucket=day,
            default_max_per_day=3,
            max_per_day_cap=5,
            default_min_interval_hours=3.0,
        ).reason
        == "muted"
    )


def test_is_within_active_hours_personal_and_fallback() -> None:
    # Low sample falls back to [9, 23]
    assert companion.is_within_active_hours(10, {10: 2}, 2, default_start=9, default_end=23)
    assert not companion.is_within_active_hours(3, {10: 2}, 2, default_start=9, default_end=23)

    # Night owl active around 22..02 should allow 01:00 and block 06:00
    night_counts = {22: 5, 23: 8, 0: 7, 1: 6, 2: 3}
    assert companion.is_within_active_hours(1, night_counts, 29)
    assert not companion.is_within_active_hours(6, night_counts, 29)


@pytest.mark.asyncio
async def test_eligibility_recency_whitelist_and_opt_out(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add_all(
                [
                    # u1: high affection + active within 3d + has prior DM => eligible
                    UserData(
                        id=101,
                        full_name="Close Friend",
                        is_bot=False,
                        is_real_user=True,
                        config={"affection": 1200},
                    ),
                    # u2: high affection + active 5d ago (outside 3d) => ineligible
                    UserData(
                        id=102,
                        full_name="Stale Friend",
                        is_bot=False,
                        is_real_user=True,
                        config={"affection": 1500},
                    ),
                    # u3: high affection + active within 3d + group only (no DM) => ineligible
                    UserData(
                        id=103,
                        full_name="Group Only",
                        is_bot=False,
                        is_real_user=True,
                        config={"affection": 1100},
                    ),
                    # u4: low affection => ineligible normally, eligible via whitelist bypass
                    UserData(
                        id=104,
                        full_name="Tester",
                        is_bot=False,
                        is_real_user=True,
                        config={"affection": 50},
                    ),
                ]
            )
            s.add_all(
                [
                    AgentRun(
                        kind="chat",
                        status="ok",
                        chat_id=101,
                        user_id=101,
                        started_at=now - timedelta(days=1),
                        finished_at=now - timedelta(days=1) + timedelta(seconds=3),
                        output_text="晚安呀",
                    ),
                    AgentRun(
                        kind="chat",
                        status="ok",
                        chat_id=102,
                        user_id=102,
                        started_at=now - timedelta(days=5),
                        finished_at=now - timedelta(days=5) + timedelta(seconds=2),
                        output_text="好久前聊过",
                    ),
                    AgentRun(
                        kind="chat",
                        status="ok",
                        chat_id=-100123456,
                        user_id=103,
                        started_at=now - timedelta(hours=12),
                        finished_at=now - timedelta(hours=12) + timedelta(seconds=2),
                        output_text="群里聊过",
                    ),
                ]
            )

    eligible = await database.list_companion_eligible_users(
        whitelist=[],
        whitelist_bypass_thresholds=True,
        min_affection=1000,
        active_window_days=3,
        min_recent_turns=1,
        now=now,
    )
    assert [c.user_id for c in eligible] == [101]

    # Whitelist with bypass allows tester 104 and restricts to whitelist only
    wl_eligible = await database.list_companion_eligible_users(
        whitelist=[104],
        whitelist_bypass_thresholds=True,
        min_affection=1000,
        active_window_days=3,
        min_recent_turns=1,
        now=now,
    )
    assert [c.user_id for c in wl_eligible] == [104]

    # Explicit user opt-out overrides even the whitelist
    await database.update_companion_preferences(104, enabled=False)
    wl_after_optout = await database.list_companion_eligible_users(
        whitelist=[104],
        whitelist_bypass_thresholds=True,
        min_affection=1000,
        active_window_days=3,
        min_recent_turns=1,
        now=now,
    )
    assert wl_after_optout == []


@pytest.mark.asyncio
async def test_companion_send_reply_dormancy_and_wake_lifecycle(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=201,
                    full_name="Active User",
                    is_bot=False,
                    is_real_user=True,
                    config={"affection": 1300},
                )
            )

    st1 = await database.record_companion_sent(
        201,
        track="periodic",
        hook_summary="[greeting] 早安呀",
        day_bucket="2027-01-02",
        sent_at=now,
    )
    assert st1 is not None
    assert st1.daily_count == 1
    assert st1.total_sent == 1
    assert st1.effective_ignored == 1
    assert await database.count_companion_sent_today("2027-01-02") == 1

    # User replies in DM within 24h => total_replied increments & counters reset
    changed = await database.note_companion_user_activity(
        201, is_private=True, now=now + timedelta(hours=2)
    )
    assert changed is True
    st_replied = await database.get_companion_state(201)
    assert st_replied.total_replied == 1
    assert st_replied.consecutive_ignored == 0
    assert st_replied.pending_reply_since is None

    # Mark dormant after unanswered DMs, then wake gently via group chat
    await database.record_companion_sent(
        201,
        track="periodic",
        hook_summary="test1",
        day_bucket="2027-01-03",
        sent_at=now + timedelta(days=1),
    )
    await database.mark_companion_dormant(201)
    st_dormant = await database.get_companion_state(201)
    assert st_dormant.dormant is True

    woke = await database.note_companion_user_activity(
        201, is_private=False, now=now + timedelta(days=2)
    )
    assert woke is True
    st_woke = await database.get_companion_state(201)
    assert st_woke.dormant is False
    assert st_woke.consecutive_ignored == 1


@pytest.mark.asyncio
async def test_manage_companion_preference_tool_user_and_bg_guards(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=301,
                    full_name="Pref User",
                    is_bot=False,
                    is_real_user=True,
                    config={"affection": 1200},
                )
            )

    monkeypatch.setattr(app_config, "agent_companion_max_per_day_cap", 5)

    def _make_ctx(*, is_companion_run: bool = False) -> Any:
        deps = SimpleNamespace(
            user_id=301,
            chat_id=301,
            is_scheduled_run=False,
            is_proactive_run=is_companion_run,
            is_companion_run=is_companion_run,
        )
        return SimpleNamespace(deps=deps)

    # Normal conversation: user asks kmua to stop proactive messages
    res_disable = await manage_companion_preference(_make_ctx(), "disable")
    assert "已关闭" in res_disable
    assert (await database.get_companion_state(301)).enabled is False

    # Background companion run cannot re-enable itself
    res_bg_enable = await manage_companion_preference(
        _make_ctx(is_companion_run=True), "enable"
    )
    assert "不允许" in res_bg_enable
    assert (await database.get_companion_state(301)).enabled is False

    # Normal conversation: user re-enables and customizes frequency & style
    res_enable = await manage_companion_preference(_make_ctx(), "enable")
    assert "已重新开启" in res_enable
    res_update = await manage_companion_preference(
        _make_ctx(),
        "update",
        max_per_day=99,  # clamped to cap=5
        min_interval_hours=4.0,
        group_observe_enabled=False,
        style_note="喜欢早晚安和撒娇，周末上午别太早发",
    )
    assert "5 次/天" in res_update
    st = await database.get_companion_state(301)
    assert st.max_per_day == 5
    assert st.min_interval_hours == 4.0
    assert st.group_observe_enabled is False
    assert st.style_note == "喜欢早晚安和撒娇，周末上午别太早发"

    # Background companion run may lower frequency or mute, but never raise it
    res_bg_raise = await manage_companion_preference(
        _make_ctx(is_companion_run=True),
        "update",
        min_interval_hours=1.0,
    )
    assert "不允许" in res_bg_raise
    res_bg_lower = await manage_companion_preference(
        _make_ctx(is_companion_run=True),
        "update",
        max_per_day=2,
    )
    assert "2 次/天" in res_bg_lower
    assert (await database.get_companion_state(301)).max_per_day == 2


@pytest.mark.asyncio
async def test_companion_decision_gate_periodic_group_and_zero_quota_deduction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_only: list[RunUsage] = []
    settled: list[RunUsage] = []

    async def _fake_record_only(subject: Any, usage: RunUsage | None) -> None:
        if usage is not None:
            recorded_only.append(usage)

    async def _fake_settle(subject: Any, usage: RunUsage | None) -> None:
        if usage is not None:
            settled.append(usage)

    monkeypatch.setattr(quota, "record_usage_only", _fake_record_only)
    monkeypatch.setattr(quota, "settle", _fake_settle)

    # 1. No decision model configured: group_observe fails closed; periodic honors fallback
    async def _no_spec(chat_id: int | None) -> str | None:
        return None

    monkeypatch.setattr(
        "kmua.plugins.agent.decision.gates.resolve_chat_decision_spec", _no_spec
    )
    g_no_model = await decision.screen_companion_opportunity(
        brief="群里吐槽某软件难用",
        track="group_observe",
        user_id=401,
        fallback_allow=False,
    )
    assert g_no_model.should_send is False

    p_no_model = await decision.screen_companion_opportunity(
        brief="存在 open_loops",
        track="periodic",
        user_id=401,
        fallback_allow=True,
        fallback_vibe="open_loop_followup",
    )
    assert p_no_model.should_send is True
    assert p_no_model.vibe == "open_loop_followup"

    # 2. Decision model approves practical_help with low intrusion risk
    fake_allow = _FakeDecisionModel(
        {
            "should_reach_out": NoulAnswer(probability=0.82),
            "intrusion_risk": NoulAnswer(probability=0.12),
            "vibe": ChoiceAnswer(choice="practical_help", probabilities={"practical_help": 0.85}),
        }
    )
    res_allow = await decision.evaluate_companion_opportunity(
        brief="群里吐槽某软件不好用",
        track="group_observe",
        model=cast(Any, fake_allow),
    )
    assert res_allow.should_send is True
    assert res_allow.vibe == "practical_help"

    # 3. High intrusion risk blocks outreach even when should_reach_out is high
    fake_risky = _FakeDecisionModel(
        {
            "should_reach_out": NoulAnswer(probability=0.85),
            "intrusion_risk": NoulAnswer(probability=0.65),
            "vibe": ChoiceAnswer(choice="emotional_care", probabilities={"emotional_care": 0.8}),
        }
    )
    res_risky = await decision.evaluate_companion_opportunity(
        brief="群里吵架中",
        track="group_observe",
        model=cast(Any, fake_risky),
        max_intrusion_risk=0.35,
    )
    assert res_risky.should_send is False

    # 4. Gate records usage via record_usage_only and never calls quota.settle
    async def _has_spec(chat_id: int | None) -> str | None:
        return "fake/fake-decision"

    monkeypatch.setattr(
        "kmua.plugins.agent.decision.gates.resolve_chat_decision_spec", _has_spec
    )
    monkeypatch.setattr(
        "kmua.plugins.agent.decision.tasks.make_decision_model",
        lambda spec: fake_allow,
    )
    gated = await decision.screen_companion_opportunity(
        brief="群里吐槽软件",
        track="group_observe",
        user_id=401,
    )
    assert gated.should_send is True
    assert gated.vibe == "practical_help"
    assert len(recorded_only) == 1
    assert settled == []


def test_observe_group_message_filters_and_prompt_formatting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    companion.cancel_all_companion()
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_companion_enabled", True)
    monkeypatch.setattr(app_config, "agent_companion_group_observe", True)
    monkeypatch.setattr(companion, "is_chat_allowed", lambda chat_id: True)

    # Seed eligible cache with user 501 only
    companion._eligible_cache[501] = database.CompanionCandidate(
        user_id=501,
        full_name="Alice",
        username="alice",
        affection=1300,
        lang="zh-CN",
        recent_turns=4,
        is_whitelisted=False,
        state=CompanionStateSnapshot(user_id=501, enabled=True, group_observe_enabled=True),
    )

    def _msg(uid: int, text: str, mid: int = 1) -> Any:
        return SimpleNamespace(
            id=mid,
            from_user=SimpleNamespace(id=uid, is_bot=False, full_name="User"),
            chat=SimpleNamespace(
                id=-100999,
                type=pyrogram.enums.ChatType.SUPERGROUP,
                title="闲聊群",
            ),
            text=text,
            caption=None,
            date=datetime(2027, 1, 2, 10, 0, tzinfo=UTC),
            reply_to_message=None,
        )

    # Non-eligible user is ignored O(1)
    companion.observe_group_message(_msg(999, "这个软件太难用了吧"))
    assert 999 not in companion._group_obs_buf

    # Command and too-short messages are ignored
    companion.observe_group_message(_msg(501, "/help", mid=1))
    companion.observe_group_message(_msg(501, "哈哈", mid=2))
    assert 501 not in companion._group_obs_buf

    # Real complaint is captured
    companion.observe_group_message(_msg(501, "最近用的这个笔记软件同步老是冲突，太难用了", mid=3))
    assert 501 in companion._group_obs_buf
    captured = list(companion._group_obs_buf[501])
    assert len(captured) == 1
    assert "笔记软件" in captured[0].text

    prompt_group = companion.build_companion_prompt(
        track="group_observe",
        vibe="practical_help",
        st=CompanionStateSnapshot(user_id=501, style_note="喜欢直接实用一点"),
        recent_memories=[],
        observed_messages=captured,
        activity=CompanionActivitySnapshot(),
        now=datetime(2027, 1, 2, 10, 15, tzinfo=UTC),
        tz=ZoneInfo("Asia/Shanghai"),
    )
    assert "大方自然地交代来源" in prompt_group
    assert "笔记软件" in prompt_group
    assert "EndTurn" in prompt_group

    prompt_periodic = companion.build_companion_prompt(
        track="periodic",
        vibe="affectionate_banter",
        st=CompanionStateSnapshot(user_id=501, style_note="喜欢撒娇和早晚安"),
        recent_memories=[],
        observed_messages=None,
        activity=CompanionActivitySnapshot(),
        now=datetime(2027, 1, 2, 22, 30, tzinfo=UTC),
        tz=ZoneInfo("Asia/Shanghai"),
    )
    assert "撒撒娇" in prompt_periodic
    assert "喜欢撒娇和早晚安" in prompt_periodic


@pytest.mark.asyncio
async def test_proactive_keepalive_preserves_tool_schema_and_blocks_body(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=601,
                    full_name="Cache Friend",
                    is_bot=False,
                    is_real_user=True,
                    config={"affection": 1200},
                )
            )
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_companion_enabled", True)
    monkeypatch.setattr(app_config, "agent_companion_whitelist", [601])

    proactive_ctx: Any = SimpleNamespace(
        deps=SimpleNamespace(
            user_id=601,
            chat_id=601,
            is_scheduled_run=False,
            is_proactive_run=True,
            is_companion_run=False,
        )
    )
    fake_tool_def: Any = SimpleNamespace(name="manage_companion_preference")
    # Prepare must still return tool_def during short-idle proactive keep-alive
    # so the KV prompt cache prefix stays identical to normal turns.
    prepared = await prepare_companion_tools(proactive_ctx, fake_tool_def)
    assert prepared is fake_tool_def

    # Executing inside short-idle proactive keep-alive is rejected safely.
    res = await manage_companion_preference(proactive_ctx, "disable")
    assert "disabled during proactive check-ins" in res
    assert (await database.get_companion_state(601)).enabled is True


@pytest.mark.asyncio
async def test_reply_does_not_evict_active_user_from_group_observe_cache(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=701,
                    full_name="Group Active",
                    is_bot=False,
                    is_real_user=True,
                    config={"affection": 1300},
                )
            )
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_companion_enabled", True)
    monkeypatch.setattr(app_config, "agent_companion_whitelist", [701])

    await companion.refresh_eligible_cache(force=True)
    assert companion.is_cached_eligible_user(701)

    await database.record_companion_sent(
        701,
        track="periodic",
        hook_summary="早安",
        day_bucket="2027-01-02",
    )
    await companion.note_user_activity(701, is_private=True)
    # User must remain observable in group chat right after replying in DM.
    assert companion.is_cached_eligible_user(701)


@pytest.mark.asyncio
async def test_activity_snapshot_pairs_user_text_and_uses_kmua_label(
    sqlite_companion_db: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2027, 1, 2, 14, 0, tzinfo=UTC)
    tz = ZoneInfo("Asia/Shanghai")
    async with sqlite_companion_db() as s:
        async with s.begin():
            s.add(
                UserData(
                    id=801,
                    full_name="Dialogue User",
                    is_bot=False,
                    is_real_user=True,
                    config={"affection": 1300},
                )
            )
            r_group = AgentRun(
                kind="chat",
                status="ok",
                chat_id=-100999,
                user_id=801,
                started_at=now - timedelta(hours=1),
                finished_at=now - timedelta(hours=1) + timedelta(seconds=2),
                output_text="当然可以帮你查呀",
            )
            r_dm = AgentRun(
                kind="chat",
                status="ok",
                chat_id=801,
                user_id=801,
                started_at=now - timedelta(hours=2),
                finished_at=now - timedelta(hours=2) + timedelta(seconds=2),
                output_text="晚安好梦哦",
            )
            r_no_event = AgentRun(
                kind="chat",
                status="ok",
                chat_id=-100999,
                user_id=801,
                started_at=now - timedelta(hours=3),
                finished_at=now - timedelta(hours=3) + timedelta(seconds=2),
                output_text="旧记录回复",
            )
            s.add_all([r_group, r_dm, r_no_event])
            await s.flush()
            s.add_all(
                [
                    AgentRunEvent(
                        run_id=r_group.id,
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
                                                "## 当前消息\n"
                                                "当前用户: Dialogue User\n"
                                                "<user_profile>\n身份称呼: 秘密画像\n</user_profile>\n"
                                                '消息内容: "能帮我找个替代工具吗"\n'
                                            ],
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                    AgentRunEvent(
                        run_id=r_dm.id,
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
                                                "[当前消息|发送者:Dialogue User(801)|消息ID:12]\n"
                                                "用户信息: 姓名: Dialogue User\n"
                                                "<user_profile>\n待跟进事项: 秘密\n</user_profile>\n\n"
                                                "准备睡觉啦，晚安"
                                            ],
                                        }
                                    ],
                                }
                            ]
                        },
                    ),
                ]
            )

    activity = await database.get_user_companion_activity_snapshot(
        801, local_tz=tz, now=now
    )
    assert len(activity.recent_snippets) == 3
    assert activity.recent_snippets[0].user_text == "能帮我找个替代工具吗"
    assert activity.recent_snippets[0].output_text == "当然可以帮你查呀"
    assert activity.recent_snippets[1].user_text == "准备睡觉啦，晚安"
    assert activity.recent_snippets[1].output_text == "晚安好梦哦"
    assert activity.recent_snippets[2].user_text == ""
    assert activity.recent_snippets[2].output_text == "旧记录回复"

    prompt = companion.build_companion_prompt(
        track="periodic",
        vibe="gentle_care",
        st=CompanionStateSnapshot(user_id=801),
        recent_memories=[],
        observed_messages=None,
        activity=activity,
        now=now,
        tz=tz,
    )
    assert "你曾说" not in prompt
    assert "最近几次与 kmua 的互动参考" in prompt
    assert "对方说: 能帮我找个替代工具吗 -> kmua曾说: 当然可以帮你查呀" in prompt
    assert "对方说: 准备睡觉啦，晚安 -> kmua曾说: 晚安好梦哦" in prompt
    assert "kmua曾说: 旧记录回复" in prompt
    assert "秘密画像" not in prompt

    cand = database.CompanionCandidate(
        user_id=801,
        full_name="Dialogue User",
        username=None,
        affection=1300,
        lang="zh-CN",
        recent_turns=3,
        is_whitelisted=False,
        state=CompanionStateSnapshot(user_id=801),
    )
    brief = companion._build_decision_brief(
        cand=cand,
        st=CompanionStateSnapshot(user_id=801),
        profile=None,
        recent_memories=[],
        activity=activity,
        track="periodic",
        observed_messages=None,
        now=now,
        tz=tz,
    )
    assert "你曾说" not in brief
    assert "对方说: 能帮我找个替代工具吗 -> kmua曾说: 当然可以帮你查呀" in brief
    assert "kmua曾说: 旧记录回复" in brief


