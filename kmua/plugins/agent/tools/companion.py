"""Agent tool allowing users (via natural conversation) and the main agent to
control proactive companion DM preferences (enable/disable, mute, frequency,
group-chat observation, and style notes).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from kmua import database
from kmua.config import app_config
from kmua.database.agent_companion import _UNSET, CompanionStateSnapshot
from kmua.logger import logger

from .. import datatype


def _format_companion_status(st: CompanionStateSnapshot) -> str:
    cap = app_config.agent_companion_max_per_day_cap
    eff_max = (
        st.max_per_day
        if st.max_per_day is not None
        else app_config.agent_companion_default_max_per_day
    )
    eff_interval = (
        st.min_interval_hours
        if st.min_interval_hours is not None
        else app_config.agent_companion_default_min_interval_hours
    )
    mute_str = "无"
    if st.muted_until is not None and st.muted_until > datetime.now(UTC):
        mute_str = st.muted_until.astimezone().strftime("%Y-%m-%d %H:%M %Z")
    lines = [
        f"- 主动私聊总开关: {'开启' if st.enabled else '已关闭'}",
        f"- 群聊日常感知主动私聊: {'开启' if st.group_observe_enabled else '已关闭'}",
        f"- 每日最高频率上限: {eff_max} 次/天 (系统允许范围 1~{cap})",
        f"- 两次主动私聊最小间隔: {eff_interval:g} 小时",
        f"- 临时免打扰截止: {mute_str}",
        f"- 个人陪伴风格备注: {st.style_note or '无'}",
    ]
    if st.dormant:
        lines.append("- 当前状态: 因连续未回复暂处于自动休眠（用户主动对话后自动恢复）")
    return "\n".join(lines)


def _parse_iso_future(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(UTC)


async def prepare_companion_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Expose companion preference management only to eligible users.

    Intentionally keeps tool visibility stable across short-idle proactive
    keep-alive runs (`is_proactive_run=True`) so the provider KV prompt cache
    prefix is never invalidated; those runs are blocked inside the tool body.
    """
    if not app_config.agent_companion_enabled:
        return None
    if ctx.deps.is_scheduled_run:
        return None
    try:
        from .. import companion

        if await companion.is_user_companion_eligible(ctx.deps.user_id):
            return tool_def
    except Exception as e:
        logger.debug(f"prepare_companion_tools check failed: {e}")
    return None


async def manage_companion_preference(
    ctx: RunContext[datatype.ContextDeps],
    action: Literal["status", "disable", "enable", "mute", "unmute", "update"],
    *,
    mute_hours: float | None = None,
    mute_until: str | None = None,
    max_per_day: int | None = None,
    min_interval_hours: float | None = None,
    group_observe_enabled: bool | None = None,
    style_note: str | None = None,
) -> str:
    """Manage the current user's proactive companion DM settings.

    Use this whenever the user expresses preferences about kmua proactively
    messaging them in private chat — e.g. asking kmua to stop messaging them
    proactively (`action="disable"`), pause for a few days (`action="mute"`),
    adjust frequency (`max_per_day` / `min_interval_hours`), turn off/on
    following up on their group messages (`group_observe_enabled`), or record
    personal companionship style preferences (`style_note`, such as liking
    morning/night greetings, affectionate banter, or quiet mornings).

    Args:
        action: One of ``"status"``, ``"disable"``, ``"enable"``, ``"mute"``,
            ``"unmute"``, or ``"update"``.
        mute_hours: For ``action="mute"``, duration in hours (1 to 720).
        mute_until: For ``action="mute"``, optional ISO-8601 timestamp instead of
            ``mute_hours``.
        max_per_day: For ``action="update"``, max proactive DMs per day
            (clamped to ``1..agent_companion_max_per_day_cap``).
        min_interval_hours: For ``action="update"``, minimum hours between
            proactive DMs (0.5 to 168).
        group_observe_enabled: For ``action="update"``, whether kmua may notice
            their group chat messages and reach out in DM when helpful/caring.
        style_note: For ``action="update"``, concise natural-language preference
            note (<=500 chars); pass empty string ``""`` to clear.
    """
    from .. import companion

    user_id = ctx.deps.user_id
    is_bg_companion = bool(getattr(ctx.deps, "is_companion_run", False))
    if getattr(ctx.deps, "is_proactive_run", False) and not is_bg_companion:
        return "Error: Managing companion preferences is disabled during proactive check-ins."
    current = await database.get_companion_state(user_id)

    if action == "status":
        return "当前主动陪伴设置：\n" + _format_companion_status(current)

    if action == "disable":
        updated = await database.update_companion_preferences(
            user_id,
            enabled=False,
        )
        companion.cancel_group_debounce(user_id)
        companion.invalidate_eligible_cache(user_id, evict=True)
        if updated is None:
            return "未找到该用户记录，无法更新设置。"
        return "已关闭对该用户的主动私聊陪伴。\n" + _format_companion_status(updated)

    if action == "enable":
        if is_bg_companion:
            return "后台主动私聊运行中不允许自行开启或调高频率，需由用户在对话中提出。"
        updated = await database.update_companion_preferences(
            user_id,
            enabled=True,
            muted_until=None,
            reset_backoff=True,
        )
        companion.invalidate_eligible_cache(user_id)
        if updated is None:
            return "未找到该用户记录，无法更新设置。"
        return "已重新开启主动私聊陪伴。\n" + _format_companion_status(updated)

    if action == "mute":
        now = datetime.now(UTC)
        target_dt: datetime | None = None
        if mute_until:
            try:
                target_dt = _parse_iso_future(mute_until)
            except ValueError:
                return f"无法解析 mute_until 时间格式: {mute_until!r}，请使用 ISO-8601 格式或传 mute_hours。"
        elif mute_hours is not None:
            hours = max(1.0, min(720.0, float(mute_hours)))
            target_dt = now + timedelta(hours=hours)
        else:
            target_dt = now + timedelta(hours=24)

        if target_dt <= now:
            return "免打扰截止时间必须晚于当前时间。"
        max_future = now + timedelta(days=30)
        if target_dt > max_future:
            target_dt = max_future

        updated = await database.update_companion_preferences(
            user_id,
            muted_until=target_dt,
        )
        companion.cancel_group_debounce(user_id)
        companion.invalidate_eligible_cache(user_id, evict=True)
        if updated is None:
            return "未找到该用户记录，无法更新设置。"
        return "已设置临时免打扰。\n" + _format_companion_status(updated)

    if action == "unmute":
        if is_bg_companion:
            return "后台主动私聊运行中不允许自行取消免打扰。"
        updated = await database.update_companion_preferences(
            user_id,
            muted_until=None,
        )
        companion.invalidate_eligible_cache(user_id)
        if updated is None:
            return "未找到该用户记录，无法更新设置。"
        return "已取消临时免打扰。\n" + _format_companion_status(updated)

    if action == "update":
        cap = max(1, int(app_config.agent_companion_max_per_day_cap))
        cur_max = (
            current.max_per_day
            if current.max_per_day is not None
            else app_config.agent_companion_default_max_per_day
        )
        cur_interval = (
            current.min_interval_hours
            if current.min_interval_hours is not None
            else app_config.agent_companion_default_min_interval_hours
        )

        new_max: object = _UNSET
        if max_per_day is not None:
            clamped_max = max(1, min(cap, int(max_per_day)))
            if is_bg_companion and clamped_max > cur_max:
                return "后台主动私聊运行中只能调低频率，不允许自行调高每日上限。"
            new_max = clamped_max

        new_interval: object = _UNSET
        if min_interval_hours is not None:
            clamped_interval = max(0.5, min(168.0, float(min_interval_hours)))
            if is_bg_companion and clamped_interval < cur_interval:
                return "后台主动私聊运行中只能拉长间隔，不允许自行缩短最小间隔。"
            new_interval = clamped_interval

        new_group_obs: object = _UNSET
        if group_observe_enabled is not None:
            if is_bg_companion and group_observe_enabled and not current.group_observe_enabled:
                return "后台主动私聊运行中不允许自行重新开启群聊发言感知。"
            new_group_obs = bool(group_observe_enabled)

        new_note: object = _UNSET
        if style_note is not None:
            cleaned = style_note.strip()
            new_note = cleaned[:500] if cleaned else None

        if (
            new_max is _UNSET
            and new_interval is _UNSET
            and new_group_obs is _UNSET
            and new_note is _UNSET
        ):
            return "未提供需要更新的字段。当前设置：\n" + _format_companion_status(current)

        updated = await database.update_companion_preferences(
            user_id,
            max_per_day=new_max,
            min_interval_hours=new_interval,
            group_observe_enabled=new_group_obs,
            style_note=new_note,
        )
        if new_group_obs is False:
            companion.cancel_group_debounce(user_id)
        companion.invalidate_eligible_cache(user_id, evict=True)
        if updated is None:
            return "未找到该用户记录，无法更新设置。"
        return "已更新主动陪伴偏好。\n" + _format_companion_status(updated)

    return f"不支持的操作: {action!r}"


__all__ = [
    "manage_companion_preference",
    "prepare_companion_tools",
]
