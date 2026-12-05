"""perf_indexes_and_cleanup

Revision ID: f7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-05 00:00:00.000000

Drop redundant primary-key / prefix-duplicate indexes and replace sparse
full-table indexes with compact partial and composite indexes driven by
production table profiles (2.6M users, 2.7M chat associations, 138k quotes).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f7b8c9d0e1f2"
down_revision: str | None = "f6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Redundant indexes that duplicate a table's PRIMARY KEY or its leading prefix.
# Both legacy production names and SQLAlchemy default names are listed; only
# indexes that actually exist on the target database are dropped.
_REDUNDANT_INDEXES: tuple[tuple[str, str], ...] = (
    ("user_data", "user_data_id_idx"),
    ("user_data", "ix_user_data_id"),
    ("user_chat_association", "user_chat_association_user_id_idx"),
    ("user_chat_association", "ix_user_chat_association_user_id"),
    ("chat_data", "chat_data_id_idx"),
    ("chat_data", "ix_chat_data_id"),
    ("agent_run_events", "ix_agent_run_events_id"),
    ("agent_runs", "ix_agent_runs_id"),
    ("bottles", "ix_bottles_id"),
    ("bottle_replies", "ix_bottle_replies_id"),
    ("gifts", "ix_gifts_id"),
    ("agent_credit_ledger", "ix_agent_credit_ledger_id"),
    ("agent_persistent_files", "ix_agent_persistent_files_id"),
    ("chat_policy", "ix_chat_policy_chat_id"),
    ("affection_histogram", "ix_affection_histogram_bucket"),
    ("rss_feeds", "ix_rss_feeds_id"),
    ("rss_subscriptions", "ix_rss_subscriptions_id"),
    ("verification_sessions", "ix_verification_sessions_id"),
)

# Sparse full-table indexes replaced by partial indexes on PostgreSQL / SQLite.
_SPARSE_INDEXES_TO_REPLACE: tuple[tuple[str, str], ...] = (
    ("user_chat_association", "user_chat_association_waifu_id_idx"),
    ("user_chat_association", "ix_user_chat_association_waifu_id"),
    ("user_data", "user_data_married_waifu_id_idx"),
    ("user_data", "ix_user_data_married_waifu_id"),
)

# (index_name, table_name, columns)
_COMPOSITE_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_chat_data_created_at", "chat_data", ["created_at"]),
    ("ix_quotes_chat_created", "quotes", ["chat_id", "created_at"]),
    ("ix_quotes_user_created", "quotes", ["user_id", "created_at"]),
    (
        "ix_agent_credit_ledger_usage_day",
        "agent_credit_ledger",
        ["scope", "scope_id", "reason", "created_at"],
    ),
    ("ix_agent_runs_session_started", "agent_runs", ["session_id", "started_at"]),
    ("ix_rss_subscriptions_paused_feed", "rss_subscriptions", ["paused", "feed_id"]),
)

# (index_name, table_name, columns, pg_where, sqlite_where)
_PARTIAL_INDEXES: tuple[tuple[str, str, list[str], str, str], ...] = (
    (
        "ix_uca_chat_waifu_partial",
        "user_chat_association",
        ["chat_id", "waifu_id"],
        "waifu_id IS NOT NULL",
        "waifu_id IS NOT NULL",
    ),
    (
        "ix_uca_chat_bot_admin_partial",
        "user_chat_association",
        ["chat_id", "user_id"],
        "is_bot_admin IS TRUE",
        "is_bot_admin = 1",
    ),
    (
        "ix_user_data_married_waifu_partial",
        "user_data",
        ["married_waifu_id"],
        "married_waifu_id IS NOT NULL",
        "married_waifu_id IS NOT NULL",
    ),
    (
        "ix_user_data_is_bot_partial",
        "user_data",
        ["id"],
        "is_bot IS TRUE",
        "is_bot = 1",
    ),
    (
        "ix_user_data_is_married_partial",
        "user_data",
        ["id"],
        "is_married IS TRUE",
        "is_married = 1",
    ),
    (
        "ix_user_data_is_global_admin_partial",
        "user_data",
        ["id"],
        "is_bot_global_admin IS TRUE",
        "is_bot_global_admin = 1",
    ),
    (
        "ix_user_data_not_real_user_partial",
        "user_data",
        ["id"],
        "is_real_user IS FALSE",
        "is_real_user = 0",
    ),
)


def _existing_index_names(insp: sa.Inspector, table_name: str) -> set[str]:
    if not insp.has_table(table_name):
        return set()
    return {idx["name"] for idx in insp.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    """Upgrade schema with production-driven indexes and drop redundant ones."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = sa.inspect(bind)
    supports_partial = dialect in ("postgresql", "sqlite")

    for table_name, index_name in _REDUNDANT_INDEXES:
        if index_name in _existing_index_names(insp, table_name):
            op.drop_index(index_name, table_name=table_name)

    if supports_partial:
        for table_name, index_name in _SPARSE_INDEXES_TO_REPLACE:
            if index_name in _existing_index_names(insp, table_name):
                op.drop_index(index_name, table_name=table_name)

        for index_name, table_name, columns, pg_where, sqlite_where in _PARTIAL_INDEXES:
            if not insp.has_table(table_name):
                continue
            if index_name in _existing_index_names(insp, table_name):
                continue
            kwargs: dict[str, object] = {}
            if dialect == "postgresql":
                kwargs["postgresql_where"] = sa.text(pg_where)
            else:
                kwargs["sqlite_where"] = sa.text(sqlite_where)
            op.create_index(index_name, table_name, columns, unique=False, **kwargs)

    for index_name, table_name, columns in _COMPOSITE_INDEXES:
        if not insp.has_table(table_name):
            continue
        if index_name in _existing_index_names(insp, table_name):
            continue
        op.create_index(index_name, table_name, columns, unique=False)

    # Single-column ix_agent_runs_session_id is now covered by ix_agent_runs_session_started.
    if "ix_agent_runs_session_id" in _existing_index_names(insp, "agent_runs"):
        op.drop_index("ix_agent_runs_session_id", table_name="agent_runs")


def downgrade() -> None:
    """Revert index optimizations."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = sa.inspect(bind)
    supports_partial = dialect in ("postgresql", "sqlite")

    if insp.has_table("agent_runs") and "ix_agent_runs_session_id" not in _existing_index_names(
        insp, "agent_runs"
    ):
        op.create_index("ix_agent_runs_session_id", "agent_runs", ["session_id"], unique=False)

    for index_name, table_name, _ in _COMPOSITE_INDEXES:
        if index_name in _existing_index_names(insp, table_name):
            op.drop_index(index_name, table_name=table_name)

    if supports_partial:
        for index_name, table_name, _, _, _ in _PARTIAL_INDEXES:
            if index_name in _existing_index_names(insp, table_name):
                op.drop_index(index_name, table_name=table_name)

        if insp.has_table("user_chat_association") and "ix_user_chat_association_waifu_id" not in _existing_index_names(
            insp, "user_chat_association"
        ):
            op.create_index(
                "ix_user_chat_association_waifu_id",
                "user_chat_association",
                ["waifu_id"],
                unique=False,
            )
        if insp.has_table("user_data") and "ix_user_data_married_waifu_id" not in _existing_index_names(
            insp, "user_data"
        ):
            op.create_index(
                "ix_user_data_married_waifu_id",
                "user_data",
                ["married_waifu_id"],
                unique=False,
            )
