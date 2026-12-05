"""add_group_memories

Revision ID: a8c9d0e1f2a3
Revises: f7b8c9d0e1f2
Create Date: 2026-12-05 00:00:00.000000

Merge group long-term memory into the main kmua database as ``group_memories``
so the bot uses a single database and connection pool with native indexed
``chat_id``, pgvector HNSW search (on PostgreSQL), and Ebbinghaus decay fields.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from kmua.config import app_config

revision: str = "a8c9d0e1f2a3"
down_revision: str | None = "f7b8c9d0e1f2"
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
    """Create group_memories table and indexes."""
    bind = op.get_bind()
    dialect = bind.dialect.name
    insp = sa.inspect(bind)
    dims = max(1, int(getattr(app_config, "agent_group_memory_embed_dimensions", 1024) or 1024))

    if dialect == "postgresql":
        installed = bind.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
        ).scalar()
        if not installed:
            try:
                with bind.begin_nested():
                    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
            except Exception:
                # PostgreSQL instance lacks pgvector or role cannot install extensions.
                # Skip creating group_memories when group memory is not enabled so
                # deployments without pgvector can still upgrade cleanly.
                if getattr(app_config, "agent", False) and getattr(
                    app_config, "agent_group_memory", False
                ):
                    raise
                return

    if not insp.has_table("group_memories"):
        embedding_type: sa.types.TypeEngine[Any] = (
            _PgVectorType(dims) if dialect == "postgresql" else sa.LargeBinary()
        )
        op.create_table(
            "group_memories",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(32), nullable=True),
            sa.Column("embedding", embedding_type, nullable=False),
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

    existing = _existing_index_names(insp, "group_memories")
    if "ix_group_memories_chat_active" not in existing:
        if dialect == "postgresql":
            op.create_index(
                "ix_group_memories_chat_active",
                "group_memories",
                ["chat_id"],
                unique=False,
                postgresql_where=sa.text("should_forget IS FALSE"),
            )
        elif dialect == "sqlite":
            op.create_index(
                "ix_group_memories_chat_active",
                "group_memories",
                ["chat_id"],
                unique=False,
                sqlite_where=sa.text("should_forget = 0"),
            )
        else:
            op.create_index(
                "ix_group_memories_chat_active",
                "group_memories",
                ["chat_id", "should_forget"],
                unique=False,
            )

    if dialect == "postgresql" and "ix_group_memories_embedding_hnsw" not in existing:
        op.execute(
            sa.text(
                "CREATE INDEX IF NOT EXISTS ix_group_memories_embedding_hnsw "
                "ON group_memories USING hnsw (embedding vector_cosine_ops)"
            )
        )


def downgrade() -> None:
    """Drop group_memories table."""
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("group_memories"):
        op.drop_table("group_memories")
