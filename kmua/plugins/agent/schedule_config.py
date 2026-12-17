"""Typed configuration reader for Agent scheduled tasks.

Reads `agent_schedules_*` / `agent_schedule_*` keys from kmua's Dynaconf
settings (settings.toml + environment variables) so scheduled-task limits can
be configured and hot-reloaded via `/reload` without coupling to `_AppConfig`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kmua import config as kmua_config


def _raw(key: str, default: Any) -> Any:
    app_cfg = kmua_config.app_config
    if hasattr(app_cfg, key):
        return getattr(app_cfg, key)
    settings_obj = getattr(kmua_config, "_settings", None)
    if settings_obj is not None and settings_obj.exists(key):
        val = settings_obj.get(key)
        if val is not None:
            return val
    return default


@dataclass(frozen=True)
class ScheduleConfig:
    enabled: bool
    allow_groups: bool
    allow_group_messages: bool
    max_per_user: int
    min_interval_minutes: int
    concurrency: int
    timeout: float
    misfire_grace_minutes: int
    max_failures: int
    default_timezone: str


def get_schedule_config() -> ScheduleConfig:
    """Return the current scheduled-task settings."""
    return ScheduleConfig(
        enabled=bool(_raw("agent_schedules_enabled", True)),
        allow_groups=bool(_raw("agent_schedule_allow_groups", False)),
        allow_group_messages=bool(_raw("agent_schedule_allow_group_messages", True)),
        max_per_user=int(_raw("agent_schedule_max_per_user", 10)),
        min_interval_minutes=int(_raw("agent_schedule_min_interval_minutes", 30)),
        concurrency=max(1, int(_raw("agent_schedule_concurrency", 3))),
        timeout=float(_raw("agent_schedule_timeout", 120.0)),
        misfire_grace_minutes=int(_raw("agent_schedule_misfire_grace_minutes", 15)),
        max_failures=max(1, int(_raw("agent_schedule_max_failures", 3))),
        default_timezone=str(_raw("agent_schedule_default_timezone", "Asia/Shanghai")),
    )


__all__ = ["ScheduleConfig", "get_schedule_config"]
