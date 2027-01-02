"""add_agent_companion_states

Revision ID: a2b3c4d5e6f7
Revises: f1a2b3c4d5e6
Create Date: 2027-01-02 10:30:00.000000

Add ``agent_companion_states`` table storing per-user proactive companion DM
preferences, adaptive anti-spam pacing state, topic dedup history, and reply
rate telemetry.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a2b3c4d5e6f7"
down_revision: str | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_index_names(insp: sa.Inspector, table_name: str) -> set[str]:
    if not insp.has_table(table_name):
        return set()
    return {idx["name"] for idx in insp.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    """Create agent_companion_states table and indexes."""
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("agent_companion_states"):
        op.create_table(
            "agent_companion_states",
            sa.Column(
                "user_id",
                sa.BigInteger(),
                sa.ForeignKey("user_data.id", ondelete="CASCADE"),
                primary_key=True,
                nullable=False,
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "group_observe_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column("muted_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("max_per_day", sa.Integer(), nullable=True),
            sa.Column("min_interval_hours", sa.Float(), nullable=True),
            sa.Column("style_note", sa.String(length=500), nullable=True),
            sa.Column(
                "consecutive_ignored",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "dormant",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "unreachable",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("daily_bucket", sa.String(length=16), nullable=True),
            sa.Column(
                "daily_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_sent_track", sa.String(length=24), nullable=True),
            sa.Column("last_sent_hook", sa.String(length=300), nullable=True),
            sa.Column("pending_reply_since", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "recent_hooks",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
            sa.Column(
                "total_sent",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "total_replied",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )

    existing_indexes = _existing_index_names(insp, "agent_companion_states")
    if "ix_agent_companion_states_daily_bucket" not in existing_indexes:
        op.create_index(
            "ix_agent_companion_states_daily_bucket",
            "agent_companion_states",
            ["daily_bucket"],
        )


def downgrade() -> None:
    """Drop agent_companion_states table."""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("agent_companion_states"):
        op.drop_table("agent_companion_states")
