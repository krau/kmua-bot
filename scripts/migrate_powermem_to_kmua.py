#!/usr/bin/env python3
"""Migrate legacy ``powermem`` vector data into kmua's unified ``group_memories`` table.

Supports migrating directly from:
1. A live PostgreSQL ``db_powermem`` database (``postgresql://...``)
2. A legacy SQLite powermem database (``sqlite:///...`` or ``*.db``)
3. A gzipped ``pg_dump -Fc`` (``PGDMP``) backup (``*.sql.gz``)

Target defaults to ``app_config.db_url`` from ``settings.toml`` (PostgreSQL with
``pgvector`` or SQLite) or can be overridden via ``--target``.

Properties:
- Zero re-embedding / zero LLM cost (copies existing vectors verbatim).
- Automatically strips bloated redundant ``payload.embedding`` arrays.
- Keyset-paginated & batched (low constant RAM even on 500+ MB tables).
- 100% idempotent & safely resumable (``ON CONFLICT (id) DO NOTHING``).
- Creates ``ix_group_memories_chat_active`` and ``ix_group_memories_embedding_hnsw``
  after bulk loading for fastest index build and best HNSW graph quality.

Examples:
    # Live PostgreSQL db_powermem -> kmua main DB (from settings.toml):
    uv run python scripts/migrate_powermem_to_kmua.py \\
        --source postgresql://powermem:PASS@127.0.0.1:5432/powermem

    # Dry run first:
    uv run python scripts/migrate_powermem_to_kmua.py \\
        --source postgresql://powermem:PASS@127.0.0.1:5432/powermem --dry-run

    # Import directly from a pg_dump -Fc .sql.gz snapshot:
    uv run python scripts/migrate_powermem_to_kmua.py \\
        --source /path/to/db_powermem.sql.gz \\
        --target postgresql://kmua:PASS@127.0.0.1:5432/kmua
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import re
import sqlite3
import struct
import sys
import time
import zlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import orjson

# Ensure repo root is importable when invoked as `python scripts/migrate_powermem_to_kmua.py`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_GROUP_UID_RE = re.compile(r"^group_(-?\d+)$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(slots=True)
class MigratedRow:
    id: int
    chat_id: int
    content: str
    content_hash: str
    vector_text: str  # "[x1,x2,...]" for PostgreSQL
    vector_floats: list[float] | None  # parsed only when target is SQLite
    memory_type: str
    importance_score: float
    decay_rate: float
    access_count: int
    review_count: int
    last_reviewed_at: datetime | None
    next_review_at: datetime | None
    should_forget: bool
    extra_meta: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


def _parse_dt(val: Any, fallback: datetime) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
    if isinstance(val, str) and val.strip():
        raw = val.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return fallback


def _parse_opt_dt(val: Any) -> datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _normalize_vector_text(raw_vec: Any) -> tuple[str | None, list[float] | None]:
    if raw_vec is None:
        return None, None
    if isinstance(raw_vec, str):
        s = raw_vec.strip()
        if not s or s == "\\N":
            return None, None
        return s, None
    if isinstance(raw_vec, (list, tuple)):
        floats = [float(x) for x in raw_vec]
        txt = "[" + ",".join(f"{x:.7g}" for x in floats) + "]"
        return txt, floats
    return str(raw_vec), None


def _parse_vector_floats(vec_text: str) -> list[float]:
    return [float(x) for x in vec_text.strip("[] ").split(",") if x]


def parse_powermem_row(
    row_id: int,
    raw_vec: Any,
    raw_payload: Any,
    raw_created_at: Any,
    *,
    need_floats: bool = False,
) -> tuple[MigratedRow | None, str | None]:
    """Convert one legacy ``powermem`` row into ``MigratedRow`` or ``(None, reason)``."""
    vec_text, vec_floats = _normalize_vector_text(raw_vec)
    if not vec_text:
        return None, "null_vector"

    if isinstance(raw_payload, str):
        try:
            payload = orjson.loads(raw_payload)
        except Exception:
            try:
                payload = json.loads(raw_payload)
            except Exception:
                return None, "invalid_payload_json"
    elif isinstance(raw_payload, dict):
        payload = raw_payload
    else:
        return None, "missing_payload"

    user_id = str(payload.get("user_id") or "")
    m = _GROUP_UID_RE.match(user_id)
    if not m:
        return None, f"non_group_user_id:{user_id[:40]}"
    chat_id = int(m.group(1))

    content = str(payload.get("data") or "").strip()
    if not content:
        return None, "empty_content"

    content_hash = str(
        payload.get("hash") or hashlib.md5(content.encode("utf-8")).hexdigest()
    )[:32]

    now = datetime.now(UTC)
    created_at = _parse_dt(payload.get("created_at") or raw_created_at, now)
    updated_at = _parse_dt(payload.get("updated_at") or created_at, created_at)

    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    intel = meta.get("intelligence") if isinstance(meta.get("intelligence"), dict) else {}

    memory_type = str(
        meta.get("memory_type") or intel.get("memory_type") or "short_term"
    )[:16]
    importance_score = float(
        meta.get("importance_score")
        if meta.get("importance_score") is not None
        else intel.get("importance_score", 0.5)
    )
    decay_rate = float(intel.get("decay_rate") or 10.5)
    access_count = int(meta.get("access_count") or intel.get("access_count") or 0)
    review_count = int(intel.get("review_count") or 0)
    last_reviewed_at = _parse_opt_dt(intel.get("last_reviewed"))
    next_review_at = _parse_opt_dt(intel.get("next_review"))
    should_forget = bool(
        meta.get("should_forget")
        or (
            isinstance(meta.get("memory_management"), dict)
            and meta["memory_management"].get("should_forget")
        )
    )

    # Preserve non-standard metadata keys while stripping redundant embeddings.
    extra_meta = {
        k: v
        for k, v in meta.items()
        if k
        not in (
            "embedding",
            "intelligence",
            "memory_management",
            "memory_type",
            "importance_score",
            "access_count",
            "should_forget",
        )
    } or None

    if need_floats and vec_floats is None:
        vec_floats = _parse_vector_floats(vec_text)

    return (
        MigratedRow(
            id=int(row_id),
            chat_id=chat_id,
            content=content,
            content_hash=content_hash,
            vector_text=vec_text,
            vector_floats=vec_floats,
            memory_type=memory_type,
            importance_score=importance_score,
            decay_rate=decay_rate,
            access_count=access_count,
            review_count=review_count,
            last_reviewed_at=last_reviewed_at,
            next_review_at=next_review_at,
            should_forget=should_forget,
            extra_meta=extra_meta,
            created_at=created_at,
            updated_at=updated_at,
        ),
        None,
    )


# ---------------------------------------------------------------------------
# Source readers: PostgreSQL, PGDMP .sql.gz, and legacy SQLite
# ---------------------------------------------------------------------------


def _pg_dsn(url: str) -> str:
    return re.sub(r"^postgresql\+[a-z0-9_]+://", "postgresql://", url)


async def _iter_pg_source(
    dsn: str, table: str, batch_size: int
) -> AsyncIterator[tuple[int, Any, Any, Any]]:
    import asyncpg

    if not _SAFE_IDENT_RE.match(table):
        raise ValueError(f"Invalid source table name: {table!r}")
    conn = await asyncpg.connect(_pg_dsn(dsn))
    try:
        last_id = -1 << 62
        while True:
            rows = await conn.fetch(
                f"SELECT id, vector::text, payload::text, created_at "
                f"FROM {table} WHERE id > $1 ORDER BY id LIMIT $2",
                last_id,
                batch_size,
            )
            if not rows:
                break
            for r in rows:
                last_id = int(r["id"])
                yield last_id, r["vector"], r["payload"], r["created_at"]
    finally:
        await conn.close()


def _iter_pgdmp_gz(gz_path: Path, table: str) -> Iterator[tuple[int, Any, Any, Any]]:
    def _read_int(f: Any, s: int) -> int:
        sign = f.read(1)[0]
        val = int.from_bytes(f.read(s), "little")
        return -val if sign else val

    def _read_str(f: Any, s: int) -> str | None:
        n = _read_int(f, s)
        if n < 0:
            return None
        if n == 0:
            return ""
        return f.read(n).decode("utf-8", errors="replace")

    with gzip.open(gz_path, "rb") as f:
        if f.read(5) != b"PGDMP":
            raise ValueError(f"{gz_path} is not a PostgreSQL custom-format dump (PGDMP)")
        vmaj, vmin, _ = struct.unpack("BBB", f.read(3))
        int_size, off_size = f.read(1)[0], f.read(1)[0]
        _fmt = f.read(1)[0]
        comp_alg = f.read(1)[0] if (vmaj, vmin) >= (1, 15) else 1
        for _ in range(7):
            _read_int(f, int_size)
        for _ in range(3):
            _read_str(f, int_size)
        toc = _read_int(f, int_size)
        target_dump_ids: set[int] = set()
        for _ in range(toc):
            did = _read_int(f, int_size)
            _read_int(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            tag = _read_str(f, int_size)
            desc = _read_str(f, int_size)
            _read_int(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            if (vmaj, vmin) >= (1, 14):
                _read_str(f, int_size)
            if (vmaj, vmin) >= (1, 16):
                _read_int(f, int_size)
            _read_str(f, int_size)
            _read_str(f, int_size)
            while _read_str(f, int_size) is not None:
                pass
            f.read(1)
            f.read(off_size)
            if desc == "TABLE DATA" and tag == table:
                target_dump_ids.add(did)

        while True:
            b = f.read(1)
            if not b:
                break
            bt = b[0]
            did = _read_int(f, int_size)
            wanted = did in target_dump_ids
            if bt == 1:
                dec = zlib.decompressobj() if (wanted and comp_alg == 1) else None
                buf = b""
                while True:
                    bl = _read_int(f, int_size)
                    if bl <= 0:
                        break
                    chunk = f.read(bl)
                    if not wanted:
                        continue
                    buf += dec.decompress(chunk) if dec else chunk
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    for ln in lines:
                        if not ln or ln == b"\\.":
                            continue
                        parts = ln.split(b"\t")
                        if len(parts) < 4:
                            continue
                        # Unescape PostgreSQL COPY text escapes inside payload JSON.
                        payload_str = (
                            parts[2]
                            .decode("utf-8", errors="replace")
                            .replace("\\\\", "\\")
                        )
                        yield (
                            int(parts[0]),
                            parts[1].decode("utf-8", errors="replace"),
                            payload_str,
                            parts[3].decode("utf-8", errors="replace"),
                        )
                if wanted and dec:
                    buf += dec.flush()
                    for ln in buf.split(b"\n"):
                        if not ln or ln == b"\\.":
                            continue
                        parts = ln.split(b"\t")
                        if len(parts) < 4:
                            continue
                        payload_str = (
                            parts[2]
                            .decode("utf-8", errors="replace")
                            .replace("\\\\", "\\")
                        )
                        yield (
                            int(parts[0]),
                            parts[1].decode("utf-8", errors="replace"),
                            payload_str,
                            parts[3].decode("utf-8", errors="replace"),
                        )
            elif bt == 3:
                while _read_int(f, int_size) != 0:
                    while True:
                        bl = _read_int(f, int_size)
                        if bl <= 0:
                            break
                        f.read(bl)


def _iter_sqlite_source(path: Path) -> Iterator[tuple[int, Any, Any, Any]]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "memories" not in tables:
            raise ValueError(f"No `memories` table found in SQLite source {path}")
        cols = [r[1] for r in con.execute("PRAGMA table_info(memories)")]
        if {"id", "embedding", "payload"}.issubset(cols):
            for rid, emb, payload, created in con.execute(
                "SELECT id, embedding, payload, created_at FROM memories ORDER BY id"
            ):
                vec = (
                    json.loads(emb)
                    if isinstance(emb, str)
                    else np.frombuffer(emb, dtype=np.float32).tolist()
                    if isinstance(emb, (bytes, bytearray))
                    else emb
                )
                yield int(rid), vec, payload, created
        elif {"id", "vector", "payload"}.issubset(cols):
            for rid, vec, payload, created in con.execute(
                "SELECT id, vector, payload, created_at FROM memories ORDER BY id"
            ):
                yield int(rid), vec, payload, created
        else:
            raise ValueError(f"Unsupported SQLite schema columns: {cols}")
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Target writers (PostgreSQL pgvector & SQLite)
# ---------------------------------------------------------------------------


async def _migrate_to_postgres(
    target_dsn: str,
    rows_iter: AsyncIterator[tuple[int, Any, Any, Any]],
    *,
    dims: int,
    batch_size: int,
    dry_run: bool,
    skip_index: bool,
) -> dict[str, Any]:
    import asyncpg

    conn = None if dry_run else await asyncpg.connect(_pg_dsn(target_dsn))
    try:
        if conn is not None:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS group_memories (
                    id BIGINT PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash VARCHAR(32),
                    embedding vector({dims}) NOT NULL,
                    memory_type VARCHAR(16) NOT NULL DEFAULT 'short_term',
                    importance_score REAL NOT NULL DEFAULT 0.5,
                    decay_rate REAL NOT NULL DEFAULT 10.5,
                    access_count INTEGER NOT NULL DEFAULT 0,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    last_reviewed_at TIMESTAMPTZ,
                    next_review_at TIMESTAMPTZ,
                    should_forget BOOLEAN NOT NULL DEFAULT FALSE,
                    metadata JSON,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

        total = 0
        migrated = 0
        skipped: dict[str, int] = {}
        chats: set[int] = set()
        batch: list[tuple[Any, ...]] = []

        async def _flush() -> None:
            nonlocal migrated
            if not batch:
                return
            if conn is not None:
                await conn.executemany(
                    """
                    INSERT INTO group_memories (
                        id, chat_id, content, content_hash, embedding,
                        memory_type, importance_score, decay_rate,
                        access_count, review_count, last_reviewed_at,
                        next_review_at, should_forget, metadata,
                        created_at, updated_at
                    ) VALUES (
                        $1, $2, $3, $4, $5::vector,
                        $6, $7, $8,
                        $9, $10, $11,
                        $12, $13, $14::json,
                        $15, $16
                    )
                    ON CONFLICT (id) DO NOTHING
                    """,
                    batch,
                )
            migrated += len(batch)
            batch.clear()

        async for rid, raw_vec, raw_payload, raw_created in rows_iter:
            total += 1
            row, err = parse_powermem_row(
                rid, raw_vec, raw_payload, raw_created, need_floats=False
            )
            if row is None:
                key = err or "unknown"
                skipped[key] = skipped.get(key, 0) + 1
                continue
            chats.add(row.chat_id)
            batch.append(
                (
                    row.id,
                    row.chat_id,
                    row.content,
                    row.content_hash,
                    row.vector_text,
                    row.memory_type,
                    row.importance_score,
                    row.decay_rate,
                    row.access_count,
                    row.review_count,
                    row.last_reviewed_at,
                    row.next_review_at,
                    row.should_forget,
                    orjson.dumps(row.extra_meta).decode("utf-8")
                    if row.extra_meta is not None
                    else None,
                    row.created_at,
                    row.updated_at,
                )
            )
            if len(batch) >= batch_size:
                await _flush()
                if migrated % (batch_size * 10) == 0:
                    print(f"  migrated {migrated:,} rows...", flush=True)
        await _flush()

        target_count = None
        if conn is not None:
            if not skip_index:
                print("Building indexes on group_memories...", flush=True)
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_group_memories_chat_active "
                    "ON group_memories (chat_id) WHERE should_forget IS FALSE"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_group_memories_embedding_hnsw "
                    "ON group_memories USING hnsw (embedding vector_cosine_ops)"
                )
            await conn.execute("ANALYZE group_memories")
            target_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM group_memories")
            )

        return {
            "source_total": total,
            "processed": migrated,
            "skipped": skipped,
            "distinct_chats": len(chats),
            "target_count": target_count,
        }
    finally:
        if conn is not None:
            await conn.close()


async def _migrate_to_sqlite(
    target_url: str,
    rows_iter: AsyncIterator[tuple[int, Any, Any, Any]],
    *,
    batch_size: int,
    dry_run: bool,
) -> dict[str, Any]:
    sqlite_path = Path(re.sub(r"^sqlite(\+[a-z0-9_]+)?:///", "", target_url))
    con = None
    if not dry_run:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(sqlite_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS group_memories (
                id BIGINT PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                content TEXT NOT NULL,
                content_hash VARCHAR(32),
                embedding BLOB NOT NULL,
                memory_type VARCHAR(16) NOT NULL DEFAULT 'short_term',
                importance_score FLOAT NOT NULL DEFAULT 0.5,
                decay_rate FLOAT NOT NULL DEFAULT 10.5,
                access_count INTEGER NOT NULL DEFAULT 0,
                review_count INTEGER NOT NULL DEFAULT 0,
                last_reviewed_at DATETIME,
                next_review_at DATETIME,
                should_forget BOOLEAN NOT NULL DEFAULT 0,
                metadata JSON,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS ix_group_memories_chat_active
                ON group_memories (chat_id) WHERE should_forget = 0;
            """
        )

    total = 0
    migrated = 0
    skipped: dict[str, int] = {}
    chats: set[int] = set()
    batch: list[tuple[Any, ...]] = []

    def _flush() -> None:
        nonlocal migrated
        if not batch:
            return
        if con is not None:
            con.executemany(
                """
                INSERT OR IGNORE INTO group_memories (
                    id, chat_id, content, content_hash, embedding,
                    memory_type, importance_score, decay_rate,
                    access_count, review_count, last_reviewed_at,
                    next_review_at, should_forget, metadata,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            con.commit()
        migrated += len(batch)
        batch.clear()

    try:
        async for rid, raw_vec, raw_payload, raw_created in rows_iter:
            total += 1
            row, err = parse_powermem_row(
                rid, raw_vec, raw_payload, raw_created, need_floats=not dry_run
            )
            if row is None:
                key = err or "unknown"
                skipped[key] = skipped.get(key, 0) + 1
                continue
            chats.add(row.chat_id)
            emb_blob = (
                np.asarray(row.vector_floats, dtype=np.float16).tobytes()
                if row.vector_floats is not None
                else b""
            )
            batch.append(
                (
                    row.id,
                    row.chat_id,
                    row.content,
                    row.content_hash,
                    emb_blob,
                    row.memory_type,
                    row.importance_score,
                    row.decay_rate,
                    row.access_count,
                    row.review_count,
                    row.last_reviewed_at.isoformat() if row.last_reviewed_at else None,
                    row.next_review_at.isoformat() if row.next_review_at else None,
                    1 if row.should_forget else 0,
                    orjson.dumps(row.extra_meta).decode("utf-8")
                    if row.extra_meta is not None
                    else None,
                    row.created_at.isoformat(),
                    row.updated_at.isoformat(),
                )
            )
            if len(batch) >= batch_size:
                _flush()
        _flush()
        target_count = (
            int(con.execute("SELECT COUNT(*) FROM group_memories").fetchone()[0])
            if con is not None
            else None
        )
        return {
            "source_total": total,
            "processed": migrated,
            "skipped": skipped,
            "distinct_chats": len(chats),
            "target_count": target_count,
        }
    finally:
        if con is not None:
            con.close()


async def _open_source(
    source: str, source_table: str, batch_size: int
) -> AsyncIterator[tuple[int, Any, Any, Any]]:
    if source.startswith(("postgresql://", "postgres://", "postgresql+")):
        async for item in _iter_pg_source(source, source_table, batch_size):
            yield item
        return

    src_path = Path(re.sub(r"^sqlite(\+[a-z0-9_]+)?:///", "", source))
    if not src_path.exists():
        raise FileNotFoundError(f"Source not found: {source}")
    if src_path.name.endswith(".gz"):
        for item in _iter_pgdmp_gz(src_path, source_table):
            yield item
    else:
        for item in _iter_sqlite_source(src_path):
            yield item


async def run_migration(
    *,
    source: str,
    target: str,
    source_table: str = "kmua",
    dims: int = 1024,
    batch_size: int = 500,
    dry_run: bool = False,
    skip_index: bool = False,
) -> dict[str, Any]:
    rows_iter = _open_source(source, source_table, batch_size)
    if target.startswith(("postgresql://", "postgres://", "postgresql+")):
        return await _migrate_to_postgres(
            target,
            rows_iter,
            dims=dims,
            batch_size=batch_size,
            dry_run=dry_run,
            skip_index=skip_index,
        )
    return await _migrate_to_sqlite(
        target,
        rows_iter,
        batch_size=batch_size,
        dry_run=dry_run,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate legacy powermem database into kmua's unified group_memories table."
    )
    parser.add_argument(
        "--source",
        required=True,
        help="Source powermem PostgreSQL DSN, SQLite path, or pg_dump -Fc .sql.gz file.",
    )
    parser.add_argument(
        "--source-table",
        default="kmua",
        help="Source PostgreSQL table name (default: kmua).",
    )
    parser.add_argument(
        "--target",
        default=None,
        help="Target kmua database URL (defaults to db_url in settings.toml).",
    )
    parser.add_argument(
        "--dims",
        type=int,
        default=1024,
        help="Vector dimension for PostgreSQL column creation (default: 1024).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Batch size for reads and inserts (default: 500).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and validate all source rows without writing to target.",
    )
    parser.add_argument(
        "--skip-index",
        action="store_true",
        help="Skip creating HNSW/chat indexes after PostgreSQL bulk load.",
    )
    args = parser.parse_args()

    target = args.target
    if not target:
        from kmua.config import app_config

        target = app_config.db_url

    t0 = time.perf_counter()
    print(
        f"Migrating powermem ({args.source} [{args.source_table}]) -> "
        f"{target} [group_memories] (dry_run={args.dry_run})...",
        flush=True,
    )
    summary = asyncio.run(
        run_migration(
            source=args.source,
            target=target,
            source_table=args.source_table,
            dims=args.dims,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
            skip_index=args.skip_index,
        )
    )
    elapsed = time.perf_counter() - t0
    print(
        f"Done in {elapsed:.2f}s: "
        f"source_total={summary['source_total']:,}, "
        f"processed={summary['processed']:,}, "
        f"distinct_chats={summary['distinct_chats']:,}, "
        f"target_count={summary['target_count']}, "
        f"skipped={summary['skipped']}"
    )


if __name__ == "__main__":
    main()
