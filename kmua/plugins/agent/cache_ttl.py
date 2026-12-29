"""Heuristic per-model KV prompt-cache TTL estimation from request history.

Inference providers differ dramatically in how long they retain prompt KV
caches (e.g., strict 5-minute TTLs, 5-10 minute dynamic pools, 30-60+ minute
tiered LRU caches, or no caching at all). Rather than relying on hardcoded
global idle timers for cold-history pruning and proactive keep-alive, this
module estimates each model's effective warm window and cold expiry point from:

1. Live first-request observations captured on consecutive same-session turns.
2. Lazy warm-start samples loaded from historical ``agent_runs`` rows.

The estimator normalizes hit rates against each model's own hot/cold baselines,
applies time-decayed weighted isotonic regression (Pool Adjacent Violators)
over logarithmic idle buckets, and handles right-censored data safely when a
model has not yet been observed at long idle intervals.
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlparse

from kmua.config import app_config
from kmua.logger import logger

# Upper bounds (seconds) of logarithmic idle-time buckets covering 1m..24h.
# Samples with idle_seconds > 86400 fall into the overflow tail bucket.
_BUCKET_UPPERS: tuple[int, ...] = (
    60,
    120,
    180,
    300,
    480,
    600,
    900,
    1200,
    1800,
    2700,
    3600,
    5400,
    7200,
    14400,
    28800,
    86400,
)
_OVERFLOW_BUCKET_REP = 129600.0  # ~36h representative point for >24h tail

_MIN_IDLE_SECONDS = 1.0
_MIN_INPUT_TOKENS = 4_000
_PREFIX_SHRINK_RATIO = 0.85

_MAX_OBSERVATIONS_PER_KEY = 1_000
_MAX_TRACKED_KEYS = 64
_MAX_TRACKED_SESSIONS = 4_096

# Recency half-life so provider cache policy changes adapt smoothly over days.
_OBSERVATION_HALF_LIFE_SECONDS = 72 * 3600.0
_DB_LOOKBACK_DAYS = 14
_DB_MAX_ROWS_PER_MODEL = 2_000
_DB_REFRESH_SECONDS = 1800.0
_DB_FAILURE_BACKOFF_SECONDS = 300.0

_MIN_TOTAL_WEIGHT = 8.0
_MIN_HOT_WEIGHT = 4.0
_MIN_BUCKET_WEIGHT = 2.0
_MIN_HOT_BASELINE_FOR_CACHE = 0.15

_WARM_RETENTION_LEVEL = 0.75
_COLD_RETENTION_LEVEL = 0.25
_PROACTIVE_SAFETY_FACTOR = 0.80
_PROACTIVE_JITTER_WARM_CEILING_FACTOR = 0.92


@dataclass(frozen=True, slots=True)
class CacheObservation:
    """One consecutive-turn first-request cache hit observation."""

    idle_seconds: float
    hit_rate: float
    input_tokens: int
    observed_at: float


@dataclass(frozen=True, slots=True)
class CacheTTLEstimate:
    """Estimated KV prompt-cache retention profile for one model."""

    model_key: str
    source: Literal["online", "db", "insufficient"]
    sample_count: int
    hot_baseline: float
    cold_baseline: float
    caching_supported: bool | None
    warm_ttl_seconds: float | None
    cold_ttl_seconds: float | None
    observed_decay: bool
    max_observed_warm_seconds: float | None
    bucket_summary: tuple[tuple[int, float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class _SessionAnchor:
    session_id: str | None
    provider_key: str
    model_name: str
    last_input_tokens: int
    last_activity_ts: float


@dataclass(slots=True)
class _DBWarmCache:
    observations: list[CacheObservation]
    fetched_at: float
    max_observed_at: float = 0.0
    failed: bool = False


_online_by_provider_model: OrderedDict[tuple[str, str], deque[CacheObservation]] = (
    OrderedDict()
)
_online_by_model: OrderedDict[str, deque[CacheObservation]] = OrderedDict()
_db_cache_by_model: OrderedDict[str, _DBWarmCache] = OrderedDict()
_session_anchors: OrderedDict[tuple[int, int], _SessionAnchor] = OrderedDict()
_db_locks: dict[str, asyncio.Lock] = {}


def _bucket_index(idle_seconds: float) -> int:
    for idx, upper in enumerate(_BUCKET_UPPERS):
        if idle_seconds <= upper:
            return idx
    return len(_BUCKET_UPPERS)


def _bucket_representative(idx: int) -> float:
    """Geometric midpoint of bucket ``idx`` (in seconds)."""
    if idx >= len(_BUCKET_UPPERS):
        return _OVERFLOW_BUCKET_REP
    hi = float(_BUCKET_UPPERS[idx])
    lo = float(_BUCKET_UPPERS[idx - 1]) if idx > 0 else 15.0
    return math.sqrt(lo * hi)


def _bucket_upper(idx: int) -> int:
    if idx >= len(_BUCKET_UPPERS):
        return _BUCKET_UPPERS[-1] * 2
    return _BUCKET_UPPERS[idx]


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _pav_non_increasing(
    values: Sequence[float], weights: Sequence[float]
) -> list[float]:
    """Weighted Pool Adjacent Violators for a monotonically non-increasing curve."""
    # Each block is [weighted_sum, total_weight, start_idx, end_idx].
    blocks: list[list[float | int]] = []
    for idx, (val, w) in enumerate(zip(values, weights, strict=True)):
        w_eff = max(1e-9, float(w))
        blocks.append([float(val) * w_eff, w_eff, idx, idx])
        while len(blocks) >= 2:
            prev_mean = float(blocks[-2][0]) / float(blocks[-2][1])
            curr_mean = float(blocks[-1][0]) / float(blocks[-1][1])
            if prev_mean < curr_mean:
                prev = blocks[-2]
                curr = blocks.pop()
                prev[0] = float(prev[0]) + float(curr[0])
                prev[1] = float(prev[1]) + float(curr[1])
                prev[3] = curr[3]
            else:
                break

    out = [0.0] * len(values)
    for wsum, wtot, start, end in blocks:
        mean = float(wsum) / float(wtot)
        for i in range(int(start), int(end) + 1):
            out[i] = mean
    return out


def _log_interpolate_crossing(
    points: Sequence[tuple[float, float]], target: float
) -> float | None:
    """Find the first time ``t`` where monotone non-increasing ``S(t)`` crosses ``target``."""
    if not points:
        return None
    if points[0][1] < target:
        return points[0][0]
    for (t0, s0), (t1, s1) in zip(points, points[1:], strict=False):
        if s0 >= target > s1:
            if s0 <= s1:
                return t1
            frac = _clamp((s0 - target) / (s0 - s1), 0.0, 1.0)
            log_t = math.log(max(1.0, t0)) + frac * (
                math.log(max(1.0, t1)) - math.log(max(1.0, t0))
            )
            return math.exp(log_t)
    return None


def estimate_cache_ttl(
    observations: Sequence[CacheObservation],
    *,
    model_key: str,
    source: Literal["online", "db"],
    now_ts: float | None = None,
) -> CacheTTLEstimate:
    """Estimate warm/cold KV cache thresholds from a sequence of observations."""
    now = time.time() if now_ts is None else now_ts
    if not observations:
        return CacheTTLEstimate(
            model_key=model_key,
            source="insufficient",
            sample_count=0,
            hot_baseline=0.0,
            cold_baseline=0.0,
            caching_supported=None,
            warm_ttl_seconds=None,
            cold_ttl_seconds=None,
            observed_decay=False,
            max_observed_warm_seconds=None,
        )

    num_buckets = len(_BUCKET_UPPERS) + 1
    bucket_wsum = [0.0] * num_buckets
    bucket_wtot = [0.0] * num_buckets
    total_weight = 0.0
    valid_count = 0

    for obs in observations:
        if obs.idle_seconds < _MIN_IDLE_SECONDS or obs.input_tokens < _MIN_INPUT_TOKENS:
            continue
        age = max(0.0, now - obs.observed_at)
        weight = 0.5 ** (age / _OBSERVATION_HALF_LIFE_SECONDS)
        if weight < 1e-4:
            continue
        rate = _clamp(obs.hit_rate, 0.0, 1.0)
        b_idx = _bucket_index(obs.idle_seconds)
        bucket_wsum[b_idx] += rate * weight
        bucket_wtot[b_idx] += weight
        total_weight += weight
        valid_count += 1

    # Estimate hot baseline from <=120s (idx 0..1), widening to <=300s (idx 0..3) if sparse.
    hot_w = sum(bucket_wtot[:2])
    hot_s = sum(bucket_wsum[:2])
    if hot_w < _MIN_HOT_WEIGHT:
        hot_w = sum(bucket_wtot[:4])
        hot_s = sum(bucket_wsum[:4])

    if total_weight < _MIN_TOTAL_WEIGHT or hot_w < _MIN_HOT_WEIGHT:
        return CacheTTLEstimate(
            model_key=model_key,
            source="insufficient",
            sample_count=valid_count,
            hot_baseline=(hot_s / hot_w) if hot_w > 0 else 0.0,
            cold_baseline=0.0,
            caching_supported=None,
            warm_ttl_seconds=None,
            cold_ttl_seconds=None,
            observed_decay=False,
            max_observed_warm_seconds=None,
        )

    hot_baseline = hot_s / hot_w
    if hot_baseline < _MIN_HOT_BASELINE_FOR_CACHE:
        return CacheTTLEstimate(
            model_key=model_key,
            source=source,
            sample_count=valid_count,
            hot_baseline=hot_baseline,
            cold_baseline=0.0,
            caching_supported=False,
            warm_ttl_seconds=0.0,
            cold_ttl_seconds=0.0,
            observed_decay=True,
            max_observed_warm_seconds=0.0,
        )

    # Estimate cold baseline from >=8h tail buckets (idx 14..16) when populated.
    cold_tail_start = _BUCKET_UPPERS.index(28800)
    cold_w = sum(bucket_wtot[cold_tail_start:])
    cold_s = sum(bucket_wsum[cold_tail_start:])
    if cold_w >= 3.0:
        # Cap at half of hot_baseline so a hypothetical 24h persistent cache
        # never collapses its own normalization denominator.
        cold_baseline = min(cold_s / cold_w, hot_baseline * 0.5)
    else:
        cold_baseline = 0.0

    denom = max(0.05, hot_baseline - cold_baseline)

    # Merge adjacent sparse buckets so nearby low-count intervals can pool
    # statistical weight without ever folding a distant outlier into an already
    # well-populated bucket (which would distort that bucket's time bounds).
    merged: list[list[float | int]] = []
    for idx in range(num_buckets):
        w = bucket_wtot[idx]
        if w <= 0.0:
            continue
        rep = _bucket_representative(idx)
        upper = _bucket_upper(idx)
        s = bucket_wsum[idx]
        if (
            merged
            and float(merged[-1][1]) < _MIN_BUCKET_WEIGHT
            and rep <= float(merged[-1][2]) * 4.0
        ):
            prev = merged[-1]
            new_w = float(prev[1]) + w
            prev[2] = math.exp(
                (math.log(float(prev[2])) * float(prev[1]) + math.log(rep) * w) / new_w
            )
            prev[0] = float(prev[0]) + s
            prev[1] = new_w
            prev[3] = upper
        else:
            merged.append([s, w, rep, upper])

    # Keep only buckets that reached minimum statistical weight.
    usable = [e for e in merged if float(e[1]) >= _MIN_BUCKET_WEIGHT]
    if not usable:
        return CacheTTLEstimate(
            model_key=model_key,
            source="insufficient",
            sample_count=valid_count,
            hot_baseline=hot_baseline,
            cold_baseline=cold_baseline,
            caching_supported=True,
            warm_ttl_seconds=None,
            cold_ttl_seconds=None,
            observed_decay=False,
            max_observed_warm_seconds=None,
        )

    raw_retentions = [
        _clamp(((float(e[0]) / float(e[1])) - cold_baseline) / denom, 0.0, 1.0)
        for e in usable
    ]
    weights = [float(e[1]) for e in usable]
    smoothed = _pav_non_increasing(raw_retentions, weights)

    points = [(float(e[2]), s) for e, s in zip(usable, smoothed, strict=True)]
    summary = tuple(
        (int(e[3]), round(float(e[1]), 2), round(s, 3))
        for e, s in zip(usable, smoothed, strict=True)
    )

    warm_buckets = [
        int(e[3])
        for e, s in zip(usable, smoothed, strict=True)
        if s >= _WARM_RETENTION_LEVEL
    ]
    max_observed_warm = float(max(warm_buckets)) if warm_buckets else None

    observed_decay = any(s < _WARM_RETENTION_LEVEL for s in smoothed)
    warm_ttl = _log_interpolate_crossing(points, _WARM_RETENTION_LEVEL)
    if warm_ttl is None:
        # Right-censored: every observed bucket stayed >= 75% retention.
        warm_ttl = max_observed_warm

    cold_ttl = _log_interpolate_crossing(points, _COLD_RETENTION_LEVEL)

    return CacheTTLEstimate(
        model_key=model_key,
        source=source,
        sample_count=valid_count,
        hot_baseline=hot_baseline,
        cold_baseline=cold_baseline,
        caching_supported=True,
        warm_ttl_seconds=warm_ttl,
        cold_ttl_seconds=cold_ttl,
        observed_decay=observed_decay,
        max_observed_warm_seconds=max_observed_warm,
        bucket_summary=summary,
    )


# --------------------------------------------------- Model identity & storage


def _provider_host_for_name(provider_name: str) -> str:
    cfg = app_config.agent_providers.get(provider_name)
    if cfg is None or not cfg.url:
        return provider_name or "default"
    parsed = urlparse(cfg.url)
    host = parsed.netloc or cfg.url
    return f"{provider_name}@{host}"


def resolve_model_identity(spec_or_model: str | None) -> tuple[str, str] | None:
    """Return ``(provider_key, model_name)`` aligned with ``agent_runs.model_name``."""
    raw = (spec_or_model or app_config.agent_model or "").strip()
    if not raw:
        return None
    if "/" in raw:
        head, _, tail = raw.partition("/")
        head_clean = head.strip()
        tail_clean = tail.strip()
        if head_clean in app_config.agent_providers and tail_clean:
            return _provider_host_for_name(head_clean), tail_clean
    return _provider_host_for_name("default"), raw


def _append_bounded(
    store: OrderedDict[Any, deque[CacheObservation]],
    key: Any,
    obs: CacheObservation,
) -> None:
    buf = store.get(key)
    if buf is None:
        if len(store) >= _MAX_TRACKED_KEYS:
            store.popitem(last=False)
        buf = deque(maxlen=_MAX_OBSERVATIONS_PER_KEY)
        store[key] = buf
    else:
        store.move_to_end(key)
    buf.append(obs)


def invalidate_session(chat_id: int, user_id: int) -> None:
    """Drop the cached turn anchor so a pruned/reset turn won't pollute stats."""
    _session_anchors.pop((chat_id, user_id), None)


def record_turn_observation(
    *,
    chat_id: int,
    user_id: int,
    session_id: str | None,
    model_spec: str | None,
    model_name: str,
    prev_last_activity: datetime | None,
    run_started_at: datetime,
    first_input_tokens: int,
    first_cache_read_tokens: int,
    last_input_tokens: int | None = None,
    run_finished_at: datetime | None = None,
) -> CacheObservation | None:
    """Record one live cross-turn cache observation if the prefix was continuous.

    Always refreshes the session anchor for the next turn (anchored at
    ``run_finished_at`` so multi-step tool duration is not miscounted as idle
    time on the following turn). Skips recording a sample whenever the session
    changed, the model/provider switched, the context shrank (indicating
    pruning/compaction), or the input is too small to separate conversation
    history from the shared system prompt.
    """
    identity = resolve_model_identity(model_spec) or ("default", model_name)
    provider_key = identity[0]
    effective_model = model_name or identity[1]
    key = (chat_id, user_id)
    prev_anchor = _session_anchors.get(key)

    cur_start = (
        run_started_at.replace(tzinfo=UTC)
        if run_started_at.tzinfo is None
        else run_started_at
    )
    finish_dt = run_finished_at or cur_start
    if finish_dt.tzinfo is None:
        finish_dt = finish_dt.replace(tzinfo=UTC)

    end_input = (
        last_input_tokens if last_input_tokens is not None else first_input_tokens
    )
    _session_anchors[key] = _SessionAnchor(
        session_id=session_id,
        provider_key=provider_key,
        model_name=effective_model,
        last_input_tokens=max(0, int(end_input)),
        last_activity_ts=max(cur_start.timestamp(), finish_dt.timestamp()),
    )
    _session_anchors.move_to_end(key)
    if len(_session_anchors) > _MAX_TRACKED_SESSIONS:
        _session_anchors.popitem(last=False)

    if prev_anchor is None or prev_last_activity is None:
        return None
    if session_id is not None and prev_anchor.session_id != session_id:
        return None
    if (
        prev_anchor.provider_key != provider_key
        or prev_anchor.model_name != effective_model
    ):
        return None
    if first_input_tokens < _MIN_INPUT_TOKENS:
        return None
    if (
        prev_anchor.last_input_tokens > 0
        and first_input_tokens < prev_anchor.last_input_tokens * _PREFIX_SHRINK_RATIO
    ):
        return None

    prev_dt = (
        prev_last_activity.replace(tzinfo=UTC)
        if prev_last_activity.tzinfo is None
        else prev_last_activity
    )
    # If a silent proactive keep-alive touched the provider cache more recently
    # than the last persisted history message, measure from that refresh instead.
    last_touch_ts = max(prev_dt.timestamp(), prev_anchor.last_activity_ts)
    idle_seconds = cur_start.timestamp() - last_touch_ts
    if idle_seconds < _MIN_IDLE_SECONDS:
        return None

    hit_rate = _clamp(
        max(0, int(first_cache_read_tokens)) / max(1, int(first_input_tokens)),
        0.0,
        1.0,
    )
    obs = CacheObservation(
        idle_seconds=idle_seconds,
        hit_rate=hit_rate,
        input_tokens=int(first_input_tokens),
        observed_at=cur_start.timestamp(),
    )
    _append_bounded(_online_by_provider_model, (provider_key, effective_model), obs)
    _append_bounded(_online_by_model, effective_model, obs)
    return obs


# --------------------------------------------------- Lazy DB warm-start


async def _load_observations_from_db(model_name: str) -> list[CacheObservation]:
    """Extract clean consecutive-turn cache observations from ``agent_runs``."""
    from sqlalchemy import select

    from kmua.database.db import with_session
    from kmua.database.models import AgentRun

    cutoff = datetime.now(UTC) - timedelta(days=_DB_LOOKBACK_DAYS)

    @with_session
    async def _query(session: Any = None) -> list[Any]:
        assert session is not None
        stmt = (
            select(
                AgentRun.session_id,
                AgentRun.requests,
                AgentRun.started_at,
                AgentRun.finished_at,
                AgentRun.input_tokens,
                AgentRun.cache_read_tokens,
            )
            .where(
                AgentRun.status == "ok",
                AgentRun.model_name == model_name,
                AgentRun.session_id.is_not(None),
                AgentRun.kind.in_(("chat", "ask", "followup", "proactive")),
                AgentRun.started_at >= cutoff,
                AgentRun.input_tokens > 0,
            )
            .order_by(AgentRun.started_at.desc(), AgentRun.id.desc())
            .limit(_DB_MAX_ROWS_PER_MODEL)
        )
        return list((await session.execute(stmt)).all())

    rows = await _query()
    if not rows:
        return []

    # Sort chronologically within each session to compute true inter-turn gaps.
    rows.sort(key=lambda r: (r.session_id or "", r.started_at))
    observations: list[CacheObservation] = []
    prev_by_session: dict[str, Any] = {}

    for row in rows:
        sid = row.session_id
        prev = prev_by_session.get(sid)
        prev_by_session[sid] = row
        if prev is None:
            continue
        # Only use single-request runs so intra-turn tool loops do not mask
        # the first-request cross-turn cache hit rate.
        if row.requests != 1 or row.input_tokens < _MIN_INPUT_TOKENS:
            continue
        if prev.requests == 1 and row.input_tokens < prev.input_tokens * _PREFIX_SHRINK_RATIO:
            continue

        prev_end = prev.finished_at or prev.started_at
        cur_start = row.started_at
        if prev_end.tzinfo is None:
            prev_end = prev_end.replace(tzinfo=UTC)
        if cur_start.tzinfo is None:
            cur_start = cur_start.replace(tzinfo=UTC)
        idle_s = (cur_start - prev_end).total_seconds()
        if idle_s < _MIN_IDLE_SECONDS:
            continue

        hit_rate = _clamp(
            max(0, int(row.cache_read_tokens or 0)) / max(1, int(row.input_tokens)),
            0.0,
            1.0,
        )
        observations.append(
            CacheObservation(
                idle_seconds=idle_s,
                hit_rate=hit_rate,
                input_tokens=int(row.input_tokens),
                observed_at=cur_start.timestamp(),
            )
        )
    return observations


async def ensure_warmed_from_db(model_name: str) -> None:
    """Lazily warm-start cache TTL observations for ``model_name`` from ``agent_runs``."""
    now = time.monotonic()
    cached = _db_cache_by_model.get(model_name)
    if cached is not None:
        ttl = _DB_FAILURE_BACKOFF_SECONDS if cached.failed else _DB_REFRESH_SECONDS
        if now - cached.fetched_at < ttl:
            return

    lock = _db_locks.get(model_name)
    if lock is None:
        if len(_db_locks) >= _MAX_TRACKED_KEYS:
            for k in list(_db_locks.keys()):
                if not _db_locks[k].locked():
                    _db_locks.pop(k, None)
                    break
        lock = asyncio.Lock()
        _db_locks[model_name] = lock

    async with lock:
        now = time.monotonic()
        cached = _db_cache_by_model.get(model_name)
        if cached is not None:
            ttl = _DB_FAILURE_BACKOFF_SECONDS if cached.failed else _DB_REFRESH_SECONDS
            if now - cached.fetched_at < ttl:
                return
        try:
            obs = await _load_observations_from_db(model_name)
            max_obs_at = max((o.observed_at for o in obs), default=0.0)
            entry = _DBWarmCache(
                observations=obs,
                fetched_at=time.monotonic(),
                max_observed_at=max_obs_at,
            )
            logger.debug(
                f"cache_ttl: warmed {len(obs)} historical observations for {model_name}"
            )
        except Exception as e:
            logger.debug(
                f"cache_ttl: DB warm-start skipped for {model_name}: "
                f"{e.__class__.__name__}: {e}"
            )
            entry = _DBWarmCache(
                observations=[], fetched_at=time.monotonic(), failed=True
            )

        if len(_db_cache_by_model) >= _MAX_TRACKED_KEYS and model_name not in _db_cache_by_model:
            _db_cache_by_model.popitem(last=False)
        _db_cache_by_model[model_name] = entry
        _db_cache_by_model.move_to_end(model_name)


def get_cached_estimate(
    spec_or_model: str | None = None,
    *,
    now_ts: float | None = None,
) -> CacheTTLEstimate:
    """Return the current best KV cache TTL estimate using in-memory data."""
    identity = resolve_model_identity(spec_or_model)
    if identity is None:
        return CacheTTLEstimate(
            model_key="",
            source="insufficient",
            sample_count=0,
            hot_baseline=0.0,
            cold_baseline=0.0,
            caching_supported=None,
            warm_ttl_seconds=None,
            cold_ttl_seconds=None,
            observed_decay=False,
            max_observed_warm_seconds=None,
        )

    provider_key, model_name = identity
    db_entry = _db_cache_by_model.get(model_name)
    has_db = db_entry is not None and bool(db_entry.observations)

    # 1. Prefer provider-scoped live observations once they establish a
    #    complete decay/no-cache profile (or when no DB history exists).
    #    Avoid discarding rich 24h DB history just because 8 short-idle turns
    #    accumulated right after a process restart.
    pm_obs = _online_by_provider_model.get((provider_key, model_name))
    if pm_obs:
        est = estimate_cache_ttl(
            pm_obs,
            model_key=f"{provider_key}/{model_name}",
            source="online",
            now_ts=now_ts,
        )
        pm_is_conclusive = est.source != "insufficient" and (
            est.caching_supported is False or est.cold_ttl_seconds is not None
        )
        if pm_is_conclusive or (est.source != "insufficient" and not has_db):
            return est

    # 2. Combine DB warm-start history with newer live observations (deduped by
    #    timestamp against DB max_observed_at so refreshed DB rows are not double-counted).
    combined: list[CacheObservation] = []
    db_cutoff = 0.0
    if has_db and db_entry is not None:
        combined.extend(db_entry.observations)
        db_cutoff = db_entry.max_observed_at
    live_obs = _online_by_model.get(model_name)
    if live_obs:
        combined.extend(o for o in live_obs if o.observed_at > db_cutoff)

    src: Literal["online", "db"] = "db" if has_db else "online"
    return estimate_cache_ttl(
        combined,
        model_key=model_name,
        source=src,
        now_ts=now_ts,
    )


# --------------------------------------------------- Policy resolvers


def compute_cold_history_idle_seconds(
    estimate: CacheTTLEstimate,
    *,
    default_seconds: int | None = None,
    min_seconds: int | None = None,
    max_seconds: int | None = None,
    adaptive: bool | None = None,
) -> tuple[int, str]:
    """Derive effective cold-history pruning idle threshold from an estimate.

    Returns ``(seconds, reason)``. Keeps ``default_seconds <= 0`` as disabled.
    """
    fallback = (
        int(app_config.agent_cold_history_idle_seconds)
        if default_seconds is None
        else int(default_seconds)
    )
    if fallback <= 0:
        return 0, "disabled"

    use_adaptive = (
        bool(app_config.agent_cache_ttl_adaptive) if adaptive is None else adaptive
    )
    if not use_adaptive:
        return fallback, "static"

    lo = (
        int(app_config.agent_cold_history_idle_min_seconds)
        if min_seconds is None
        else int(min_seconds)
    )
    hi = max(
        lo,
        int(app_config.agent_cold_history_idle_max_seconds)
        if max_seconds is None
        else int(max_seconds),
    )

    if estimate.source == "insufficient" or estimate.caching_supported is None:
        return fallback, f"fallback({estimate.sample_count} samples)"

    if estimate.caching_supported is False:
        return lo, f"no-cache(hot={estimate.hot_baseline:.0%})"

    if estimate.cold_ttl_seconds is not None:
        chosen = int(round(_clamp(estimate.cold_ttl_seconds, float(lo), float(hi))))
        return (
            chosen,
            f"adaptive({estimate.source}, cold_ttl={estimate.cold_ttl_seconds:.0f}s, "
            f"hot={estimate.hot_baseline:.0%}, n={estimate.sample_count})",
        )

    # Right-censored: never observed going cold yet. Stay conservative so we
    # never prune a still-warm cache prematurely.
    observed_floor = (
        estimate.max_observed_warm_seconds * 1.5
        if estimate.max_observed_warm_seconds
        else 0.0
    )
    chosen = int(round(_clamp(max(float(fallback), observed_floor), float(lo), float(hi))))
    return (
        chosen,
        f"adaptive-censored({estimate.source}, max_warm={estimate.max_observed_warm_seconds or 0:.0f}s, "
        f"n={estimate.sample_count})",
    )


def compute_proactive_idle_seconds(
    estimate: CacheTTLEstimate,
    *,
    default_seconds: int | None = None,
    min_seconds: int | None = None,
    max_seconds: int | None = None,
    adaptive: bool | None = None,
) -> tuple[int, str]:
    """Derive effective proactive keep-alive idle interval from an estimate."""
    fallback = (
        int(app_config.agent_proactive_idle_seconds)
        if default_seconds is None
        else int(default_seconds)
    )
    use_adaptive = (
        bool(app_config.agent_cache_ttl_adaptive) if adaptive is None else adaptive
    )
    if not use_adaptive:
        return fallback, "static"

    lo = (
        int(app_config.agent_proactive_idle_min_seconds)
        if min_seconds is None
        else int(min_seconds)
    )
    hi = max(
        lo,
        int(app_config.agent_proactive_idle_max_seconds)
        if max_seconds is None
        else int(max_seconds),
    )

    if estimate.source == "insufficient" or estimate.caching_supported is None:
        return fallback, f"fallback({estimate.sample_count} samples)"

    if estimate.caching_supported is False:
        return fallback, f"no-cache(hot={estimate.hot_baseline:.0%})"

    if estimate.warm_ttl_seconds is None or estimate.warm_ttl_seconds <= 0:
        return fallback, "fallback(no-warm-ttl)"

    target = estimate.warm_ttl_seconds * _PROACTIVE_SAFETY_FACTOR
    if not estimate.observed_decay:
        # Right-censored: true TTL is at least warm_ttl_seconds, so never
        # shrink below the configured baseline on partial short-idle samples.
        target = max(float(fallback), target)

    chosen = int(round(_clamp(target, float(lo), float(hi))))
    return (
        chosen,
        f"adaptive({estimate.source}, warm_ttl={estimate.warm_ttl_seconds:.0f}s, "
        f"decay={estimate.observed_decay}, n={estimate.sample_count})",
    )


async def resolve_cold_history_idle_seconds(
    spec_or_model: str | None = None,
) -> tuple[int, str]:
    """Warm from DB if needed and return ``(idle_seconds, reason)`` for pruning."""
    if app_config.agent_cold_history_idle_seconds <= 0:
        return 0, "disabled"
    if not app_config.agent_cache_ttl_adaptive:
        return int(app_config.agent_cold_history_idle_seconds), "static"
    identity = resolve_model_identity(spec_or_model)
    if identity is not None:
        await ensure_warmed_from_db(identity[1])
    est = get_cached_estimate(spec_or_model)
    return compute_cold_history_idle_seconds(est)


def apply_proactive_jitter(
    base_seconds: int,
    *,
    jitter_ratio: float | None = None,
    min_seconds: int | None = None,
    max_seconds: int | None = None,
    warm_ttl_seconds: float | None = None,
    observed_decay: bool = False,
    rng: random.Random | None = None,
) -> int:
    """Apply natural random jitter around ``base_seconds`` within safe bounds.

    Respects both the conversational min/max bounds and, when cache decay has
    been observed for the model, keeps the jittered value below
    ``warm_ttl_seconds * 0.92`` so upward jitter never misses a tight KV TTL.
    """
    ratio = (
        float(app_config.agent_proactive_idle_jitter_ratio)
        if jitter_ratio is None
        else float(jitter_ratio)
    )
    if ratio <= 0.0 or base_seconds <= 30:
        return max(30, int(base_seconds))

    span = base_seconds * ratio
    lo = max(30.0, base_seconds - span)
    hi = base_seconds + span

    if min_seconds is not None and base_seconds >= min_seconds:
        lo = max(lo, float(min_seconds))
    if max_seconds is not None and base_seconds <= max_seconds:
        hi = min(hi, float(max_seconds))
    if observed_decay and warm_ttl_seconds is not None and warm_ttl_seconds > 0:
        warm_cap = warm_ttl_seconds * _PROACTIVE_JITTER_WARM_CEILING_FACTOR
        if warm_cap >= lo:
            hi = min(hi, warm_cap)

    if hi <= lo:
        return max(30, int(round(lo)))
    draw = rng.uniform(lo, hi) if rng is not None else random.uniform(lo, hi)
    return max(30, int(round(draw)))


async def resolve_proactive_idle_seconds(
    spec_or_model: str | None = None,
    *,
    rng: random.Random | None = None,
) -> tuple[int, str]:
    """Warm from DB if needed and return jittered ``(idle_seconds, reason)`` for proactive."""
    if not app_config.agent_cache_ttl_adaptive:
        base = int(app_config.agent_proactive_idle_seconds)
        jittered = apply_proactive_jitter(base, rng=rng)
        return jittered, f"static(base={base}s)"
    identity = resolve_model_identity(spec_or_model)
    if identity is not None:
        await ensure_warmed_from_db(identity[1])
    est = get_cached_estimate(spec_or_model)
    base, reason = compute_proactive_idle_seconds(est)
    jittered = apply_proactive_jitter(
        base,
        min_seconds=app_config.agent_proactive_idle_min_seconds,
        max_seconds=app_config.agent_proactive_idle_max_seconds,
        warm_ttl_seconds=est.warm_ttl_seconds,
        observed_decay=est.observed_decay,
        rng=rng,
    )
    return jittered, f"{reason}, base={base}s"


def resolve_proactive_idle_seconds_sync(
    spec_or_model: str | None = None,
    *,
    rng: random.Random | None = None,
) -> tuple[int, str]:
    """Non-blocking jittered variant using already-warmed in-memory observations."""
    if not app_config.agent_cache_ttl_adaptive:
        base = int(app_config.agent_proactive_idle_seconds)
        jittered = apply_proactive_jitter(base, rng=rng)
        return jittered, f"static(base={base}s)"
    est = get_cached_estimate(spec_or_model)
    base, reason = compute_proactive_idle_seconds(est)
    jittered = apply_proactive_jitter(
        base,
        min_seconds=app_config.agent_proactive_idle_min_seconds,
        max_seconds=app_config.agent_proactive_idle_max_seconds,
        warm_ttl_seconds=est.warm_ttl_seconds,
        observed_decay=est.observed_decay,
        rng=rng,
    )
    return jittered, f"{reason}, base={base}s"


def reset_state() -> None:
    """Clear all in-memory cache TTL observations and anchors (for tests)."""
    _online_by_provider_model.clear()
    _online_by_model.clear()
    _db_cache_by_model.clear()
    _session_anchors.clear()
    _db_locks.clear()


__all__ = [
    "CacheObservation",
    "CacheTTLEstimate",
    "apply_proactive_jitter",
    "compute_cold_history_idle_seconds",
    "compute_proactive_idle_seconds",
    "ensure_warmed_from_db",
    "estimate_cache_ttl",
    "get_cached_estimate",
    "invalidate_session",
    "record_turn_observation",
    "reset_state",
    "resolve_cold_history_idle_seconds",
    "resolve_model_identity",
    "resolve_proactive_idle_seconds",
    "resolve_proactive_idle_seconds_sync",
]
