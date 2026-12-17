"""Schedule parsing and next-run computation for agent scheduled tasks.

Two kinds are supported:

- ``once``: ``schedule_value`` is an ISO 8601 datetime (a value without an
  offset is read in the task's timezone). It fires once and is then disabled.
- ``cron``: ``schedule_value`` is a 5-field crontab expression
  (``minute hour day-of-month month day-of-week``) evaluated in the task's
  IANA timezone.

All returned datetimes are timezone-aware UTC; anything stored in the database
and read back naive is UTC (SQLite drops the offset).
"""

from __future__ import annotations

import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger

SCHEDULE_KIND_ONCE = "once"
SCHEDULE_KIND_CRON = "cron"
SCHEDULE_KINDS = (SCHEDULE_KIND_ONCE, SCHEDULE_KIND_CRON)

# A cron firing more often than this is rejected: every firing starts a full
# agent run, which spends the chat's quota and model budget.
MIN_INTERVAL_SECONDS = 300


class ScheduleError(ValueError):
    """The schedule spec cannot be used; the message is shown to the agent."""


def parse_timezone(name: str) -> ZoneInfo:
    """Return the ZoneInfo for an IANA timezone name."""
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ScheduleError(
            f"未知时区: {name!r}. Use an IANA name like 'Asia/Shanghai' or 'UTC'."
        ) from e


def parse_once_datetime(value: str, timezone: ZoneInfo) -> datetime.datetime:
    """Parse a one-time run_at; a naive datetime means the task's timezone."""
    try:
        parsed = datetime.datetime.fromisoformat(value.strip())
    except ValueError as e:
        raise ScheduleError(
            f"Invalid ISO 8601 datetime: {value!r}. "
            "Example: '2026-12-18T08:00:00+08:00'."
        ) from e
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return parsed


def build_cron_trigger(value: str, timezone: ZoneInfo) -> CronTrigger:
    """Parse a 5-field crontab expression into a CronTrigger in timezone."""
    expr = " ".join(value.split())
    if len(expr.split()) != 5:
        raise ScheduleError(
            f"Invalid cron expression: {value!r}. It must have 5 fields: "
            "minute hour day-of-month month day-of-week, e.g. '0 8 * * *'."
        )
    try:
        return CronTrigger.from_crontab(expr, timezone=timezone)
    except ValueError as e:
        raise ScheduleError(f"Invalid cron expression {value!r}: {e}") from e


# APScheduler's CronTrigger treats `now` itself as a fire time when it lands
# exactly on one, so every lookup starts a hair after it: a schedule that is
# first computed or advanced on its own fire minute must not fire twice.
_STRICTLY_AFTER = datetime.timedelta(microseconds=1)


def compute_first_run(
    kind: str,
    value: str,
    timezone_name: str,
    *,
    now: datetime.datetime,
) -> datetime.datetime:
    """First fire time strictly after `now`, as an aware UTC datetime.

    Raises ScheduleError when the spec is unusable (bad timezone, bad
    datetime/cron, a one-time run in the past, or a cron firing too often).
    """
    tz = parse_timezone(timezone_name)
    if kind == SCHEDULE_KIND_ONCE:
        run_at = parse_once_datetime(value, tz)
        if run_at <= now:
            raise ScheduleError(
                "schedule_value must be in the future (ISO 8601 datetime, "
                "e.g. '2026-12-18T08:00:00+08:00')."
            )
        return run_at.astimezone(datetime.UTC)
    if kind == SCHEDULE_KIND_CRON:
        trigger = build_cron_trigger(value, tz)
        now_local = now.astimezone(tz) + _STRICTLY_AFTER
        next_fire = trigger.get_next_fire_time(None, now_local)
        if next_fire is None:
            raise ScheduleError(f"Cron expression {value!r} never fires.")
        following_fire = trigger.get_next_fire_time(next_fire, next_fire)
        if (
            following_fire is not None
            and (following_fire - next_fire).total_seconds() < MIN_INTERVAL_SECONDS
        ):
            raise ScheduleError(
                f"This cron expression fires more often than every "
                f"{MIN_INTERVAL_SECONDS // 60} minutes, which is too frequent."
            )
        return next_fire.astimezone(datetime.UTC)
    raise ScheduleError(f"Unknown schedule_kind: {kind!r}")


def compute_next_run_after(
    kind: str,
    value: str,
    timezone_name: str,
    *,
    after: datetime.datetime,
    now: datetime.datetime | None = None,
) -> datetime.datetime | None:
    """Next fire time after `after` as aware UTC, or None for one-time tasks.

    ``now`` is only used to reject a spec that no longer fires; by default it
    is `after`.
    """
    if kind == SCHEDULE_KIND_ONCE:
        return None
    if kind != SCHEDULE_KIND_CRON:
        raise ScheduleError(f"Unknown schedule_kind: {kind!r}")
    tz = parse_timezone(timezone_name)
    trigger = build_cron_trigger(value, tz)
    next_fire = trigger.get_next_fire_time(None, after.astimezone(tz) + _STRICTLY_AFTER)
    if next_fire is None:
        raise ScheduleError(f"Cron expression {value!r} never fires.")
    return next_fire.astimezone(datetime.UTC)


def format_local(
    dt: datetime.datetime, timezone_name: str, fmt: str = "%Y-%m-%d %H:%M"
) -> str:
    """Format an aware/UTC-naive datetime in the task's timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    try:
        tz = parse_timezone(timezone_name)
    except ScheduleError:
        return dt.astimezone(datetime.UTC).strftime(fmt) + " UTC"
    return dt.astimezone(tz).strftime(fmt)


def describe_schedule(kind: str, value: str, timezone_name: str) -> str:
    """One-line human readable schedule for tool output."""
    if kind == SCHEDULE_KIND_ONCE:
        try:
            tz = parse_timezone(timezone_name)
            run_at = parse_once_datetime(value, tz)
            return f"one-time {run_at.astimezone(tz).strftime('%Y-%m-%d %H:%M')} ({timezone_name})"
        except ScheduleError:
            return f"one-time {value} ({timezone_name})"
    return f"cron `{value}` ({timezone_name})"
