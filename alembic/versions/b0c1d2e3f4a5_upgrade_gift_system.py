"""upgrade_gift_system

Revision ID: b0c1d2e3f4a5
Revises: a9b0c1d2e3f4
Create Date: 2026-12-21 00:00:00.000000

Add `source`, `from_user_id`, and `sent_at` columns to `gifts` to support
crafting/hybridization provenance, user-to-user gifting, and gift-use timestamps.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b0c1d2e3f4a5"
down_revision: str | None = "a9b0c1d2e3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("gifts"):
        return

    existing_cols = {c["name"] for c in insp.get_columns("gifts")}
    if "source" not in existing_cols:
        op.add_column(
            "gifts",
            sa.Column(
                "source",
                sa.String(length=24),
                nullable=False,
                server_default=sa.text("'shop'"),
            ),
        )
    if "from_user_id" not in existing_cols:
        op.add_column(
            "gifts",
            sa.Column("from_user_id", sa.BigInteger(), nullable=True),
        )
    if "sent_at" not in existing_cols:
        op.add_column(
            "gifts",
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        )

    existing_indexes = {
        idx["name"] for idx in insp.get_indexes("gifts") if idx.get("name")
    }
    if "ix_gifts_from_user_id" not in existing_indexes:
        op.create_index(
            "ix_gifts_from_user_id",
            "gifts",
            ["from_user_id"],
            unique=False,
        )

    # Backfill sent_at for pre-existing sent gifts so PostgreSQL `ORDER BY sent_at DESC`
    # does not rank legacy NULL rows ahead of newly sent gifts.
    op.execute(
        sa.text(
            "UPDATE gifts SET sent_at = created_at "
            "WHERE sent_to_bot = TRUE AND sent_at IS NULL"
        )
    )

    # Clear derived affection_histogram so startup rebuilds it with the fixed
    # monotonic buckets (0 isolated in bucket 0, symmetric negative buckets).
    if insp.has_table("affection_histogram"):
        op.execute(sa.text("DELETE FROM affection_histogram"))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("gifts"):
        return

    existing_indexes = {
        idx["name"] for idx in insp.get_indexes("gifts") if idx.get("name")
    }
    if "ix_gifts_from_user_id" in existing_indexes:
        op.drop_index("ix_gifts_from_user_id", table_name="gifts")

    existing_cols = {c["name"] for c in insp.get_columns("gifts")}
    with op.batch_alter_table("gifts") as batch_op:
        for col in ("sent_at", "from_user_id", "source"):
            if col in existing_cols:
                batch_op.drop_column(col)

    # Also clear re-bucketed affection_histogram on downgrade so rolled-back code
    # rebuilds with the previous bucketing scheme instead of reading mismatched buckets.
    if insp.has_table("affection_histogram"):
        op.execute(sa.text("DELETE FROM affection_histogram"))
