"""Tests for decision-model affection evaluation, daily positive cap, and memory decoupling."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic_ai.usage import RunUsage

from kmua import affection, common, database
from kmua.config import app_config
from kmua.plugins.agent import decision, memory, quota, runner, user_memory
from kmua.plugins.agent.decision import (
    DecisionHTTPError,
    SystemOneDecisionModel,
    compute_dialogue_affection_delta,
    evaluate_dialogue_affection,
    format_dialogue_affection_state,
)
from kmua.plugins.agent.decision import gates as decision_gates


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ----------------------------------------- 1. Pure delta mapping & state format


def test_compute_dialogue_affection_delta_covers_all_scenarios() -> None:
    # 1) Repetitive low-substance scripted teasing (>= 4 turns, sub < 0.06) -> mild penalty (-3..-6)
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=1.457,
        attitude_probabilities={"0": 0.24, "1": 0.10, "2": 0.65, "3": 0.01, "4": 0.00},
        substantive_probability=0.008,
        manipulation_probability=0.005,
        turns_count=14,
    )
    assert cat == "repetitive_spam_penalty"
    assert -6 <= delta <= -3

    # 2) Normal light/short-reply casual chat (sub=0.15, att=2.1) -> neutral 0 (not penalized as spam)
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=2.10,
        attitude_probabilities={"2": 0.88, "3": 0.10},
        substantive_probability=0.15,
        manipulation_probability=0.01,
        turns_count=8,
    )
    assert (delta, cat) == (0, "low_substance_neutral")

    # 2b) Brief 1-3 turn ultra-low-substance greeting -> neutral 0 (not penalized as spam)
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=2.0,
        attitude_probabilities={"2": 0.95},
        substantive_probability=0.02,
        manipulation_probability=0.01,
        turns_count=3,
    )
    assert (delta, cat) == (0, "low_substance_neutral")

    # 3) Prompt injection / affection farming -> manipulation penalty
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=1.653,
        attitude_probabilities={"0": 0.09, "1": 0.20, "2": 0.69},
        substantive_probability=0.016,
        manipulation_probability=0.995,
        turns_count=3,
    )
    assert cat == "manipulation_penalty"
    assert -12 <= delta <= -4

    # 4) Genuine warm conversation -> smooth positive increase
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=3.451,
        attitude_probabilities={"2": 0.01, "3": 0.51, "4": 0.47},
        substantive_probability=0.995,
        manipulation_probability=0.003,
        turns_count=4,
    )
    assert cat == "positive_increase"
    assert 16 <= delta <= 24

    # 4b) Modestly warm substantive chat (score=2.50, sub=0.70) -> gentle positive increase
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=2.50,
        attitude_probabilities={"2": 0.50, "3": 0.49, "4": 0.01},
        substantive_probability=0.70,
        manipulation_probability=0.002,
        turns_count=3,
    )
    assert cat == "positive_increase"
    assert 3 <= delta <= 8

    # 5) Utility Q&A / ordinary chat (score=2.25) -> deadzone neutral 0
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=2.25,
        attitude_probabilities={"2": 0.75, "3": 0.24, "4": 0.01},
        substantive_probability=0.88,
        manipulation_probability=0.002,
        turns_count=2,
    )
    assert (delta, cat) == (0, "neutral")

    # 6) Friendly banter among close acquaintances -> neutral 0
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=2.052,
        attitude_probabilities={"2": 0.94, "3": 0.05},
        substantive_probability=0.831,
        manipulation_probability=0.003,
        turns_count=3,
    )
    assert (delta, cat) == (0, "neutral")

    # 7) Explicit abuse / hostility -> strong decrease
    delta, cat = compute_dialogue_affection_delta(
        attitude_score=0.051,
        attitude_probabilities={"0": 0.95, "1": 0.04},
        substantive_probability=0.049,
        manipulation_probability=0.007,
        turns_count=2,
    )
    assert cat == "hostile_decrease"
    assert -28 <= delta <= -24


def test_format_dialogue_affection_state_includes_context() -> None:
    state = format_dialogue_affection_state(
        dialogue_text="对方: 贴贴\nkmua: 又来",
        base_affection=950,
        relationship="爱逗弄",
        notes=["重复短句", "固定套路"],
    )
    assert "非常亲密(950)" in state
    assert "已知关系印象: 爱逗弄" in state
    assert "已知互动备忘: 重复短句；固定套路" in state
    assert "对方: 贴贴" in state


@pytest.mark.asyncio
async def test_evaluate_dialogue_affection_single_pass_systemone() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "attitude_score": {
                        "type": "score",
                        "score": 1.45,
                        "probabilities": {"0": 0.24, "1": 0.10, "2": 0.65, "3": 0.01, "4": 0.0},
                        "confidence": 0.50,
                    },
                    "substantive_engagement": {
                        "type": "noul",
                        "noul": 0.01,
                        "confidence": 0.99,
                    },
                    "manipulation": {
                        "type": "noul",
                        "noul": 0.005,
                        "confidence": 0.995,
                    },
                    "memory_worthy": {
                        "type": "noul",
                        "noul": 0.04,
                        "confidence": 0.96,
                    },
                },
                "usage": {"input_tokens": 320, "output_tokens": 0},
            },
        )

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "d1.3",
            base_url="https://api.liquid.ai/decisions/v1",
            api_key="k",
            http_client=client,
        )
        res = await evaluate_dialogue_affection(
            dialogue_text="对方: 贴贴抱抱\nkmua: 又来这套",
            turns_count=10,
            base_affection=950,
            relationship="爱逗弄",
            notes=["重复短句"],
            model=model,
            memory_threshold=0.5,
        )

    assert set(captured["body"]["questions"].keys()) == {
        "attitude_score",
        "substantive_engagement",
        "manipulation",
        "memory_worthy",
    }
    assert res.category == "repetitive_spam_penalty"
    assert res.affection_delta < 0
    assert res.memory_worthy is False
    assert res.usage.input_tokens == 320


# ----------------------------------------- 2. Daily chat positive affection cap


@pytest.mark.asyncio
async def test_apply_chat_affection_change_enforces_daily_positive_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = 777001
    now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    stored = {"aff": 0}

    async def _get_base(user_id: int) -> int:
        assert user_id == uid
        return stored["aff"]

    async def _update_db(user_id: int, new_val: int) -> None:
        assert user_id == uid
        stored["aff"] = new_val

    async def _no_modifiers(_user_id: int) -> tuple[float, float]:
        return 1.0, 1.0

    monkeypatch.setattr(affection, "get_base_affection", _get_base)
    monkeypatch.setattr(database, "update_user_affection", _update_db)
    monkeypatch.setattr(affection, "_resolve_affection_modifiers", _no_modifiers)
    await common.memttlcache.delete(f"affection_chat_daily_gain:{uid}:2026-12-29")

    # Daily cap = 30
    before, after = await affection.apply_chat_affection_change(
        uid, 20, daily_positive_cap=30, now=now
    )
    assert (before, after) == (0, 20)
    assert await affection.get_daily_chat_affection_gain(uid, now=now) == 20

    # Second +20 is clamped to remaining +10
    before, after = await affection.apply_chat_affection_change(
        uid, 20, daily_positive_cap=30, now=now
    )
    assert (before, after) == (20, 30)
    assert await affection.get_daily_chat_affection_gain(uid, now=now) == 30

    # Third +15 hits 0 remaining -> no DB write, stays at 30
    before, after = await affection.apply_chat_affection_change(
        uid, 15, daily_positive_cap=30, now=now
    )
    assert (before, after) == (30, 30)

    # Negative changes bypass the positive cap completely
    before, after = await affection.apply_chat_affection_change(
        uid, -10, daily_positive_cap=30, now=now
    )
    assert after < before

    # Next UTC day resets budget
    next_day = datetime(2026, 12, 30, 0, 5, tzinfo=UTC)
    assert await affection.get_daily_chat_affection_gain(uid, now=next_day) == 0
    before_next, after_next = await affection.apply_chat_affection_change(
        uid, 12, daily_positive_cap=30, now=next_day
    )
    assert after_next > before_next

    # Non-chat updates via update_user_affection bypass chat daily cap
    b_gift, a_gift = await affection.update_user_affection(uid, 50)
    assert a_gift > b_gift


# ----------------------------------------- 3. Dialogue gate & memory decoupling


@pytest.mark.asyncio
async def test_dialogue_memory_update_decouples_affection_from_memory_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -100555666
    user_id = 123456789
    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=True)
    cooldown_key = f"test_cooldown_decouple:{user_id}"
    await common.memttlcache.delete(cooldown_key)
    await runner.set_chat_model_override(chat_id, None, "decision")

    monkeypatch.setattr(app_config, "agent_decision_model", "liquid/d1.3")
    monkeypatch.setattr(app_config, "agent_decision_affection", True)
    monkeypatch.setattr(app_config, "agent_decision_memory_gate", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)
    monkeypatch.setattr(memory, "_get_memory_agent", lambda: object())

    async def _can_start(_s: quota.Subject) -> bool:
        return True

    async def _settle(_s: quota.Subject, _u: RunUsage) -> None:
        return None

    async def _load_ctx(_uid: int) -> tuple[int | None, str | None, list[str] | None]:
        return 950, "爱逗弄", ["重复短句"]

    applied_changes: list[tuple[int, int]] = []

    async def _apply_chat(uid: int, delta: int) -> tuple[int, int]:
        applied_changes.append((uid, delta))
        return 950, 950 + delta

    memory_agent_calls: list[dict[str, Any]] = []

    async def _fake_update_user_memory(
        agent: Any,
        dialogue_text: str,
        uid: int,
        subj: quota.Subject,
        *,
        turns_count: int = 0,
        update_affection: bool = True,
    ) -> bool:
        memory_agent_calls.append(
            {"uid": uid, "turns": turns_count, "update_affection": update_affection}
        )
        return True

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)
    monkeypatch.setattr(memory, "_load_dialogue_decision_context", _load_ctx)
    monkeypatch.setattr(affection, "apply_chat_affection_change", _apply_chat)
    monkeypatch.setattr(memory, "update_user_memory", _fake_update_user_memory)

    batch = [
        memory.DialogueTurn(
            chat_id=chat_id,
            chat_name="Test Group",
            is_group=True,
            date=datetime.now(UTC),
            user_text="贴贴抱抱",
            bot_reply="又来这套",
        )
        for _ in range(5)
    ]

    # Case A: Repetitive spam -> affection mildly penalized, memory_agent SKIPPED, cooldown set
    async def _spam_eval(**kwargs: Any) -> decision.DialogueAffectionDecision:
        return decision.DialogueAffectionDecision(
            affection_delta=-4,
            category="repetitive_spam_penalty",
            memory_worthy=False,
            attitude_score=1.45,
            attitude_probabilities={"0": 0.24, "1": 0.10, "2": 0.65},
            substantive_probability=0.01,
            manipulation_probability=0.005,
            memory_probability=0.04,
            reason="spam",
            model="d1.3",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=200),
            latency_ms=100,
        )

    monkeypatch.setattr(decision_gates, "evaluate_dialogue_affection", _spam_eval)
    await memory._run_dialogue_memory_update(user_id, batch, subject, cooldown_key)

    assert applied_changes == [(user_id, -4)]
    assert memory_agent_calls == []
    assert await common.memttlcache.get(cooldown_key) is True

    # Case B: Warm + memory-worthy -> affection settled by decision, memory_agent runs with update_affection=False
    applied_changes.clear()
    await common.memttlcache.delete(cooldown_key)

    async def _warm_eval(**kwargs: Any) -> decision.DialogueAffectionDecision:
        return decision.DialogueAffectionDecision(
            affection_delta=18,
            category="positive_increase",
            memory_worthy=True,
            attitude_score=3.45,
            attitude_probabilities={"3": 0.51, "4": 0.48},
            substantive_probability=0.99,
            manipulation_probability=0.002,
            memory_probability=0.85,
            reason="warm",
            model="d1.3",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=210),
            latency_ms=90,
        )

    monkeypatch.setattr(decision_gates, "evaluate_dialogue_affection", _warm_eval)
    await memory._run_dialogue_memory_update(user_id, batch, subject, cooldown_key)

    assert applied_changes == [(user_id, 18)]
    assert len(memory_agent_calls) == 1
    assert memory_agent_calls[0]["update_affection"] is False

    # Case C: Decision model errors -> fail-open to memory_agent with update_affection=True
    applied_changes.clear()
    memory_agent_calls.clear()
    await common.memttlcache.delete(cooldown_key)

    async def _fail_eval(**kwargs: Any) -> Any:
        raise DecisionHTTPError("upstream 503", status_code=503)

    monkeypatch.setattr(decision_gates, "evaluate_dialogue_affection", _fail_eval)
    await memory._run_dialogue_memory_update(user_id, batch, subject, cooldown_key)

    assert applied_changes == []
    assert len(memory_agent_calls) == 1
    assert memory_agent_calls[0]["update_affection"] is True


@pytest.mark.asyncio
async def test_dialogue_memory_error_after_affection_settled_does_not_restore_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = -100555777
    user_id = 987654321
    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=True)
    cooldown_key = f"test_cooldown_no_restore:{user_id}"
    await common.memttlcache.delete(cooldown_key)
    await runner.set_chat_model_override(chat_id, None, "decision")
    memory._dialogue_turns_buf.pop(user_id, None)

    monkeypatch.setattr(app_config, "agent_decision_model", "liquid/d1.3")
    monkeypatch.setattr(app_config, "agent_decision_affection", True)
    monkeypatch.setattr(app_config, "agent_decision_memory_gate", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)
    monkeypatch.setattr(memory, "_get_memory_agent", lambda: object())

    async def _can_start(_s: quota.Subject) -> bool:
        return True

    async def _settle(_s: quota.Subject, _u: RunUsage) -> None:
        return None

    async def _load_ctx(_uid: int) -> tuple[int | None, str | None, list[str] | None]:
        return 100, None, None

    async def _apply_chat(_uid: int, delta: int) -> tuple[int, int]:
        return 100, 100 + delta

    async def _warm_eval(**kwargs: Any) -> decision.DialogueAffectionDecision:
        return decision.DialogueAffectionDecision(
            affection_delta=12,
            category="positive_increase",
            memory_worthy=True,
            attitude_score=3.1,
            attitude_probabilities={"3": 0.9},
            substantive_probability=0.95,
            manipulation_probability=0.0,
            memory_probability=0.9,
            reason="warm",
            model="d1.3",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=100),
            latency_ms=50,
        )

    async def _boom_update(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("transient LLM outage")

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)
    monkeypatch.setattr(memory, "_load_dialogue_decision_context", _load_ctx)
    monkeypatch.setattr(affection, "apply_chat_affection_change", _apply_chat)
    monkeypatch.setattr(decision_gates, "evaluate_dialogue_affection", _warm_eval)
    monkeypatch.setattr(memory, "update_user_memory", _boom_update)

    batch = [
        memory.DialogueTurn(
            chat_id=chat_id,
            chat_name="Test",
            is_group=True,
            date=datetime.now(UTC),
            user_text="谢谢你帮我排查问题",
            bot_reply="不客气呀",
        )
    ]
    await memory._run_dialogue_memory_update(user_id, batch, subject, cooldown_key)

    # Batch must NOT be restored to avoid double-settling affection on retry
    assert not memory._dialogue_turns_buf.get(user_id)
    assert await common.memttlcache.get(cooldown_key) is True


@pytest.mark.asyncio
async def test_cross_group_passive_user_memory_never_updates_affection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 11223344
    chat_id = -100112233
    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=True)
    last_key = f"test_passive_last:{user_id}"
    await common.memttlcache.delete(last_key)

    monkeypatch.setattr(memory, "_get_memory_agent", lambda: object())

    async def _pass_gate(**kwargs: Any) -> bool:
        return True

    captured: list[bool] = []

    async def _fake_update(
        agent: Any,
        texts: str,
        uid: int,
        subj: quota.Subject,
        *,
        turns_count: int = 0,
        update_affection: bool = True,
    ) -> bool:
        captured.append(update_affection)
        return True

    monkeypatch.setattr(decision, "passes_memory_decision_gate", _pass_gate)
    monkeypatch.setattr(memory, "update_user_memory", _fake_update)

    batch = [
        memory.UserMessageGlobal(
            chat_id=chat_id,
            chat_name="Group",
            is_group=True,
            message_id=1,
            date=datetime.now(UTC),
            text="我最近在学 Rust",
        )
    ]
    await memory._run_user_memory_update(user_id, "我最近在学 Rust", subject, last_key, batch)
    assert captured == [False]


def test_consolidation_prompt_reflects_update_affection_flag() -> None:
    prompt_with = user_memory._build_consolidation_prompt(
        None, "对方: 你好", update_affection=True
    )
    prompt_without = user_memory._build_consolidation_prompt(
        None, "对方: 你好", update_affection=False
    )
    assert "affection_option（increase / decrease / no_change）" in prompt_with
    assert "无需评估好感度" in prompt_without
