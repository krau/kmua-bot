"""add_user_memory_items

Revision ID: f1a2b3c4d5e6
Revises: e8f9a0b1c2d3
Create Date: 2026-12-29 23:05:00.000000

Add ``user_memory_items`` table for personal agent long-term episodic, factual,
preference, and project memories with private/shared visibility isolation,
temporal superseding, pgvector HNSW search (PostgreSQL), and Ebbinghaus decay.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from kmua.config import app_config

revision: str = "f1a2b3c4d5e6"
down_revision: str | None = "e8f9a0b1c2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


class _PgVectorType(sa.types.UserDefinedType):
    cache_ok = True

    def __init__(self, dims: int = 1024) -> None:
        self.dims = dims

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dims})"


def _existing_index_names(insp: sa.Inspector, table_name: str) -> set[str]:
    if not insp.has_table(table_name):
        return set()
    return {idx["name"] for idx in insp.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    """Create user_memory_items table and indexes."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = sa.inspect(bind)
    dims = max(
        1,
        int(getattr(app_config, "agent_group_memory_embed_dimensions", 1024) or 1024),
    )

    if dialect == "postgresql":
        installed = bind.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
        ).scalar()
        if not installed:
            try:
                with bind.begin_nested():
                    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
            except Exception:
                # Skip gracefully on PostgreSQL instances without pgvector so
                # deployments without vector memory still upgrade cleanly.
                return

    if not insp.has_table("user_memory_items"):
        embedding_type: sa.types.TypeEngine[Any] = (
            _PgVectorType(dims) if dialect == "postgresql" else sa.LargeBinary()
        )
        op.create_table(
            "user_memory_items",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column(
                "kind",
                sa.String(16),
                nullable=False,
                server_default=sa.text("'episode'"),
            ),
            sa.Column(
                "visibility",
                sa.String(16),
                nullable=False,
                server_default=sa.text("'private'"),
            ),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(32), nullable=True),
            sa.Column("embedding", embedding_type, nullable=False),
            sa.Column("happened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_chat_id", sa.BigInteger(), nullable=True),
            sa.Column("superseded_by", sa.BigInteger(), nullable=True),
            sa.Column(
                "memory_type",
                sa.String(16),
                nullable=False,
                server_default=sa.text("'short_term'"),
            ),
            sa.Column(
                "importance_score",
                sa.Float(),
                nullable=False,
                server_default=sa.text("0.5"),
            ),
            sa.Column(
                "decay_rate",
                sa.Float(),
                nullable=False,
                server_default=sa.text("10.5"),
            ),
            sa.Column(
                "access_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "review_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column("last_reviewed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("next_review_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "should_forget",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
            sa.Column("metadata", sa.JSON(), nullable=True),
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

    existing = _existing_index_names(insp, "user_memory_items")
    if "ix_user_memory_items_user_active" not in existing:
        if dialect == "postgresql":
            op.create_index(
                "ix_user_memory_items_user_active",
                "user_memory_items",
                ["user_id", "visibility", "kind"],
                unique=False,
                postgresql_where=sa.text(
                    "should_forget IS FALSE AND superseded_by IS NULL"
                ),
            )
        elif dialect == "sqlite":
            op.create_index(
                "ix_user_memory_items_user_active",
                "user_memory_items",
                ["user_id", "visibility", "kind"],
                unique=False,
                sqlite_where=sa.text("should_forget = 0 AND superseded_by IS NULL"),
            )
        else:
            op.create_index(
                "ix_user_memory_items_user_active",
                "user_memory_items",
                ["user_id", "visibility", "kind", "should_forget"],
                unique=False,
            )

    if "ix_user_memory_items_user_id" not in existing:
        op.create_index(
            "ix_user_memory_items_user_id",
            "user_memory_items",
            ["user_id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop user_memory_items table."""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("user_memory_items"):
        op.drop_table("user_memory_items")
