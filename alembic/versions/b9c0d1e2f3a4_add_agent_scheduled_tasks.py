"""add_agent_scheduled_tasks

Revision ID: b9c0d1e2f3a4
Revises: a8c9d0e1f2a3
Create Date: 2026-12-17 00:00:00.000000

Agent scheduled tasks: a chat can keep one-time or recurring prompts that a
background tick runs through the agent when due. Rows live in their own table;
`next_run_at` is UTC and NULL when nothing is pending.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b9c0d1e2f3a4"
down_revision: str | None = "a8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("agent_scheduled_tasks"):
        op.create_table(
            "agent_scheduled_tasks",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("creator_id", sa.BigInteger(), nullable=False),
            sa.Column("title", sa.String(length=128), nullable=True),
            sa.Column("prompt", sa.Text(), nullable=False),
            sa.Column("schedule_kind", sa.String(length=16), nullable=False),
            sa.Column("schedule_value", sa.String(length=256), nullable=False),
            sa.Column("timezone", sa.String(length=64), nullable=False),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
            sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_status", sa.String(length=32), nullable=True),
            sa.Column("last_error", sa.String(length=512), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_agent_scheduled_tasks_id"),
            "agent_scheduled_tasks",
            ["id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_agent_scheduled_tasks_chat_id"),
            "agent_scheduled_tasks",
            ["chat_id"],
            unique=False,
        )
        op.create_index(
            "ix_agent_scheduled_tasks_due",
            "agent_scheduled_tasks",
            ["enabled", "next_run_at"],
            unique=False,
        )


def downgrade() -> None:
    """Downgrade schema."""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("agent_scheduled_tasks"):
        return
    op.drop_index("ix_agent_scheduled_tasks_due", table_name="agent_scheduled_tasks")
    op.drop_index(
        op.f("ix_agent_scheduled_tasks_chat_id"), table_name="agent_scheduled_tasks"
    )
    op.drop_index(
        op.f("ix_agent_scheduled_tasks_id"), table_name="agent_scheduled_tasks"
    )
    op.drop_table("agent_scheduled_tasks")
