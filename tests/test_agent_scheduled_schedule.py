from datetime import UTC, datetime

import pytest

from kmua.plugins.agent.schedule import (
    SCHEDULE_KIND_CRON,
    SCHEDULE_KIND_ONCE,
    ScheduleError,
    compute_first_run,
    compute_next_run_after,
    describe_schedule,
    format_local,
)

# 14:00 in Asia/Shanghai
NOW = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)


def test_once_with_offset() -> None:
    run_at = compute_first_run(
        SCHEDULE_KIND_ONCE, "2026-12-18T08:00:00+08:00", "Asia/Shanghai", now=NOW
    )
    assert run_at == datetime(2026, 12, 18, 0, 0, tzinfo=UTC)


def test_once_naive_uses_task_timezone() -> None:
    run_at = compute_first_run(
        SCHEDULE_KIND_ONCE, "2026-12-18T08:00:00", "Asia/Shanghai", now=NOW
    )
    assert run_at == datetime(2026, 12, 18, 0, 0, tzinfo=UTC)


def test_once_in_past_is_rejected() -> None:
    with pytest.raises(ScheduleError):
        compute_first_run(
            SCHEDULE_KIND_ONCE, "2026-12-17T13:59:00", "Asia/Shanghai", now=NOW
        )


def test_once_bad_datetime_is_rejected() -> None:
    with pytest.raises(ScheduleError):
        compute_first_run(SCHEDULE_KIND_ONCE, "tomorrow 8am", "Asia/Shanghai", now=NOW)


def test_cron_daily() -> None:
    nxt = compute_first_run(SCHEDULE_KIND_CRON, "0 8 * * *", "Asia/Shanghai", now=NOW)
    assert nxt == datetime(2026, 12, 18, 0, 0, tzinfo=UTC)


def test_cron_weekdays() -> None:
    # 2026-12-17 is a Thursday; next weekday 09:30 Shanghai is Friday the 18th.
    nxt = compute_first_run(
        SCHEDULE_KIND_CRON, "30 9 * * 1-5", "Asia/Shanghai", now=NOW
    )
    assert nxt == datetime(2026, 12, 18, 1, 30, tzinfo=UTC)


def test_cron_too_frequent_is_rejected() -> None:
    with pytest.raises(ScheduleError):
        compute_first_run(SCHEDULE_KIND_CRON, "* * * * *", "Asia/Shanghai", now=NOW)
    with pytest.raises(ScheduleError):
        compute_first_run(SCHEDULE_KIND_CRON, "*/3 * * * *", "Asia/Shanghai", now=NOW)


def test_cron_every_ten_minutes_is_allowed() -> None:
    nxt = compute_first_run(
        SCHEDULE_KIND_CRON, "*/10 * * * *", "Asia/Shanghai", now=NOW
    )
    assert nxt == datetime(2026, 12, 17, 6, 10, tzinfo=UTC)


def test_cron_bad_expression_is_rejected() -> None:
    with pytest.raises(ScheduleError):
        compute_first_run(SCHEDULE_KIND_CRON, "0 8 * *", "Asia/Shanghai", now=NOW)


def test_unknown_timezone_is_rejected() -> None:
    with pytest.raises(ScheduleError):
        compute_first_run(
            SCHEDULE_KIND_ONCE, "2026-12-18T08:00", "Mars/Olympus", now=NOW
        )


def test_next_run_after_advances_past_the_fired_time() -> None:
    after = datetime(2026, 12, 18, 0, 0, 5, tzinfo=UTC)
    nxt = compute_next_run_after(
        SCHEDULE_KIND_CRON, "0 8 * * *", "Asia/Shanghai", after=after
    )
    assert nxt == datetime(2026, 12, 19, 0, 0, tzinfo=UTC)


def test_next_run_after_once_is_none() -> None:
    assert (
        compute_next_run_after(
            SCHEDULE_KIND_ONCE, "2026-12-18T08:00:00+08:00", "Asia/Shanghai", after=NOW
        )
        is None
    )


def test_format_local_handles_naive_utc() -> None:
    naive = datetime(2026, 12, 18, 0, 0)
    assert format_local(naive, "Asia/Shanghai") == "2026-12-18 08:00"


def test_describe_schedule() -> None:
    assert "cron" in describe_schedule(SCHEDULE_KIND_CRON, "0 8 * * *", "Asia/Shanghai")
    assert "2026-12-18 08:00" in describe_schedule(
        SCHEDULE_KIND_ONCE, "2026-12-18T08:00:00", "Asia/Shanghai"
    )
