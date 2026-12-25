"""add_payment_and_sponsor_tables

Revision ID: e2f3a4b5c6d7
Revises: d7e8f9a0b1c2
Create Date: 2026-12-25 00:00:00.000000

Add `payment_records`, `payment_orders`, and `payment_sync_cursors` tables
backing automated Afdian + crypto (USDT-TRC20 / USDC-EVM) credit fulfillment
and uncompensated sponsor acknowledgements.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: str | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("payment_records"):
        op.create_table(
            "payment_records",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("provider", sa.String(24), nullable=False),
            sa.Column("external_tx_id", sa.String(160), nullable=False),
            sa.Column("chain", sa.String(24), nullable=True),
            sa.Column("purpose", sa.String(16), nullable=False),
            sa.Column("status", sa.String(24), nullable=False),
            sa.Column("currency", sa.String(16), nullable=False),
            sa.Column("amount", sa.String(32), nullable=False),
            sa.Column(
                "credits_granted",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("target_scope", sa.String(8), nullable=True),
            sa.Column("target_id", sa.BigInteger(), nullable=True),
            sa.Column("payer_user_id", sa.BigInteger(), nullable=True),
            sa.Column("source_id", sa.String(128), nullable=True),
            sa.Column("donor_name", sa.String(128), nullable=True),
            sa.Column("donor_note", sa.String(256), nullable=True),
            sa.Column("tx_url", sa.String(256), nullable=True),
            sa.Column("thanks_message_id", sa.BigInteger(), nullable=True),
            sa.Column(
                "praise_sent",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column("raw_meta", sa.JSON(), nullable=True),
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
            sa.UniqueConstraint(
                "provider", "external_tx_id", name="uq_payment_records_provider_tx"
            ),
        )
        op.create_index(
            "ix_payment_records_status_created",
            "payment_records",
            ["status", "created_at"],
        )
        op.create_index(
            "ix_payment_records_source_created",
            "payment_records",
            ["provider", "source_id", "created_at"],
        )

    if not insp.has_table("payment_orders"):
        op.create_table(
            "payment_orders",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("order_no", sa.String(32), nullable=False, unique=True),
            sa.Column("purpose", sa.String(16), nullable=False),
            sa.Column("provider", sa.String(24), nullable=False),
            sa.Column("chain", sa.String(24), nullable=True),
            sa.Column("plan_id", sa.String(32), nullable=True),
            sa.Column(
                "credits",
                sa.BigInteger(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("target_scope", sa.String(8), nullable=False),
            sa.Column("target_id", sa.BigInteger(), nullable=False),
            sa.Column("payer_user_id", sa.BigInteger(), nullable=False),
            sa.Column("currency", sa.String(16), nullable=False),
            sa.Column("expected_amount", sa.String(32), nullable=False),
            sa.Column("pay_address", sa.String(128), nullable=True),
            sa.Column("donor_name", sa.String(128), nullable=True),
            sa.Column("donor_note", sa.String(256), nullable=True),
            sa.Column(
                "anonymous",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column(
                "status",
                sa.String(16),
                nullable=False,
                server_default=sa.text("'pending'"),
            ),
            sa.Column(
                "payment_record_id",
                sa.Integer(),
                sa.ForeignKey("payment_records.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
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
        op.create_index(
            "ix_payment_orders_crypto_match",
            "payment_orders",
            ["status", "provider", "chain", "expected_amount"],
        )
        op.create_index(
            "ix_payment_orders_payer_created",
            "payment_orders",
            ["payer_user_id", "created_at"],
        )

    if not insp.has_table("payment_sync_cursors"):
        op.create_table(
            "payment_sync_cursors",
            sa.Column("cursor_key", sa.String(64), primary_key=True),
            sa.Column("cursor_value", sa.String(128), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for table in ("payment_orders", "payment_records", "payment_sync_cursors"):
        if insp.has_table(table):
            op.drop_table(table)
