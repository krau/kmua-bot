"""add_scheduled_task_last_output

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-12-28 00:00:00.000000

Add `last_output` and `last_output_at` columns to `agent_scheduled_tasks` so
recurring scheduled tasks retain continuity across runs without polluting the
creator's personal conversation history.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e8f9a0b1c2d3"
down_revision: str | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("agent_scheduled_tasks"):
        return
    cols = {c["name"] for c in insp.get_columns("agent_scheduled_tasks")}
    if "last_output" not in cols:
        op.add_column(
            "agent_scheduled_tasks",
            sa.Column("last_output", sa.Text(), nullable=True),
        )
    if "last_output_at" not in cols:
        op.add_column(
            "agent_scheduled_tasks",
            sa.Column("last_output_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("agent_scheduled_tasks"):
        return
    cols = {c["name"] for c in insp.get_columns("agent_scheduled_tasks")}
    with op.batch_alter_table("agent_scheduled_tasks") as batch_op:
        if "last_output_at" in cols:
            batch_op.drop_column("last_output_at")
        if "last_output" in cols:
            batch_op.drop_column("last_output")
