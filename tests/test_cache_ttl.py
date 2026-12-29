"""Tests for heuristic per-model KV prompt-cache TTL estimation and integration."""

from __future__ import annotations

import random
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)

from kmua.common.memory_store import memttlcache
from kmua.config import ProviderConfig, app_config
from kmua.plugins.agent import cache_ttl, history, proactive, quota, state
from kmua.plugins.agent.cache_ttl import (
    CacheObservation,
    compute_cold_history_idle_seconds,
    compute_proactive_idle_seconds,
    estimate_cache_ttl,
)


def _obs(
    idle_s: float,
    hit_rate: float,
    *,
    count: int = 1,
    input_tokens: int = 12_000,
    age_s: float = 0.0,
    now_ts: float = 1_800_000_000.0,
) -> list[CacheObservation]:
    return [
        CacheObservation(
            idle_seconds=idle_s,
            hit_rate=hit_rate,
            input_tokens=input_tokens,
            observed_at=now_ts - age_s,
        )
        for _ in range(count)
    ]


# ----------------------------------------- 1. Core estimator across provider types


def test_estimate_strict_5min_provider_adapts_tight_proactive_and_cold_thresholds() -> None:
    now = 1_800_000_000.0
    samples = [
        *_obs(45, 0.90, count=20, now_ts=now),
        *_obs(150, 0.89, count=10, now_ts=now),
        *_obs(260, 0.88, count=10, now_ts=now),
        *_obs(360, 0.06, count=10, now_ts=now),
        *_obs(600, 0.05, count=10, now_ts=now),
        *_obs(36_000, 0.05, count=6, now_ts=now),
    ]
    est = estimate_cache_ttl(samples, model_key="claude-sonnet", source="online", now_ts=now)

    assert est.source == "online"
    assert est.caching_supported is True
    assert est.observed_decay is True
    assert est.warm_ttl_seconds is not None and 220 <= est.warm_ttl_seconds <= 320
    assert est.cold_ttl_seconds is not None and 300 <= est.cold_ttl_seconds <= 420

    cold_s, cold_reason = compute_cold_history_idle_seconds(
        est, default_seconds=7200, min_seconds=300, max_seconds=14400, adaptive=True
    )
    proactive_s, pro_reason = compute_proactive_idle_seconds(
        est, default_seconds=240, min_seconds=120, max_seconds=1800, adaptive=True
    )
    assert 300 <= cold_s <= 450, cold_reason
    assert 180 <= proactive_s <= 260, pro_reason


def test_estimate_long_lru_provider_expands_proactive_and_tightens_cold_threshold() -> None:
    """Modeled on real tiered-LRU cache decay (~30m inflection, ~60-90m cold)."""
    now = 1_800_000_000.0
    samples = [
        *_obs(40, 0.83, count=50, now_ts=now),
        *_obs(150, 0.82, count=20, now_ts=now),
        *_obs(250, 0.81, count=15, now_ts=now),
        *_obs(500, 0.79, count=15, now_ts=now),
        *_obs(1100, 0.82, count=15, now_ts=now),
        *_obs(1600, 0.69, count=15, now_ts=now),
        *_obs(2400, 0.46, count=15, now_ts=now),
        *_obs(3300, 0.32, count=15, now_ts=now),
        *_obs(4800, 0.12, count=15, now_ts=now),
        *_obs(6500, 0.13, count=15, now_ts=now),
        *_obs(40_000, 0.05, count=20, now_ts=now),
    ]
    est = estimate_cache_ttl(samples, model_key="deepseek-lru", source="db", now_ts=now)

    assert est.caching_supported is True
    assert est.observed_decay is True
    assert est.warm_ttl_seconds is not None and 1200 <= est.warm_ttl_seconds <= 2200
    assert est.cold_ttl_seconds is not None and 3000 <= est.cold_ttl_seconds <= 4600

    cold_s, _ = compute_cold_history_idle_seconds(
        est, default_seconds=7200, min_seconds=300, max_seconds=14400, adaptive=True
    )
    proactive_s, _ = compute_proactive_idle_seconds(
        est, default_seconds=240, min_seconds=120, max_seconds=360, adaptive=True
    )
    assert 3000 <= cold_s <= 4600
    assert proactive_s == 360


def test_estimate_uncached_provider_uses_min_cold_and_default_proactive() -> None:
    now = 1_800_000_000.0
    samples = [
        *_obs(30, 0.0, count=15, now_ts=now),
        *_obs(120, 0.02, count=10, now_ts=now),
    ]
    est = estimate_cache_ttl(samples, model_key="no-cache-model", source="online", now_ts=now)

    assert est.caching_supported is False
    cold_s, cold_reason = compute_cold_history_idle_seconds(
        est, default_seconds=7200, min_seconds=300, max_seconds=14400, adaptive=True
    )
    proactive_s, pro_reason = compute_proactive_idle_seconds(
        est, default_seconds=240, min_seconds=120, max_seconds=1800, adaptive=True
    )
    assert cold_s == 300
    assert "no-cache" in cold_reason
    assert proactive_s == 240
    assert "no-cache" in pro_reason


def test_estimate_right_censored_never_shrinks_cold_or_proactive_prematurely() -> None:
    """When only short-idle warm turns have been observed, stay conservative."""
    now = 1_800_000_000.0
    samples = [
        *_obs(40, 0.88, count=12, now_ts=now),
        *_obs(110, 0.86, count=8, now_ts=now),
    ]
    est = estimate_cache_ttl(samples, model_key="new-model", source="online", now_ts=now)

    assert est.caching_supported is True
    assert est.observed_decay is False
    assert est.cold_ttl_seconds is None

    cold_s, cold_reason = compute_cold_history_idle_seconds(
        est, default_seconds=7200, min_seconds=300, max_seconds=14400, adaptive=True
    )
    proactive_s, _ = compute_proactive_idle_seconds(
        est, default_seconds=240, min_seconds=120, max_seconds=1800, adaptive=True
    )
    assert cold_s == 7200
    assert "censored" in cold_reason
    assert proactive_s == 240


def test_estimate_insufficient_and_disabled_fallbacks() -> None:
    now = 1_800_000_000.0
    # Too few samples + below minimum input token threshold
    samples = [
        *_obs(40, 0.90, count=2, input_tokens=10_000, now_ts=now),
        *_obs(50, 0.90, count=20, input_tokens=1_500, now_ts=now),
    ]
    est = estimate_cache_ttl(samples, model_key="tiny", source="online", now_ts=now)
    assert est.source == "insufficient"

    cold_s, _ = compute_cold_history_idle_seconds(est, default_seconds=7200, adaptive=True)
    proactive_s, _ = compute_proactive_idle_seconds(est, default_seconds=240, adaptive=True)
    assert cold_s == 7200
    assert proactive_s == 240

    # Explicit disable via default_seconds=0 always returns 0
    assert compute_cold_history_idle_seconds(est, default_seconds=0, adaptive=True)[0] == 0
    # Explicit adaptive=False always returns static defaults
    assert compute_cold_history_idle_seconds(est, default_seconds=3600, adaptive=False) == (3600, "static")
    assert compute_proactive_idle_seconds(est, default_seconds=180, adaptive=False) == (180, "static")


# ----------------------------------------- 2. Online tracking & anti-pollution


def test_record_turn_observation_guards_against_pollution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_ttl.reset_state()
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {
            "p1": ProviderConfig(url="https://api.vendor-a.example/v1", key="k1"),
            "p2": ProviderConfig(url="https://api.vendor-b.example/v1", key="k2"),
        },
    )
    t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)

    # First turn only establishes the anchor (no prior anchor -> None)
    obs0 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p1/shared-model",
        model_name="shared-model",
        prev_last_activity=None,
        run_started_at=t0,
        first_input_tokens=10_000,
        first_cache_read_tokens=0,
    )
    assert obs0 is None

    # Normal consecutive turn 120s later -> recorded
    t1 = t0 + timedelta(seconds=120)
    obs1 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p1/shared-model",
        model_name="shared-model",
        prev_last_activity=t0,
        run_started_at=t1,
        first_input_tokens=11_000,
        first_cache_read_tokens=9_900,
    )
    assert obs1 is not None
    assert obs1.idle_seconds == pytest.approx(120.0)
    assert obs1.hit_rate == pytest.approx(0.9)

    # Prefix shrank sharply (compaction/prune) -> ignored to prevent feedback loop
    t2 = t1 + timedelta(seconds=60)
    obs2 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p1/shared-model",
        model_name="shared-model",
        prev_last_activity=t1,
        run_started_at=t2,
        first_input_tokens=5_000,
        first_cache_read_tokens=100,
    )
    assert obs2 is None

    # Switching provider for the same model_name -> ignored on transition turn
    t3 = t2 + timedelta(seconds=60)
    obs3 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p2/shared-model",
        model_name="shared-model",
        prev_last_activity=t2,
        run_started_at=t3,
        first_input_tokens=6_000,
        first_cache_read_tokens=0,
    )
    assert obs3 is None

    # Invalidate session (e.g. after cold-cache prune) -> next turn skipped
    cache_ttl.invalidate_session(100, 1)
    t4 = t3 + timedelta(seconds=60)
    obs4 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p2/shared-model",
        model_name="shared-model",
        prev_last_activity=t3,
        run_started_at=t4,
        first_input_tokens=7_000,
        first_cache_read_tokens=0,
    )
    assert obs4 is None

    # Silent proactive touch advances anchor timestamp; subsequent user turn
    # measures idle time from that touch rather than older persisted history.
    t5 = t4 + timedelta(seconds=200)
    obs5 = cache_ttl.record_turn_observation(
        chat_id=100,
        user_id=1,
        session_id="sess-1",
        model_spec="p2/shared-model",
        model_name="shared-model",
        prev_last_activity=t3,  # persisted history still at t3, anchor is at t4
        run_started_at=t5,
        first_input_tokens=7_500,
        first_cache_read_tokens=6_750,
    )
    assert obs5 is not None
    assert obs5.idle_seconds == pytest.approx(200.0)


def test_provider_scoped_live_estimate_overrides_stale_db_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_ttl.reset_state()
    now = time.time()
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {
            "old": ProviderConfig(url="https://old.example/v1", key="k1"),
            "new": ProviderConfig(url="https://new.example/v1", key="k2"),
        },
    )

    # Seed DB warm-start cache for "same-model" with a long ~1h TTL
    cache_ttl._db_cache_by_model["same-model"] = cache_ttl._DBWarmCache(
        observations=[
            *_obs(40, 0.85, count=20, now_ts=now),
            *_obs(1800, 0.80, count=15, now_ts=now),
            *_obs(5400, 0.10, count=15, now_ts=now),
        ],
        fetched_at=time.monotonic(),
    )

    # Before live samples on "new", falls back to DB estimate (~1h)
    est_before = cache_ttl.get_cached_estimate("new/same-model", now_ts=now)
    assert est_before.source == "db"
    assert est_before.cold_ttl_seconds is not None and est_before.cold_ttl_seconds > 2000

    # Feed live observations on "new" showing a strict 5m TTL
    new_key = (cache_ttl._provider_host_for_name("new"), "same-model")
    for o in [
        *_obs(40, 0.90, count=10, now_ts=now),
        *_obs(250, 0.88, count=8, now_ts=now),
        *_obs(360, 0.05, count=8, now_ts=now),
    ]:
        cache_ttl._append_bounded(cache_ttl._online_by_provider_model, new_key, o)

    est_after = cache_ttl.get_cached_estimate("new/same-model", now_ts=now)
    assert est_after.source == "online"
    assert est_after.cold_ttl_seconds is not None and est_after.cold_ttl_seconds < 450


# ----------------------------------------- 3. History & proactive integration


@pytest.mark.asyncio
async def test_load_conversation_history_uses_adaptive_cold_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_ttl.reset_state()
    now = datetime.now(UTC)
    chat_id = -100888999
    user_id = 4242

    monkeypatch.setattr(app_config, "agent_model", "p/short-ttl-model")
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {"p": ProviderConfig(url="https://short.example/v1", key="k")},
    )
    monkeypatch.setattr(app_config, "agent_cache_ttl_adaptive", True)
    monkeypatch.setattr(app_config, "agent_cold_history_idle_seconds", 7200)
    monkeypatch.setattr(app_config, "agent_cold_history_idle_min_seconds", 300)
    monkeypatch.setattr(app_config, "agent_cold_history_idle_max_seconds", 14400)
    monkeypatch.setattr(app_config, "agent_cold_history_max_tokens", 100)

    # Seed short ~5m TTL so 10m idle is already cold (even though static default is 7200s)
    ts_now = time.time()
    cache_ttl._db_cache_by_model["short-ttl-model"] = cache_ttl._DBWarmCache(
        observations=[
            *_obs(40, 0.90, count=15, now_ts=ts_now),
            *_obs(260, 0.88, count=10, now_ts=ts_now),
            *_obs(360, 0.05, count=10, now_ts=ts_now),
        ],
        fetched_at=time.monotonic(),
    )

    old_ts = now - timedelta(minutes=10)
    big_text = "x" * 2000
    msgs = [
        ModelRequest(parts=[UserPromptPart(content=big_text, timestamp=old_ts)]),
        ModelResponse(parts=[TextPart(content="ok")], timestamp=old_ts),
        ModelRequest(parts=[UserPromptPart(content="recent", timestamp=old_ts)]),
        ModelResponse(parts=[TextPart(content="reply")], timestamp=old_ts),
    ]
    await memttlcache.set(state.history_key(chat_id, user_id), msgs, ttl=600)
    await memttlcache.delete(state.chat_model_override_key(chat_id, "main"))

    loaded = await history.load_conversation_history(
        chat_id, user_id, persist_pruned=False
    )
    assert len(loaded) < len(msgs)


@pytest.mark.asyncio
async def test_schedule_proactive_uses_adaptive_idle_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_ttl.reset_state()
    proactive.cancel_all_proactive()

    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_proactive_enabled", True)
    monkeypatch.setattr(app_config, "agent_proactive_max_consecutive", 1)
    monkeypatch.setattr(app_config, "agent_cache_ttl_adaptive", True)
    monkeypatch.setattr(app_config, "agent_proactive_idle_seconds", 240)
    monkeypatch.setattr(app_config, "agent_proactive_idle_min_seconds", 120)
    monkeypatch.setattr(app_config, "agent_proactive_idle_max_seconds", 360)
    monkeypatch.setattr(app_config, "agent_proactive_idle_jitter_ratio", 0.15)
    monkeypatch.setattr(app_config, "agent_whitelist_mode", False)
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {"p": ProviderConfig(url="https://lru.example/v1", key="k")},
    )

    ts_now = time.time()
    cache_ttl._db_cache_by_model["lru-model"] = cache_ttl._DBWarmCache(
        observations=[
            *_obs(40, 0.85, count=20, now_ts=ts_now),
            *_obs(1200, 0.82, count=15, now_ts=ts_now),
            *_obs(1800, 0.68, count=15, now_ts=ts_now),
            *_obs(3600, 0.25, count=15, now_ts=ts_now),
        ],
        fetched_at=time.monotonic(),
    )

    captured: dict[str, Any] = {}

    async def _fake_run(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(proactive, "_run_proactive_check", _fake_run)

    task = proactive.schedule_proactive(
        chat_id=999111,
        user_id=999111,
        is_group_chat=False,
        expected_session_id="s1",
        expected_history_len=4,
        instructions="sys",
        lang="zh-CN",
        subject=quota.Subject(user_id=999111, chat_id=999111, in_group=False),
        model_spec="p/lru-model",
    )
    assert task is not None
    await task
    # Long LRU model stays capped at natural conversational window (<= 360s) with jitter
    assert 300 <= captured["idle_seconds"] <= 360
    proactive.cancel_all_proactive()


def test_apply_proactive_jitter_respects_bounds_and_warm_ttl_ceiling() -> None:
    rng = random.Random(42)

    # Disabled jitter -> exact base
    assert cache_ttl.apply_proactive_jitter(240, jitter_ratio=0.0, rng=rng) == 240

    # Long-TTL model capped at 360s -> jitters naturally in [306, 360]
    long_draws = {
        cache_ttl.apply_proactive_jitter(
            360,
            jitter_ratio=0.15,
            min_seconds=120,
            max_seconds=360,
            warm_ttl_seconds=3000.0,
            observed_decay=True,
            rng=rng,
        )
        for _ in range(40)
    }
    assert len(long_draws) > 10
    assert min(long_draws) >= 306
    assert max(long_draws) <= 360

    # Tight 5-minute TTL (warm_ttl=270s, base=216s) -> never jitters past 270*0.92 (~248s)
    tight_draws = [
        cache_ttl.apply_proactive_jitter(
            216,
            jitter_ratio=0.25,
            min_seconds=120,
            max_seconds=360,
            warm_ttl_seconds=270.0,
            observed_decay=True,
            rng=rng,
        )
        for _ in range(60)
    ]
    assert min(tight_draws) >= 162
    assert max(tight_draws) <= 249
    assert len(set(tight_draws)) > 10


def test_short_idle_live_burst_does_not_discard_db_decay_curve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Right after restart, 10 short-idle live turns must not clobber 24h DB history."""
    cache_ttl.reset_state()
    now = time.time()
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {"p": ProviderConfig(url="https://lru.example/v1", key="k")},
    )
    db_obs = [
        *_obs(40, 0.90, count=20, age_s=1000, now_ts=now),
        *_obs(1800, 0.80, count=15, age_s=1000, now_ts=now),
        *_obs(5400, 0.10, count=15, age_s=1000, now_ts=now),
    ]
    cache_ttl._db_cache_by_model["lru-m"] = cache_ttl._DBWarmCache(
        observations=db_obs,
        fetched_at=time.monotonic(),
        max_observed_at=now - 1000,
    )

    # Accumulate 12 short-idle live turns (no decay observed yet online)
    pm_key = (cache_ttl._provider_host_for_name("p"), "lru-m")
    for o in _obs(40, 0.92, count=12, age_s=10, now_ts=now):
        cache_ttl._append_bounded(cache_ttl._online_by_provider_model, pm_key, o)
        cache_ttl._append_bounded(cache_ttl._online_by_model, "lru-m", o)

    est = cache_ttl.get_cached_estimate("p/lru-m", now_ts=now)
    assert est.source == "db"
    assert est.cold_ttl_seconds is not None and 2500 <= est.cold_ttl_seconds <= 5000


def test_distant_sparse_outlier_does_not_inflate_warm_bucket_upper() -> None:
    """A single isolated sample at 4h must not merge into a 60s bucket and inflate max_warm."""
    now = 1_800_000_000.0
    samples = [
        *_obs(40, 0.90, count=30, now_ts=now),
        *_obs(14_000, 0.85, count=1, now_ts=now),  # 1 isolated outlier at ~4h
    ]
    est = estimate_cache_ttl(samples, model_key="m", source="online", now_ts=now)
    assert est.max_observed_warm_seconds == 60.0


def test_record_turn_observation_anchors_next_idle_at_run_finished_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_ttl.reset_state()
    monkeypatch.setattr(
        app_config,
        "agent_providers",
        {"p": ProviderConfig(url="https://v.example/v1", key="k")},
    )
    t0_start = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
    t0_end = t0_start + timedelta(seconds=45)  # 45s multi-step tool run
    cache_ttl.record_turn_observation(
        chat_id=77,
        user_id=7,
        session_id="s-finish",
        model_spec="p/m",
        model_name="m",
        prev_last_activity=None,
        run_started_at=t0_start,
        run_finished_at=t0_end,
        first_input_tokens=10_000,
        first_cache_read_tokens=0,
    )

    # Next turn begins 15s after turn 0 finished (60s after turn 0 started)
    t1_start = t0_end + timedelta(seconds=15)
    obs = cache_ttl.record_turn_observation(
        chat_id=77,
        user_id=7,
        session_id="s-finish",
        model_spec="p/m",
        model_name="m",
        prev_last_activity=t0_start,
        run_started_at=t1_start,
        run_finished_at=t1_start + timedelta(seconds=2),
        first_input_tokens=11_000,
        first_cache_read_tokens=9_900,
    )
    assert obs is not None
    assert obs.idle_seconds == pytest.approx(15.0)

