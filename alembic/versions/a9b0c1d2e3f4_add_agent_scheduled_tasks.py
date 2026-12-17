"""add_agent_scheduled_tasks

Revision ID: a9b0c1d2e3f4
Revises: f7b8c9d0e1f2
Create Date: 2026-12-17 00:00:00.000000

Add the `agent_scheduled_tasks` table backing Agent-driven scheduled actions
(one-shot and recurring cron prompts executed by the background scheduler).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a9b0c1d2e3f4"
down_revision: str | None = "f7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the agent_scheduled_tasks table and its query indexes."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = sa.inspect(bind)

    if not insp.has_table("agent_scheduled_tasks"):
        op.create_table(
            "agent_scheduled_tasks",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("thread_id", sa.BigInteger(), nullable=True),
            sa.Column(
                "is_group",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column(
                "mode",
                sa.String(length=16),
                nullable=False,
                server_default=sa.text("'agent'"),
            ),
            sa.Column("title", sa.String(length=128), nullable=False),
            sa.Column("prompt", sa.Text(), nullable=False),
            sa.Column("schedule_type", sa.String(length=16), nullable=False),
            sa.Column("cron_expr", sa.String(length=128), nullable=True),
            sa.Column(
                "timezone",
                sa.String(length=64),
                nullable=False,
                server_default=sa.text("'Asia/Shanghai'"),
            ),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default=sa.text("'active'"),
            ),
            sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "run_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("max_runs", sa.Integer(), nullable=True),
            sa.Column(
                "fail_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("last_error", sa.Text(), nullable=True),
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
            sa.PrimaryKeyConstraint("id"),
        )

    existing = {
        idx["name"]
        for idx in insp.get_indexes("agent_scheduled_tasks")
        if idx.get("name")
    }
    if "ix_agent_scheduled_tasks_user_chat" not in existing:
        op.create_index(
            "ix_agent_scheduled_tasks_user_chat",
            "agent_scheduled_tasks",
            ["user_id", "chat_id"],
            unique=False,
        )

    if "ix_agent_scheduled_tasks_due_active" not in existing:
        kwargs: dict[str, object] = {}
        if dialect == "postgresql":
            kwargs["postgresql_where"] = sa.text("status = 'active'")
        elif dialect == "sqlite":
            kwargs["sqlite_where"] = sa.text("status = 'active'")
        op.create_index(
            "ix_agent_scheduled_tasks_due_active",
            "agent_scheduled_tasks",
            ["next_run_at"],
            unique=False,
            **kwargs,
        )


def downgrade() -> None:
    """Drop the agent_scheduled_tasks table and its indexes."""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("agent_scheduled_tasks"):
        return
    existing = {
        idx["name"]
        for idx in insp.get_indexes("agent_scheduled_tasks")
        if idx.get("name")
    }
    for name in (
        "ix_agent_scheduled_tasks_due_active",
        "ix_agent_scheduled_tasks_user_chat",
    ):
        if name in existing:
            op.drop_index(name, table_name="agent_scheduled_tasks")
    op.drop_table("agent_scheduled_tasks")
