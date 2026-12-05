"""Production PostgreSQL/pgvector index & query optimizations for powermem.

Production snapshots revealed that powermem's ``PGVectorStore`` table (37k+
rows, 560+ MB) had only a primary key on ``id`` — no index on
``(payload->>'user_id')`` and no HNSW vector index on ``vector``. Furthermore,
powermem parameterizes JSON key names as ``payload->>%s = %s``, which prevents
PostgreSQL from matching expression indexes under generic prepared plans.

This module:
1. Idempotently ensures ``((payload->>'user_id'))`` B-tree and ``HNSW``
   (``vector_cosine_ops``) indexes exist via ``CREATE INDEX CONCURRENTLY`` off
   the event loop.
2. Wraps ``PGVectorStore.search`` and ``PGVectorStore.list`` so allowlisted
   identifier keys emit literal ``payload->>'user_id' = %s`` (matching the
   B-tree expression index on 100% of custom and generic plans).
3. Strips redundant ``embedding`` arrays from ``payload`` dicts before writes
   so JSONB rows stay compact.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from kmua.logger import logger

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _build_filter_clause(filters: dict[str, Any] | None) -> tuple[str, list[Any]]:
    if not filters:
        return "", []
    conditions: list[str] = []
    params: list[Any] = []
    for k, v in filters.items():
        if "." in k:
            conditions.append("payload #>> string_to_array(%s, '.') = %s")
            params.extend([k, str(v)])
        elif _SAFE_IDENT_RE.match(k):
            # Safe identifier literal enables PostgreSQL expression index matching
            # (e.g. ((payload->>'user_id'))) across both custom and generic plans.
            conditions.append(f"payload->>'{k}' = %s")
            params.append(str(v))
        else:
            conditions.append("payload->>%s = %s")
            params.extend([k, str(v)])
    return "WHERE " + " AND ".join(conditions), params


def _ensure_pg_indexes_sync(vector_store: Any) -> None:
    col = getattr(vector_store, "collection_name", None)
    pool = getattr(vector_store, "connection_pool", None)
    if not col or not _SAFE_IDENT_RE.match(col) or pool is None:
        return

    user_idx = f"ix_{col}_payload_user_id"
    hnsw_idx = f"ix_{col}_vector_hnsw"

    def _run_on_conn(conn: Any) -> None:
        prev_autocommit = getattr(conn, "autocommit", False)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = %s",
                    (col,),
                )
                existing = {row[0] for row in cur.fetchall()}

                if user_idx not in existing:
                    logger.info(
                        f"powermem: creating B-tree index {user_idx} on {col}((payload->>'user_id'))"
                    )
                    cur.execute(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {user_idx} "
                        f"ON {col} ((payload->>'user_id'))"
                    )

                has_vec_idx = any(
                    "hnsw" in name or "ivfflat" in name or "diskann" in name
                    for name in existing
                )
                if not has_vec_idx:
                    logger.info(
                        f"powermem: creating HNSW index {hnsw_idx} on {col}(vector vector_cosine_ops)"
                    )
                    cur.execute(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {hnsw_idx} "
                        f"ON {col} USING hnsw (vector vector_cosine_ops)"
                    )
        finally:
            try:
                conn.autocommit = prev_autocommit
            except Exception:
                pass

    try:
        if hasattr(pool, "connection"):
            with pool.connection() as conn:
                _run_on_conn(conn)
        elif hasattr(pool, "getconn"):
            conn = pool.getconn()
            try:
                _run_on_conn(conn)
            finally:
                pool.putconn(conn)
    except Exception as e:
        logger.warning(
            f"powermem: failed to ensure PGVector indexes on {col}: "
            f"{e.__class__.__name__}: {e}"
        )


def _strip_payload_embedding(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if isinstance(payload, dict) and "embedding" in payload:
        return {k: v for k, v in payload.items() if k != "embedding"}
    return payload


def _patch_pgvector_store(vector_store: Any) -> None:
    if getattr(vector_store, "_kmua_pg_patched", False):
        return
    col = getattr(vector_store, "collection_name", None)
    if not col or not _SAFE_IDENT_RE.match(col):
        return

    from powermem.storage.base import OutputData

    def _fast_search(
        query: str,
        vectors: list[float],
        limit: int | None = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[OutputData]:
        filter_clause, filter_params = _build_filter_clause(filters)
        with vector_store._get_cursor() as cur:
            cur.execute(
                f"""
                SELECT id, vector <=> %s::vector AS distance, payload
                FROM {col}
                {filter_clause}
                ORDER BY distance
                LIMIT %s
                """,
                (vectors, *filter_params, limit),
            )
            results = cur.fetchall()
        return [
            OutputData(
                id=r[0], score=max(1.0 - float(r[1]) / 2.0, 0.0), payload=r[2]
            )
            for r in results
        ]

    def _fast_list(
        filters: dict[str, Any] | None = None,
        limit: int | None = 100,
        offset: int | None = None,
        order_by: str | None = None,
        order: str = "desc",
    ) -> list[OutputData]:
        filter_clause, filter_params = _build_filter_clause(filters)
        order_clause = ""
        if order_by:
            order_upper = "ASC" if str(order).lower() == "asc" else "DESC"
            if order_by in ("created_at", "updated_at"):
                order_clause = f"ORDER BY payload->>'{order_by}' {order_upper}"
            elif order_by == "id":
                order_clause = f"ORDER BY id {order_upper}"

        query_parts = [
            "SELECT id, vector, payload",
            f"FROM {col}",
            filter_clause,
            order_clause,
        ]
        if limit is not None:
            query_parts.append("LIMIT %s")
            filter_params.append(limit)
        if offset is not None:
            query_parts.append("OFFSET %s")
            filter_params.append(offset)
        sql = "\n".join(part for part in query_parts if part)
        with vector_store._get_cursor() as cur:
            cur.execute(sql, tuple(filter_params))
            results = cur.fetchall()
        return [OutputData(id=r[0], score=None, payload=r[2]) for r in results]

    orig_insert = vector_store.insert
    orig_update = vector_store.update

    def _clean_insert(
        vectors: list[list[float]], payloads: Any = None, ids: Any = None
    ) -> Any:
        if isinstance(payloads, list):
            payloads = [_strip_payload_embedding(p) for p in payloads]
        return orig_insert(vectors, payloads=payloads, ids=ids)

    def _clean_update(
        vector_id: int, vector: Any = None, payload: Any = None
    ) -> Any:
        return orig_update(
            vector_id, vector=vector, payload=_strip_payload_embedding(payload)
        )

    vector_store.search = _fast_search
    vector_store.list = _fast_list
    vector_store.insert = _clean_insert
    vector_store.update = _clean_update
    vector_store._kmua_pg_patched = True


async def optimize_powermem_pgvector(powermemory: Any) -> None:
    """Install query patch and ensure PostgreSQL indexes if backed by PGVectorStore."""
    storage = getattr(powermemory, "storage", None)
    vector_store = getattr(storage, "vector_store", None)
    if vector_store is None:
        return
    if vector_store.__class__.__name__ != "PGVectorStore":
        return
    _patch_pgvector_store(vector_store)
    await asyncio.to_thread(_ensure_pg_indexes_sync, vector_store)
