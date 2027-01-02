"""Redaction for the runtime configuration snapshot.

The developer panel shows what the bot is actually running with, which means
walking a config object that also holds the bot token, database DSN and every
provider API key.

This module is an allowlist, not a denylist: a field is exposed only if it is
named here. Adding a new secret to `_AppConfig` therefore cannot leak by
default - the failure mode of forgetting to update this file is a missing row in
the panel, not a published credential.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from kmua.config import app_config

_REDACTED = "***"
_NOT_SET = None

# Fields safe to show verbatim, grouped the way the panel renders them.
_PUBLIC_FIELDS: dict[str, tuple[str, ...]] = {
    "base": (
        "session_name",
        "api_id",
        "lang",
        "nickname",
        "log_level",
        "log_retention_days",
        "automigrate",
        "debug",
        "use_ipv6",
        "pg_pgroonga",
    ),
    "webapp": (
        "webapp",
        "webapp_host",
        "webapp_port",
        "webapp_url",
        "webapp_short_name",
        "webapp_menu_button",
        "webapp_jwt_ttl",
        "webapp_initdata_ttl",
        "webapp_allow_origins",
        "webapp_static_dir",
        "webapp_admin_edit_user",
    ),
    "monitoring": (
        "loop_monitor_enabled",
        "loop_monitor_interval",
        "loop_monitor_threshold",
        "session_health_enabled",
        "session_health_interval",
        "session_health_timeout",
        "session_health_threshold",
        "session_health_cooldown",
        "session_health_stale",
        "session_health_restart_timeout",
    ),
    "agent": (
        "agent",
        "agent_model",
        "agent_model_multimodal",
        "agent_model_small",
        "agent_struct_model",
        "agent_context_window_tokens",
        "agent_context_compress_ratio",
        "agent_compaction_summarize",
        "agent_compaction_summary_instruction",
        "agent_clamp_max_part_tokens",
        "agent_exhausted_warm_compact_min_tokens",
        "agent_cold_history_idle_seconds",
        "agent_cold_history_max_tokens",
        "agent_cache_ttl_adaptive",
        "agent_cold_history_idle_min_seconds",
        "agent_cold_history_idle_max_seconds",
        "agent_multimodal",
        "agent_streaming",
        "agent_rich_output",
        "agent_multimodal_inputs",
        "agent_multimodal_max_items",
        "agent_extra_tools",
        "agent_model_timeout",
        "agent_small_model_timeout",
        "agent_run_timeout",
        "agent_webfetch_timeout",
        "agent_whitelist_mode",
        "agent_group_memory",
        "agent_cross_group_memory",
        "agent_user_long_memory",
        "agent_group_memory_cooldown_seconds",
        "agent_group_memory_max_updates_per_hour",
        "agent_group_memory_idle_min_messages",
        "agent_group_memory_idle_seconds",
        "agent_follow_up",
        "agent_decision_model",
        "agent_followup_decision_model",
        "agent_followup_decision_threshold",
        "agent_decision_timeout",
        "agent_decision_max_retries",
        "agent_decision_fallback_to_small",
        "agent_decision_wake_disambiguation",
        "agent_decision_wake_threshold",
        "agent_decision_memory_gate",
        "agent_decision_memory_threshold",
        "agent_decision_memory_cooldown_bypass_threshold",
        "agent_decision_affection",
        "agent_affection_daily_positive_cap",
        "agent_decision_channel_comment_gate",
        "agent_decision_channel_comment_threshold",
        "agent_decision_channel_poll_threshold",
        "agent_sticker_memory",
        "agent_sticker_memory_sample_rate",
        "agent_sticker_warmup_count",
        "agent_code_awareness",
        "agent_workspace_enabled",
        "agent_workspace_retention_days",
        "agent_shell_enabled",
        "agent_shell_timeout",
        "agent_shell_concurrency",
        "agent_shell_allowed_chats",
        "agent_shell_network_ports",
        "agent_shell_venv_access",
        "agent_shell_path",
        "agent_shell_read_only_exec_paths",
        "agent_shell_read_only_paths",
        "agent_shell_read_write_paths",
        "agent_shell_cpu_seconds",
        "agent_shell_memory_mb",
        "agent_shell_max_processes",
        "agent_shell_max_file_size_mb",
        "agent_shell_max_open_files",
        "agent_shell_output_max_chars",
        "agent_shell_max_stage_files",
        "agent_shell_env_sanitize_markers",
        "agent_shell_shared_state_enabled",
        "agent_shell_shared_state_path",
        "agent_landrun_path",
        "agent_periodic_sticker_interval",
        "agent_periodic_reaction_interval",
        "agent_quota_free_daily_credits",
        "agent_quota_dynamic_user_enabled",
        "agent_quota_chat_free_daily_credits",
        "agent_quota_dynamic_chat_enabled",
        "agent_quota_chat_active_days",
        "agent_quota_chat_min_active_members",
        "agent_quota_chat_active_scale",
        "agent_quota_chat_min_credits",
        "agent_quota_chat_max_credits",
        "agent_quota_chat_system_reserve_ratio",
        "agent_quota_chat_system_reserve_max",
        "agent_quota_chat_per_user_borrow_ratio",
        "agent_quota_cache_read_billing_percent",
        "agent_trace_enabled",
        "agent_trace_retention_days",
        "agent_trace_max_field_chars",
        "agent_proactive_enabled",
        "agent_proactive_allow_groups",
        "agent_proactive_idle_seconds",
        "agent_proactive_idle_min_seconds",
        "agent_proactive_idle_max_seconds",
        "agent_proactive_idle_jitter_ratio",
        "agent_proactive_max_consecutive",
        "agent_proactive_min_remaining_credits",
        "agent_proactive_timeout",
        "agent_companion_enabled",
        "agent_companion_dry_run",
        "agent_companion_whitelist",
        "agent_companion_whitelist_bypass_thresholds",
        "agent_companion_min_affection",
        "agent_companion_active_window_days",
        "agent_companion_min_recent_turns",
        "agent_companion_group_observe",
        "agent_companion_group_debounce_min_seconds",
        "agent_companion_group_debounce_max_seconds",
        "agent_companion_sweep_interval_minutes",
        "agent_companion_default_max_per_day",
        "agent_companion_max_per_day_cap",
        "agent_companion_default_min_interval_hours",
        "agent_companion_recent_chat_cooldown_hours",
        "agent_companion_global_daily_limit",
        "agent_companion_decision_threshold",
        "agent_companion_group_decision_threshold",
        "agent_companion_max_intrusion_risk",
        "agent_companion_timeout",
        "agent_companion_default_active_start_hour",
        "agent_companion_default_active_end_hour",
    ),
    "services": (
        "redis",
        "redis_endpoint",
        "redis_port",
        "redis_db",
        "btts",
        "btts_api_url",
        "manyacg_api_url",
        "manyacg_channel",
        "manyacg_bot",
        "manyacg_setu_cd",
        "manyacg_hybrid_search",
        "aniobjcut",
        "aniobjcut_api_url",
        "infographic",
        "infographic_api_url",
        "avatar_change_enabled",
        "avatar_change_interval",
    ),
    "economy": (
        "cost_user_change_waifu_base",
        "cost_user_change_waifu_pow",
        "cost_throw_bottle_base",
        "cost_throw_bottle_pow",
        "cost_pick_bottle_base",
        "cost_pick_bottle_pow",
        "coin_add_chance_on_message",
        "coin_message_min_text_length",
        "coin_message_cooldown",
        "coin_message_daily_limit",
        "coin_activity_daily_cap",
        "coin_group_min_members",
        "coin_daily_add_interval",
        "coin_daily_add_count",
        "coin_passive_soft_cap",
        "coin_add_on_daily_waifu",
        "coin_add_on_bottle_reply",
        "coin_bottle_reply_daily_limit",
        "coin_bottle_reply_min_text_length",
        "coin_qquiz_reward",
        "coin_qquiz_daily_limit",
        "coin_garden_daily_limit",
        "coin_vote_reward",
        "coin_vote_daily_limit",
        "coin_vote_chat_reward_daily_limit",
        "coin_vote_user_start_daily_limit",
        "coin_vote_max_active_per_chat",
        "coin_vote_min_voters",
        "coin_vote_min_member_age_hours",
        "coin_vote_duration_seconds",
        "coin_quote_min_text_length",
        "coin_quote_msg_cooldown",
        "coin_quote_user_cooldown",
        "coin_quote_author_cooldown",
        "coin_quote_pair_cooldown",
        "coin_quote_daily_limit",
        "coin_slash_user_cooldown",
        "coin_slash_target_cooldown",
        "coin_slash_pair_cooldown",
        "coin_slash_daily_limit",
        "gift_daily_affection_cap",
        "gift_transfer_daily_limit",
        "gift_transfer_bonus_daily_limit",
    ),
}

# Secrets: the panel shows only whether they are configured.
_SECRET_FIELDS: tuple[str, ...] = (
    "token",
    "api_hash",
    "db_url",
    "jobstore_db_url",
    "webapp_jwt_secret",
    "redis_password",
    "btts_api_key",
    "manyacg_api_key",
    "aniobjcut_api_key",
    "infographic_api_key",
    "agent_crawl_api_token",
    "agent_crawl_api_proxy",
    "agent_proxy",
    "outbound_proxy",
)


def _plain(value: Any) -> Any:
    """Coerce a config value into something JSON-serialisable."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _secret_state(value: Any) -> str | None:
    """Describe a secret without revealing it."""
    if value is None or value == "":
        return _NOT_SET
    return _REDACTED


def config_snapshot() -> dict[str, Any]:
    """Build the redacted runtime configuration view."""
    groups: dict[str, dict[str, Any]] = {}
    for group, fields in _PUBLIC_FIELDS.items():
        groups[group] = {
            field: _plain(getattr(app_config, field))
            for field in fields
            if hasattr(app_config, field)
        }

    secrets = {
        field: _secret_state(getattr(app_config, field, None))
        for field in _SECRET_FIELDS
    }

    # Providers: names and endpoints are useful for debugging, keys never are.
    providers = {
        name: {
            "url": provider.url,
            "type": provider.type,
            "api_type": provider.api_type,
            "decision_protocol": provider.decision_protocol,
            "key": _secret_state(provider.key),
            "proxy": _secret_state(getattr(provider, "proxy", None)),
        }
        for name, provider in app_config.agent_providers.items()
    }

    return {
        "groups": groups,
        "secrets": secrets,
        "agent_providers": providers,
        "owners_count": len(app_config.owners),
    }
