"""Personal-agent proactive companion DM engine for high-affection active users.

Combines two complementary tracks behind a shared eligibility, pacing, and
headless DM delivery pipeline:

- **Track A (`group_observe`)**: observes regular group messages from eligible
  users in an in-memory ring buffer (O(1) skip for non-eligible users), waits
  for a natural debounced pause, screens with the decision model for helpful or
  caring opportunities (e.g. spotting a complaint about a tool and researching
  better alternatives in the background), and delivers a natural private DM.
- **Track B (`periodic`)**: runs on a scheduled sweep for users currently in
  their personal active hours, covering warm daily companionship (morning/night
  greetings, affectionate banter, memory / open-loop follow-ups, gentle care).

Key invariants:
- Never deducts from user free quota (`charge_quota=False` + global daily cap).
- User & main-agent preferences (`enabled`, `muted_until`, `max_per_day`,
  `min_interval_hours`, `group_observe_enabled`, `style_note`) are strictly
  honored; explicit disable/mute overrides even the rollout whitelist.
- Adaptive backoff automatically slows down and sleeps after unanswered DMs,
  then recovers when the user replies.
"""

from __future__ import annotations

import asyncio
import random
import time
import types
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pyrogram
import pyrogram.enums
import pyrogram.errors
from pydantic_ai import ModelMessage
from pydantic_ai_harness.compaction._shared import estimate_context_tokens
from pyrogram import types as tg_types
from pyrogram.client import Client as PyrogramClient

from kmua import database
from kmua.common.utils import GROUP_CHAT_TYPES, get_reply_target
from kmua.config import app_config
from kmua.database.agent_companion import (
    CompanionActivitySnapshot,
    CompanionCandidate,
    CompanionStateSnapshot,
)
from kmua.logger import logger
from kmua.plugins.agent import (
    datatype,
    decision,
    quota,
    runner,
    state,
    trace,
    user_memory,
)
from kmua.plugins.agent import (
    prompt as prompt_module,
)
from kmua.plugins.agent.history import load_conversation_history
from kmua.plugins.agent.whitelist import is_chat_allowed

_ELIGIBLE_CACHE_TTL_SECONDS = 600.0
_MAX_OBSERVED_USERS = 256
_MAX_GROUP_MSGS_PER_USER = 20
_GROUP_MSG_MAX_AGE = timedelta(hours=24)
_MIN_GROUP_MSG_CHARS = 4
_COMPANION_CONCURRENCY = 2
_DORMANT_IGNORED_LIMIT = 3
_COMPACTION_HEADROOM_TOKENS = 4_000

_PERMANENT_SEND_ERRORS = (
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChannelPrivate,
    pyrogram.errors.UserIsBlocked,
    pyrogram.errors.PeerIdInvalid,
)


@dataclass(slots=True)
class ObservedGroupMessage:
    chat_id: int
    chat_title: str
    message_id: int
    date: datetime
    text: str
    reply_to_sender: str | None = None
    reply_to_text: str | None = None


@dataclass(frozen=True, slots=True)
class PacingVerdict:
    allowed: bool
    reason: str
    should_mark_dormant: bool = False
    effective_max_per_day: int = 0
    effective_min_interval_hours: float = 0.0
    effective_ignored: int = 0


_eligible_cache: dict[int, CompanionCandidate] = {}
_eligible_cache_loaded_at: float = 0.0
_eligible_cache_lock: asyncio.Lock | None = None
_eligible_cache_lock_loop: asyncio.AbstractEventLoop | None = None

_group_obs_buf: OrderedDict[int, deque[ObservedGroupMessage]] = OrderedDict()
_group_obs_cursors: dict[tuple[int, int], int] = {}
_group_debounce_tasks: dict[int, asyncio.Task[None]] = {}
_evaluating_users: set[int] = set()
_inflight_tasks: set[asyncio.Task[Any]] = set()
_companion_sem: asyncio.Semaphore | None = None
_companion_sem_loop: asyncio.AbstractEventLoop | None = None


def _get_local_tz() -> tzinfo:
    tz_name = getattr(app_config, "agent_schedule_default_timezone", None)
    if tz_name:
        try:
            return ZoneInfo(str(tz_name))
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or UTC


def _local_day_bucket(now: datetime | None = None) -> str:
    ts = (now or datetime.now(UTC)).astimezone(_get_local_tz())
    return ts.strftime("%Y-%m-%d")


def _time_of_day_label(hour: int) -> str:
    if 5 <= hour < 9:
        return "清晨/早晨"
    if 9 <= hour < 12:
        return "上午"
    if 12 <= hour < 14:
        return "中午"
    if 14 <= hour < 18:
        return "下午"
    if 18 <= hour < 22:
        return "晚上"
    if hour >= 22 or hour < 1:
        return "深夜/睡前"
    return "凌晨"


def _get_cache_lock() -> asyncio.Lock:
    global _eligible_cache_lock, _eligible_cache_lock_loop
    loop = asyncio.get_running_loop()
    if _eligible_cache_lock is None or _eligible_cache_lock_loop is not loop:
        _eligible_cache_lock = asyncio.Lock()
        _eligible_cache_lock_loop = loop
    return _eligible_cache_lock


def _get_semaphore() -> asyncio.Semaphore:
    global _companion_sem, _companion_sem_loop
    loop = asyncio.get_running_loop()
    if _companion_sem is None or _companion_sem_loop is not loop:
        _companion_sem = asyncio.Semaphore(_COMPANION_CONCURRENCY)
        _companion_sem_loop = loop
    return _companion_sem


def invalidate_eligible_cache(
    user_id: int | None = None, *, evict: bool = False
) -> None:
    """Mark the eligibility cache stale, optionally evicting ``user_id`` immediately.

    Pass ``evict=True`` only when the user should immediately stop being
    observed (disabled, muted, dormant, unreachable). Leave ``evict=False`` on
    normal replies/preference updates so an active user is not dropped from O(1)
    group observation before the next refresh completes.
    """
    global _eligible_cache_loaded_at
    _eligible_cache_loaded_at = 0.0
    if user_id is None:
        _eligible_cache.clear()
    elif evict:
        _eligible_cache.pop(user_id, None)


def _schedule_background_cache_refresh() -> None:
    if not (app_config.agent and app_config.agent_companion_enabled):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    task = asyncio.create_task(
        refresh_eligible_cache(force=True),
        name="companion-cache-refresh",
    )
    _inflight_tasks.add(task)
    task.add_done_callback(_inflight_tasks.discard)


def cancel_group_debounce(user_id: int) -> bool:
    """Cancel any pending debounced group-observation task for ``user_id``."""
    task = _group_debounce_tasks.pop(user_id, None)
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


def cancel_all_companion() -> int:
    """Cancel all pending companion debounce tasks and reset in-memory state."""
    global _companion_sem, _companion_sem_loop, _eligible_cache_loaded_at
    cancelled = 0
    for task in list(_group_debounce_tasks.values()):
        if not task.done():
            task.cancel()
            cancelled += 1
    _group_debounce_tasks.clear()
    _evaluating_users.clear()
    _group_obs_buf.clear()
    _group_obs_cursors.clear()
    _eligible_cache.clear()
    _eligible_cache_loaded_at = 0.0
    _companion_sem = None
    _companion_sem_loop = None
    return cancelled


def evaluate_pacing(
    st: CompanionStateSnapshot,
    *,
    now: datetime,
    day_bucket: str,
    default_max_per_day: int,
    max_per_day_cap: int,
    default_min_interval_hours: float,
) -> PacingVerdict:
    """Decide whether a companion DM is allowed under user prefs and backoff.

    Backoff tiers by ``effective_ignored`` (including an unanswered in-flight DM):
    - 0: user's preferred/default ``max_per_day`` and ``min_interval_hours``
    - 1: capped at 1/day and >= 12h interval
    - 2: capped at 1/day and >= 48h interval
    - >= 3: enter dormancy until the user actively chats again
    """
    if not st.enabled:
        return PacingVerdict(allowed=False, reason="disabled_by_user")
    if st.unreachable:
        return PacingVerdict(allowed=False, reason="dm_unreachable")
    if st.muted_until is not None and st.muted_until > now:
        return PacingVerdict(allowed=False, reason="muted")
    if st.dormant:
        return PacingVerdict(allowed=False, reason="dormant")

    eff_ignored = st.effective_ignored
    if eff_ignored >= _DORMANT_IGNORED_LIMIT:
        return PacingVerdict(
            allowed=False,
            reason="ignored_limit_reached",
            should_mark_dormant=True,
            effective_ignored=eff_ignored,
        )

    cap = max(1, int(max_per_day_cap))
    raw_max = (
        int(st.max_per_day)
        if st.max_per_day is not None
        else int(default_max_per_day)
    )
    base_max = max(1, min(cap, raw_max))
    base_interval = max(
        0.5,
        float(
            st.min_interval_hours
            if st.min_interval_hours is not None
            else default_min_interval_hours
        ),
    )

    if eff_ignored == 0:
        eff_max = base_max
        eff_interval = base_interval
    elif eff_ignored == 1:
        eff_max = 1
        eff_interval = max(base_interval, 12.0)
    else:
        eff_max = 1
        eff_interval = max(base_interval, 48.0)

    today_count = st.daily_count if st.daily_bucket == day_bucket else 0
    if today_count >= eff_max:
        return PacingVerdict(
            allowed=False,
            reason="daily_limit_reached",
            effective_max_per_day=eff_max,
            effective_min_interval_hours=eff_interval,
            effective_ignored=eff_ignored,
        )

    if st.last_sent_at is not None:
        elapsed_hours = (now - st.last_sent_at).total_seconds() / 3600.0
        if elapsed_hours < eff_interval:
            return PacingVerdict(
                allowed=False,
                reason="min_interval_cooldown",
                effective_max_per_day=eff_max,
                effective_min_interval_hours=eff_interval,
                effective_ignored=eff_ignored,
            )

    return PacingVerdict(
        allowed=True,
        reason="ok",
        effective_max_per_day=eff_max,
        effective_min_interval_hours=eff_interval,
        effective_ignored=eff_ignored,
    )


def is_within_active_hours(
    local_hour: int,
    hour_counts: dict[int, int],
    total_runs: int,
    *,
    default_start: int = 9,
    default_end: int = 23,
) -> bool:
    """Check whether ``local_hour`` falls inside the user's personal active hours."""
    hour = int(local_hour) % 24
    if total_runs < 10 or not hour_counts:
        start = int(default_start) % 24
        end = int(default_end) % 24
        if start <= end:
            return start <= hour <= end
        return hour >= start or hour <= end

    def _smoothed(h: int) -> float:
        return (
            0.5 * hour_counts.get((h - 1) % 24, 0)
            + float(hour_counts.get(h % 24, 0))
            + 0.5 * hour_counts.get((h + 1) % 24, 0)
        )

    score = _smoothed(hour)
    mean_score = sum(_smoothed(h) for h in range(24)) / 24.0
    return score >= max(1.5, mean_score * 0.35)


async def refresh_eligible_cache(*, force: bool = False) -> dict[int, CompanionCandidate]:
    """Load and cache eligible users from the database."""
    global _eligible_cache_loaded_at
    if not (app_config.agent and app_config.agent_companion_enabled):
        _eligible_cache.clear()
        _eligible_cache_loaded_at = 0.0
        return {}

    now_mono = time.monotonic()
    if (
        not force
        and _eligible_cache_loaded_at > 0.0
        and (now_mono - _eligible_cache_loaded_at) < _ELIGIBLE_CACHE_TTL_SECONDS
    ):
        return dict(_eligible_cache)

    async with _get_cache_lock():
        now_mono = time.monotonic()
        if (
            not force
            and _eligible_cache_loaded_at > 0.0
            and (now_mono - _eligible_cache_loaded_at) < _ELIGIBLE_CACHE_TTL_SECONDS
        ):
            return dict(_eligible_cache)

        candidates = await database.list_companion_eligible_users(
            whitelist=app_config.agent_companion_whitelist,
            whitelist_bypass_thresholds=app_config.agent_companion_whitelist_bypass_thresholds,
            min_affection=app_config.agent_companion_min_affection,
            active_window_days=app_config.agent_companion_active_window_days,
            min_recent_turns=app_config.agent_companion_min_recent_turns,
        )
        _eligible_cache.clear()
        for cand in candidates:
            _eligible_cache[cand.user_id] = cand
        _eligible_cache_loaded_at = time.monotonic()
        return dict(_eligible_cache)


async def is_user_companion_eligible(user_id: int) -> bool:
    """Return True if ``user_id`` is eligible for companion DMs or has saved state."""
    if not (app_config.agent and app_config.agent_companion_enabled):
        return False
    wl = app_config.agent_companion_whitelist
    if wl and user_id not in wl:
        return False
    eligible = await refresh_eligible_cache()
    if user_id in eligible:
        return True
    st = await database.get_companion_state(user_id)
    return st.exists_in_db


async def note_user_activity(user_id: int, *, is_private: bool) -> None:
    """Record incoming user conversation to update reply-rate and backoff state."""
    if is_private:
        cancel_group_debounce(user_id)
    if not app_config.agent:
        return
    try:
        changed = await database.note_companion_user_activity(
            user_id, is_private=is_private
        )
        if changed:
            invalidate_eligible_cache(user_id, evict=False)
            _schedule_background_cache_refresh()
    except Exception as e:
        logger.debug(f"companion: note_user_activity skipped for {user_id}: {e}")


def is_cached_eligible_user(user_id: int) -> bool:
    """Fast O(1) check against the in-memory eligibility cache."""
    return user_id in _eligible_cache


def observe_group_message(message: pyrogram.types.Message) -> None:
    """Lightweight O(1) observer for regular group messages from eligible users."""
    if not (
        app_config.agent
        and app_config.agent_companion_enabled
        and app_config.agent_companion_group_observe
    ):
        return
    user = message.from_user
    chat = message.chat
    if user is None or chat is None or user.id is None or chat.id is None:
        return
    if getattr(user, "is_bot", False):
        return
    if chat.type not in GROUP_CHAT_TYPES:
        return
    if not is_chat_allowed(chat.id):
        return

    cand = _eligible_cache.get(user.id)
    if cand is None or not cand.state.enabled or not cand.state.group_observe_enabled:
        return
    if cand.state.dormant or cand.state.unreachable:
        return

    raw_text = (message.text or message.caption or "").strip()
    if len(raw_text) < _MIN_GROUP_MSG_CHARS or raw_text.startswith("/"):
        return

    msg_dt = message.date
    if msg_dt is None:
        msg_dt = datetime.now(UTC)
    elif msg_dt.tzinfo is None:
        msg_dt = msg_dt.astimezone(UTC)
    else:
        msg_dt = msg_dt.astimezone(UTC)

    reply_sender: str | None = None
    reply_text: str | None = None
    reply_target = get_reply_target(message)
    if reply_target is not None:
        r_text = (reply_target.text or reply_target.caption or "").strip()
        if r_text:
            reply_text = " ".join(r_text.split())[:120]
            r_user = reply_target.sender_chat or reply_target.from_user
            if r_user is not None:
                reply_sender = (
                    getattr(r_user, "full_name", None)
                    or getattr(r_user, "title", None)
                    or getattr(r_user, "first_name", None)
                )

    buf = _group_obs_buf.get(user.id)
    if buf is None:
        while len(_group_obs_buf) >= _MAX_OBSERVED_USERS:
            evicted_uid, _ = _group_obs_buf.popitem(last=False)
            cancel_group_debounce(evicted_uid)
        buf = deque(maxlen=_MAX_GROUP_MSGS_PER_USER)
        _group_obs_buf[user.id] = buf
    else:
        _group_obs_buf.move_to_end(user.id)

    buf.append(
        ObservedGroupMessage(
            chat_id=chat.id,
            chat_title=chat.title or f"群 {chat.id}",
            message_id=message.id,
            date=msg_dt,
            text=" ".join(raw_text.split())[:300],
            reply_to_sender=reply_sender,
            reply_to_text=reply_text,
        )
    )

    _schedule_group_debounce(user.id)


def _schedule_group_debounce(user_id: int) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    cancel_group_debounce(user_id)
    min_s = int(app_config.agent_companion_group_debounce_min_seconds)
    max_s = max(min_s, int(app_config.agent_companion_group_debounce_max_seconds))
    delay = random.uniform(min_s, max_s)
    task = asyncio.create_task(
        _debounced_group_eval(user_id, delay),
        name=f"companion-group-obs-{user_id}",
    )
    _group_debounce_tasks[user_id] = task
    _inflight_tasks.add(task)
    task.add_done_callback(_inflight_tasks.discard)


async def _debounced_group_eval(user_id: int, delay_seconds: float) -> None:
    current_task = asyncio.current_task()
    try:
        await asyncio.sleep(delay_seconds)
    except asyncio.CancelledError:
        return
    finally:
        if _group_debounce_tasks.get(user_id) is current_task:
            _group_debounce_tasks.pop(user_id, None)

    try:
        await evaluate_user_group_observations(user_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            f"companion: group observation eval failed for user {user_id}: "
            f"{e.__class__.__name__}: {e}"
        )


def _format_recent_hooks(hooks: list[dict[str, Any]], tz: tzinfo) -> str:
    if not hooks:
        return "（无近期主动私聊记录）"
    lines: list[str] = []
    for item in hooks[-5:]:
        at_raw = item.get("at")
        summary = str(item.get("summary") or "").strip()
        track = str(item.get("track") or "").strip()
        if not summary:
            continue
        at_label = ""
        if isinstance(at_raw, str):
            try:
                dt = datetime.fromisoformat(at_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                at_label = dt.astimezone(tz).strftime("%m-%d %H:%M")
            except ValueError:
                at_label = at_raw[:16]
        lines.append(f"- [{at_label} {track}] {summary}")
    return "\n".join(lines) if lines else "（无近期主动私聊记录）"


def _format_observed_group_messages(
    messages: list[ObservedGroupMessage], tz: tzinfo
) -> str:
    lines: list[str] = []
    for msg in messages:
        t = msg.date.astimezone(tz).strftime("%H:%M")
        prefix = f"[{t} | {msg.chat_title}]"
        if msg.reply_to_text:
            who = msg.reply_to_sender or "群友"
            lines.append(f"{prefix} (回复 {who}: {msg.reply_to_text}) {msg.text}")
        else:
            lines.append(f"{prefix} {msg.text}")
    return "\n".join(lines)


def _build_decision_brief(
    *,
    cand: CompanionCandidate,
    st: CompanionStateSnapshot,
    profile: datatype.UserMemoryProfile | None,
    recent_memories: list[Any],
    activity: CompanionActivitySnapshot,
    track: Literal["periodic", "group_observe"],
    observed_messages: list[ObservedGroupMessage] | None,
    now: datetime,
    tz: tzinfo,
) -> str:
    local_now = now.astimezone(tz)
    lines: list[str] = [
        f"触发轨道: {track}",
        f"当前本地时间: {local_now.strftime('%Y-%m-%d %H:%M %A')} ({_time_of_day_label(local_now.hour)})",
        f"用户: {cand.full_name} (好感度={cand.affection}, 近{app_config.agent_companion_active_window_days}天与bot对话={cand.recent_turns}次)",
        f"主动陪伴状态: 今日已发={st.daily_count if st.daily_bucket == _local_day_bucket(now) else 0}, 连续未回复={st.effective_ignored}",
    ]
    if st.style_note:
        lines.append(f"用户主动陪伴偏好备注: {st.style_note}")
    if activity.last_private_chat_at is not None:
        gap_h = (now - activity.last_private_chat_at).total_seconds() / 3600.0
        lines.append(f"距离上次私聊对话: {gap_h:.1f} 小时")
    if activity.last_any_chat_at is not None:
        gap_any_h = (now - activity.last_any_chat_at).total_seconds() / 3600.0
        lines.append(f"距离上次任意场景与bot对话: {gap_any_h:.1f} 小时")
    if st.last_sent_at is not None:
        gap_sent_h = (now - st.last_sent_at).total_seconds() / 3600.0
        lines.append(f"距离上次主动私聊: {gap_sent_h:.1f} 小时")

    if profile is not None and not profile.is_empty():
        profile_lines: list[str] = []
        if profile.identity:
            profile_lines.append(f"身份: {profile.identity}")
        if profile.personality:
            profile_lines.append(f"性格风格: {profile.personality}")
        if profile.relationship:
            profile_lines.append(f"关系: {profile.relationship}")
        if profile.preferences:
            profile_lines.append(f"偏好: {'；'.join(profile.preferences)}")
        if profile.current_focus:
            profile_lines.append(f"近期关注: {'；'.join(profile.current_focus)}")
        if profile.open_loops:
            profile_lines.append(f"待跟进/挂念(open_loops): {'；'.join(profile.open_loops)}")
        if profile_lines:
            lines.append("\n个人核心画像:\n" + "\n".join(profile_lines))

    if recent_memories:
        mem_lines = []
        for item in recent_memories[:6]:
            dt_part = ""
            if getattr(item, "happened_at", None):
                dt_part = item.happened_at.astimezone(tz).strftime("%m-%d") + " "
            mem_lines.append(f"- [{dt_part}{item.kind}] {item.content}")
        lines.append("\n近期个人长期记忆:\n" + "\n".join(mem_lines))

    if observed_messages:
        lines.append(
            "\n用户在群里的最新日常发言（未 @ bot）:\n"
            + _format_observed_group_messages(observed_messages, tz)
        )

    if activity.recent_snippets:
        snip_lines = []
        for s in activity.recent_snippets[:4]:
            loc = "私聊" if s.is_private else "群聊"
            t = s.started_at.astimezone(tz).strftime("%m-%d %H:%M")
            if s.user_text:
                snip_lines.append(
                    f"- [{t} {loc}] 对方说: {s.user_text} -> kmua曾说: {s.output_text}"
                )
            else:
                snip_lines.append(f"- [{t} {loc}] kmua曾说: {s.output_text}")
        lines.append("\n近期与bot的对话片段:\n" + "\n".join(snip_lines))

    lines.append("\n近期已发主动私聊（避免重复同一话题）:\n" + _format_recent_hooks(st.recent_hooks, tz))
    return "\n".join(lines)


def build_companion_prompt(
    *,
    track: Literal["periodic", "group_observe"],
    vibe: str | None,
    st: CompanionStateSnapshot,
    recent_memories: list[Any],
    observed_messages: list[ObservedGroupMessage] | None,
    activity: CompanionActivitySnapshot,
    now: datetime,
    tz: tzinfo,
) -> str:
    """Build the `<system_reminder>` steering prompt for a companion DM run."""
    local_now = now.astimezone(tz)
    time_desc = f"{local_now.strftime('%Y-%m-%d %H:%M %A')} ({_time_of_day_label(local_now.hour)})"

    parts: list[str] = [
        "<system_reminder>",
        f"现在是 {time_desc}。这是一次你主动私聊这位非常亲近的高好感好友的陪伴时机。",
    ]
    if st.style_note:
        parts.append(f"对方的个人陪伴偏好备注：{st.style_note}（务必尊重）。")

    if track == "group_observe" and observed_messages:
        parts.append(
            "触发来源：你刚才在共同的群里路过看到了对方的最新日常发言：\n"
            + _format_observed_group_messages(observed_messages, tz)
        )
        if vibe == "practical_help":
            parts.append(
                "建议切入方向：对方似乎遇到了工具/软件槽点或具体问题。"
                "如果你需要查更好的替代方案或资料，请先调用搜索/工具核实后再整理成简洁实用、好读的建议发给他；"
                "如果查完发现没有什么真正有帮助的方案，直接调用 `EndTurn` 保持沉默即可。"
            )
        elif vibe == "emotional_care":
            parts.append(
                "建议切入方向：对方在群里流露出疲惫、压力或情绪波动，可以私聊温柔地关心、哄一哄或轻松陪聊两句，不要说教。"
            )
        else:
            parts.append(
                "建议切入方向：顺着对方在群里分享的动态自然私聊夸夸、搭话或关心两句。"
            )
        parts.append(
            "措辞与边界要求：\n"
            "- 大方自然地交代来源（例如「刚才在群里路过看到你说……」「刚在群里刷到你在吐槽……」），绝不要装作凭空猜到的读心术；\n"
            "- 语气轻盈、给足台阶（如「顺手帮你看了一眼，用不上就算啦」），不要给对方压力；\n"
            "- 仅在私聊里与本人交流，不要评头论足群里其他无关成员，也不要翻旧账或戳痛处。"
        )
    else:
        vibe_guide = {
            "greeting": "顺应当前时段发一句有温度、带人设感的早安/晚安或时段问候，可以自然结合对他的了解，不要像群发模板。",
            "affectionate_banter": "像亲近的人一样发一句轻松日常寒暄、撒撒娇、碎碎念或随口分享小念头，活泼自然。",
            "open_loop_followup": "自然顺嘴关心一下记忆里对方之前提过的待办/项目/约定或近期关注的事，像真记在心上一样。",
            "gentle_care": "轻柔冒泡问候关心一下对方近况，不催不粘，舒服自然。",
        }.get(
            vibe or "",
            "结合当前时段、亲密度和记忆，自然发一句日常陪伴、早晚问候、撒娇或关心。",
        )
        parts.append(f"建议切入方向：{vibe_guide}")

    if recent_memories:
        mem_lines = [f"- [{m.kind}] {m.content}" for m in recent_memories[:5]]
        parts.append("可供自然参考的近期个人记忆（不必生硬全提）：\n" + "\n".join(mem_lines))

    if activity.recent_snippets:
        snip_lines = []
        for s in activity.recent_snippets[:3]:
            loc = "私聊" if s.is_private else "群聊"
            t = s.started_at.astimezone(tz).strftime("%m-%d %H:%M")
            if s.user_text:
                snip_lines.append(
                    f"- [{loc} {t}] 对方说: {s.user_text} -> kmua曾说: {s.output_text}"
                )
            else:
                snip_lines.append(f"- [{loc} {t}] kmua曾说: {s.output_text}")
        parts.append("最近几次与 kmua 的互动参考：\n" + "\n".join(snip_lines))

    if st.recent_hooks:
        parts.append(
            "你最近主动私聊过的内容（切忌重复同样的话题或开场白）：\n"
            + _format_recent_hooks(st.recent_hooks, tz)
        )

    parts.append(
        "硬性约束：\n"
        "- 用你平常和对方私聊的口吻发一条简短自然的消息（实用调研建议可适当清晰分点，但仍保持精炼）；\n"
        "- 如需先调用搜索或记忆工具核实信息，请静默调用工具，不要输出“我先去查一下”等过程播报，查完后再输出最终消息或调用 `EndTurn`；\n"
        "- 绝不要提及本系统提醒、记忆库、巡检或后台机制；\n"
        "- 如果你仔细判断后觉得此时发消息还是略显勉强、重复或冒犯，请直接调用 `EndTurn` 保持沉默；\n"
        "- 不要调用 `ask_user`。"
    )
    parts.append("</system_reminder>")
    return "\n".join(parts)


def _build_companion_message(
    *,
    client: PyrogramClient,
    chat: tg_types.Chat,
    user: tg_types.User,
    text: str,
) -> tg_types.Message:
    """Build a synthetic private `Message(id=0)` for headless companion delivery."""
    target_chat_id = chat.id if chat.id is not None else user.id
    assert target_chat_id is not None
    message = tg_types.Message(
        id=0,
        chat=chat,
        from_user=user,
        text=text,  # type: ignore[arg-type]
        date=datetime.now(UTC),
    )
    message._client = client
    setattr(message, "_companion_unreachable", False)

    async def _reply_text(self: tg_types.Message, body: str, **kwargs: Any) -> Any:
        send_kwargs = dict(kwargs)
        send_kwargs.pop("quote", None)
        send_kwargs.pop("reply_parameters", None)
        send_kwargs.pop("ephemeral_message_parameters", None)
        send_kwargs.pop("message_thread_id", None)
        try:
            return await client.send_message(target_chat_id, body, **send_kwargs)
        except pyrogram.errors.FloodWait as e:
            await asyncio.sleep(int(getattr(e, "value", 1)) + 1)
            return await client.send_message(target_chat_id, body, **send_kwargs)
        except _PERMANENT_SEND_ERRORS:
            setattr(self, "_companion_unreachable", True)
            raise

    message.reply_text = types.MethodType(_reply_text, message)  # type: ignore[method-assign]
    return message


def _get_runtime_pipeline() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    from kmua.bot.client import client
    from kmua.plugins.agent import agent as agent_module

    return (
        client,
        agent_module.agent,
        agent_module.model,
        agent_module.multimodal_model,
        agent_module.powermemory,
        agent_module.personal_memory,
        agent_module._run_registered,
    )


async def _check_channel_requirement(client: Any, user_id: int) -> bool:
    channel = app_config.agent_private_chat_required_channel
    if not channel:
        return True
    from kmua.plugins.agent import agent as agent_module

    checker = getattr(agent_module, "_is_channel_member", None)
    if checker is None:
        return True
    return bool(await checker(client, user_id, channel))


async def _load_recent_personal_memories(
    personal_mem: Any, user_id: int, now: datetime
) -> list[Any]:
    if personal_mem is None:
        return []
    try:
        return await personal_mem.list_recent(
            user_id=user_id,
            include_private=True,
            since=now - timedelta(days=14),
            limit=6,
        )
    except Exception as e:
        logger.debug(f"companion: list_recent personal memories failed for {user_id}: {e}")
        return []


async def _global_daily_budget_available(day_bucket: str) -> bool:
    limit = int(app_config.agent_companion_global_daily_limit)
    if limit <= 0:
        return True
    sent = await database.count_companion_sent_today(day_bucket)
    return sent < limit


def _history_near_compaction_limit(history: list[ModelMessage]) -> bool:
    window = app_config.agent_context_window_tokens
    ratio = app_config.agent_context_compress_ratio
    if window <= 0 or ratio <= 0:
        return False
    target = int(window * ratio)
    if target <= 0:
        return False
    return estimate_context_tokens(history) >= max(
        0, target - _COMPACTION_HEADROOM_TOKENS
    )


async def _run_companion_pipeline(
    *,
    cand: CompanionCandidate,
    track: Literal["periodic", "group_observe"],
    observed_messages: list[ObservedGroupMessage] | None = None,
) -> bool:
    """Screen and (if approved) deliver one companion DM for ``cand``."""
    user_id = cand.user_id
    if user_id in _evaluating_users:
        return False
    _evaluating_users.add(user_id)
    try:
        return await _run_companion_pipeline_locked(
            cand=cand,
            track=track,
            observed_messages=observed_messages,
        )
    finally:
        _evaluating_users.discard(user_id)


async def _run_companion_pipeline_locked(
    *,
    cand: CompanionCandidate,
    track: Literal["periodic", "group_observe"],
    observed_messages: list[ObservedGroupMessage] | None = None,
) -> bool:
    """Inner companion screening & delivery body, serialized per user."""
    user_id = cand.user_id
    now = datetime.now(UTC)
    tz = _get_local_tz()
    day_bucket = _local_day_bucket(now)

    if not is_chat_allowed(user_id):
        return False

    from kmua.plugins.agent import tools

    if await tools.is_user_blocked(user_id):
        return False
    if state.is_running(user_id, user_id):
        return False
    if await tools.get_ask_state(user_id, user_id) is not None:
        return False

    if not await _global_daily_budget_available(day_bucket):
        logger.info(f"companion: global daily limit reached ({day_bucket}); skipping")
        return False

    fresh_state = await database.get_companion_state(user_id)
    if track == "group_observe" and not fresh_state.group_observe_enabled:
        return False

    pacing = evaluate_pacing(
        fresh_state,
        now=now,
        day_bucket=day_bucket,
        default_max_per_day=app_config.agent_companion_default_max_per_day,
        max_per_day_cap=app_config.agent_companion_max_per_day_cap,
        default_min_interval_hours=app_config.agent_companion_default_min_interval_hours,
    )
    if not pacing.allowed:
        if pacing.should_mark_dormant:
            await database.mark_companion_dormant(user_id)
            invalidate_eligible_cache(user_id, evict=True)
            logger.info(
                f"companion: user {user_id} marked dormant after "
                f"{pacing.effective_ignored} unanswered DMs"
            )
        return False

    activity = await database.get_user_companion_activity_snapshot(
        user_id, local_tz=tz, now=now
    )

    if track == "periodic":
        cooldown_h = float(app_config.agent_companion_recent_chat_cooldown_hours)
        if (
            cooldown_h > 0
            and activity.last_any_chat_at is not None
            and (now - activity.last_any_chat_at).total_seconds() < cooldown_h * 3600.0
        ):
            return False
        local_hour = now.astimezone(tz).hour
        if not is_within_active_hours(
            local_hour,
            activity.active_hour_counts,
            activity.total_recent_runs,
            default_start=app_config.agent_companion_default_active_start_hour,
            default_end=app_config.agent_companion_default_active_end_hour,
        ):
            return False

    (
        client,
        main_agent,
        main_model,
        mm_model,
        powermemory,
        personal_mem,
        run_registered,
    ) = _get_runtime_pipeline()
    if main_agent is None or main_model is None:
        return False

    profile = await user_memory.get_user_memory(user_id, for_prompt=True)
    recent_memories = await _load_recent_personal_memories(personal_mem, user_id, now)

    brief = _build_decision_brief(
        cand=cand,
        st=fresh_state,
        profile=profile,
        recent_memories=recent_memories,
        activity=activity,
        track=track,
        observed_messages=observed_messages,
        now=now,
        tz=tz,
    )

    # Conservative fallback if no decision model is configured:
    # - Track A stays fail-closed (never burn main LLM on unscreened group chat).
    # - Track B allows outreach only when open_loops exist or >= 12h since last chat.
    fallback_allow = False
    fallback_vibe: str | None = None
    if track == "periodic":
        if profile is not None and profile.open_loops:
            fallback_allow = True
            fallback_vibe = "open_loop_followup"
        elif (
            activity.last_any_chat_at is None
            or (now - activity.last_any_chat_at).total_seconds() >= 12 * 3600
        ):
            fallback_allow = True
            fallback_vibe = "greeting"

    gate = await decision.screen_companion_opportunity(
        brief=brief,
        track=track,
        user_id=user_id,
        fallback_allow=fallback_allow,
        fallback_vibe=fallback_vibe,
    )
    if not gate.should_send:
        logger.debug(
            f"companion: skipped user {user_id} (track={track}, reason={gate.reason})"
        )
        return False

    if app_config.agent_companion_dry_run:
        logger.info(
            f"companion: [DRY-RUN] would DM user {user_id} "
            f"(track={track}, vibe={gate.vibe}, reason={gate.reason})"
        )
        return False

    async with _get_semaphore():
        conv_lock = state.get_conversation_lock(user_id, user_id)
        if conv_lock.locked():
            return False

        async with conv_lock:
            with state.scheduled_run_scope(user_id, user_id):
                if state.peek_steering(user_id, user_id):
                    return False
                if await tools.get_ask_state(user_id, user_id) is not None:
                    return False
                if not await _global_daily_budget_available(day_bucket):
                    return False

                latest_state = await database.get_companion_state(user_id)
                recheck = evaluate_pacing(
                    latest_state,
                    now=datetime.now(UTC),
                    day_bucket=day_bucket,
                    default_max_per_day=app_config.agent_companion_default_max_per_day,
                    max_per_day_cap=app_config.agent_companion_max_per_day_cap,
                    default_min_interval_hours=app_config.agent_companion_default_min_interval_hours,
                )
                if not recheck.allowed:
                    return False
                if track == "group_observe" and not latest_state.group_observe_enabled:
                    return False

                if not await _check_channel_requirement(client, user_id):
                    return False

                try:
                    chat = await client.get_chat(user_id)
                except _PERMANENT_SEND_ERRORS as e:
                    await database.mark_companion_unreachable(user_id)
                    invalidate_eligible_cache(user_id, evict=True)
                    logger.info(
                        f"companion: user {user_id} DM unreachable "
                        f"({e.__class__.__name__}); marked unreachable"
                    )
                    return False

                if getattr(chat, "type", None) != pyrogram.enums.ChatType.PRIVATE:
                    return False

                db_user = await database.get_user_by_id(user_id)
                if db_user is not None and (db_user.is_blocked or db_user.is_bot):
                    return False

                user = tg_types.User(
                    id=user_id,
                    first_name=(
                        (db_user.full_name if db_user is not None else None)
                        or cand.full_name
                    ),
                    username=(
                        db_user.username if db_user is not None else cand.username
                    ),
                    is_bot=False,
                )
                user_data = db_user or SimpleNamespace(
                    id=user_id,
                    full_name=cand.full_name,
                    username=cand.username,
                    user_config=None,
                )

                nudge_text = build_companion_prompt(
                    track=track,
                    vibe=gate.vibe,
                    st=latest_state,
                    recent_memories=recent_memories,
                    observed_messages=observed_messages,
                    activity=activity,
                    now=datetime.now(UTC),
                    tz=tz,
                )
                trigger_msg = _build_companion_message(
                    client=client,
                    chat=chat,
                    user=user,
                    text=nudge_text,
                )

                raw_history: list[ModelMessage] = await load_conversation_history(
                    user_id, user_id, persist_pruned=False
                )
                use_existing_history = bool(raw_history)
                if use_existing_history and (
                    _history_near_compaction_limit(raw_history)
                    or (
                        app_config.agent_multimodal_mode == "transcribe"
                        and prompt_module.check_needs_multimodal([], raw_history)
                    )
                ):
                    # Avoid overflowing or failing on an almost-full / untranscribed
                    # warm thread; run cleanly without overwriting the warm history.
                    history: list[ModelMessage] = []
                    persist_this_run = False
                else:
                    history = raw_history
                    persist_this_run = True

                instructions = app_config.agent_prompt or ""
                prompt_override = await runner.get_chat_prompt_override(user_id)
                if prompt_override:
                    instructions = prompt_override
                affection_prompt = await prompt_module.get_user_affection_prompt(
                    user_id
                )
                if affection_prompt:
                    instructions = (
                        f"{instructions}\n\n{affection_prompt}"
                        if instructions
                        else affection_prompt
                    )

                if history:
                    user_prompt: list[Any] = [nudge_text]
                else:
                    ctx_info = await prompt_module.build_ctx_info(
                        message=trigger_msg,
                        user=user,
                        user_data=user_data,
                        history=history,
                        is_group_chat=False,
                    )
                    user_prompt, _, _ = await prompt_module.get_input_prompt(
                        client,
                        trigger_msg,
                        include_nearby=0,
                        ctx=ctx_info,
                        coverage=None,
                    )

                deps = datatype.ContextDeps(
                    user_id=user_id,
                    chat_id=user_id,
                    message=trigger_msg,
                    client=client,
                    instructions=instructions,
                    powermemory=powermemory,
                    personal_memory=personal_mem,
                    history=list(history),
                    is_scheduled_run=False,
                    is_proactive_run=True,
                    is_companion_run=True,
                )
                subject = quota.Subject(
                    user_id=user_id, chat_id=user_id, in_group=False
                )

                try:
                    with trace.detached_trace():
                        delivered_text = await run_registered(
                            user_id,
                            user_id,
                            runner.run_agent(
                                agi=main_agent,
                                client=client,
                                message=trigger_msg,
                                user_id=user_id,
                                chat_id=user_id,
                                user_prompt=user_prompt,
                                history=list(history),
                                deps=deps,
                                multimodal_model=mm_model,
                                model=main_model,
                                lang=cand.lang,
                                subject=subject,
                                trace_kind="companion_dm",
                                coverage_meta=None,
                                persist_history=persist_this_run,
                                persist_history_if_silent=False,
                                show_typing=False,
                                timeout=app_config.agent_companion_timeout,
                                raise_on_error=True,
                                charge_quota=False,
                            ),
                        )
                except _PERMANENT_SEND_ERRORS as e:
                    await database.mark_companion_unreachable(user_id)
                    invalidate_eligible_cache(user_id, evict=True)
                    logger.info(
                        f"companion: delivery to user {user_id} failed permanently "
                        f"({e.__class__.__name__}); marked unreachable"
                    )
                    return False

                if getattr(trigger_msg, "_companion_unreachable", False):
                    await database.mark_companion_unreachable(user_id)
                    invalidate_eligible_cache(user_id, evict=True)
                    return False

                if isinstance(delivered_text, str) and delivered_text.strip():
                    compact = " ".join(delivered_text.split())[:180]
                    vibe_prefix = f"[{gate.vibe}] " if gate.vibe else ""
                    await database.record_companion_sent(
                        user_id,
                        track=track,
                        hook_summary=f"{vibe_prefix}{compact}",
                        day_bucket=day_bucket,
                    )
                    invalidate_eligible_cache(user_id, evict=False)
                    _schedule_background_cache_refresh()
                    logger.info(
                        f"companion: delivered DM to user {user_id} "
                        f"(track={track}, vibe={gate.vibe}, chars={len(delivered_text)})"
                    )
                    return True

                logger.info(
                    f"companion: agent stayed silent via EndTurn for user {user_id} "
                    f"(track={track}, vibe={gate.vibe})"
                )
                return False


async def evaluate_user_group_observations(user_id: int) -> bool:
    """Evaluate newly observed group messages for ``user_id`` (Track A)."""
    if not (
        app_config.agent
        and app_config.agent_companion_enabled
        and app_config.agent_companion_group_observe
    ):
        return False

    buf = _group_obs_buf.get(user_id)
    if not buf:
        return False

    now = datetime.now(UTC)
    cutoff = now - _GROUP_MSG_MAX_AGE
    fresh_msgs: list[ObservedGroupMessage] = []
    for msg in list(buf):
        if msg.date < cutoff:
            continue
        cursor = _group_obs_cursors.get((user_id, msg.chat_id), 0)
        if msg.message_id > cursor:
            fresh_msgs.append(msg)

    if not fresh_msgs:
        return False

    # Advance cursors immediately so the same batch is never re-screened.
    for msg in fresh_msgs:
        key = (user_id, msg.chat_id)
        if msg.message_id > _group_obs_cursors.get(key, 0):
            _group_obs_cursors[key] = msg.message_id

    eligible = await refresh_eligible_cache()
    cand = eligible.get(user_id)
    if cand is None:
        return False

    return await _run_companion_pipeline(
        cand=cand,
        track="group_observe",
        observed_messages=fresh_msgs[-10:],
    )


async def companion_sweep_tick() -> None:
    """Periodic sweep evaluating eligible high-affection users (Track B)."""
    if not (
        app_config.agent
        and app_config.agent_model
        and app_config.agent_companion_enabled
    ):
        return

    candidates = list((await refresh_eligible_cache(force=True)).values())
    if not candidates:
        return

    day_bucket = _local_day_bucket()
    if not await _global_daily_budget_available(day_bucket):
        return

    random.shuffle(candidates)
    for cand in candidates:
        if not await _global_daily_budget_available(day_bucket):
            break
        try:
            await _run_companion_pipeline(cand=cand, track="periodic")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                f"companion: periodic sweep failed for user {cand.user_id}: "
                f"{e.__class__.__name__}: {e}"
            )


__all__ = [
    "ObservedGroupMessage",
    "PacingVerdict",
    "build_companion_prompt",
    "cancel_all_companion",
    "cancel_group_debounce",
    "companion_sweep_tick",
    "evaluate_pacing",
    "evaluate_user_group_observations",
    "invalidate_eligible_cache",
    "is_cached_eligible_user",
    "is_user_companion_eligible",
    "is_within_active_hours",
    "note_user_activity",
    "observe_group_message",
    "refresh_eligible_cache",
]
