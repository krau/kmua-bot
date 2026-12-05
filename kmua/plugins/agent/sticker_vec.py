import asyncio
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import aiosqlite
import numpy as np

from kmua.config import app_config
from kmua.logger import logger

_DB_PATH: Path | None = None
_INITIALIZED = False

_EVICT_BATCH_SIZE = 100
_EVICT_INTERVAL_SECONDS = 600.0
_MAX_CACHED_CHATS = 64

_conn: aiosqlite.Connection | None = None
_conn_lock = asyncio.Lock()
_write_lock = asyncio.Lock()

# Per-chat sticker count cache so `on_sticker` and `prepare_sticker_tools`
# (called before every LLM request) do not hit SQLite.
_chat_counts: dict[int, int] = {}
_last_evict_at: dict[int, float] = {}


@dataclass(slots=True)
class _ChatVectorIndex:
    file_ids: list[str]
    descriptions: list[str]
    matrix: np.ndarray  # shape (N, D), float32
    norms2: np.ndarray  # shape (N,), float32


# Bounded LRU of per-chat float32 matrices (~3-6 MB RAM total for 64 hot chats).
# Production chats hold tens to a few hundred stickers; numpy GEMV over a
# single chat's matrix takes ~0.02 ms vs ~8 ms scanning 44 MB of vec0 chunks.
_chat_index_cache: OrderedDict[int, _ChatVectorIndex] = OrderedDict()


def _db_path() -> Path:
    global _DB_PATH
    if _DB_PATH is None:
        _DB_PATH = Path(app_config.agent_sticker_db_path)
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    return _DB_PATH


def _pack(vector: list[float]) -> bytes:
    """Pack float vector as compact float16 bytes (2 bytes/dim, 5x smaller DB)."""
    return np.asarray(vector, dtype=np.float16).tobytes()


def _unpack(blob: bytes) -> np.ndarray:
    """Unpack float16 BLOB back to float32 for exact GEMV distance computation."""
    return np.frombuffer(blob, dtype=np.float16).astype(np.float32)


def _invalidate_chat_cache(chat_id: int | None) -> None:
    if chat_id is None:
        _chat_index_cache.clear()
    else:
        _chat_index_cache.pop(chat_id, None)


def _put_chat_cache(chat_id: int, idx: _ChatVectorIndex) -> None:
    if chat_id in _chat_index_cache:
        _chat_index_cache.move_to_end(chat_id)
    elif len(_chat_index_cache) >= _MAX_CACHED_CHATS:
        _chat_index_cache.popitem(last=False)
    _chat_index_cache[chat_id] = idx


async def _get_connection() -> aiosqlite.Connection:
    """Return a persistent aiosqlite connection."""
    global _conn
    if _conn is not None:
        return _conn
    async with _conn_lock:
        if _conn is not None:
            return _conn
        db = await aiosqlite.connect(_db_path())
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("PRAGMA cache_size=-16000")
        await db.execute("PRAGMA temp_store=MEMORY")
        _conn = db
        return db


async def close() -> None:
    """Close the persistent sticker vector DB connection on shutdown."""
    global _conn, _INITIALIZED
    async with _conn_lock:
        if _conn is not None:
            await _conn.close()
            _conn = None
        _INITIALIZED = False
        _chat_counts.clear()
        _last_evict_at.clear()
        _chat_index_cache.clear()


@asynccontextmanager
async def _connect(*, write: bool = False) -> AsyncGenerator[aiosqlite.Connection]:
    if write:
        await _write_lock.acquire()
    try:
        db = await _get_connection()
        yield db
    finally:
        if write:
            _write_lock.release()


async def _migrate_legacy_vec0(db: aiosqlite.Connection) -> None:
    """One-time lossless migration from legacy sqlite-vec ``sticker_embeddings``
    virtual table into compact ``stickers.embedding`` float16 BLOBs, followed by
    dropping the bloated 4 MB/chunk vec0 tables and vacuuming the file.
    """
    cols = {
        row[1] for row in await db.execute_fetchall("PRAGMA table_info(stickers)")
    }
    if "embedding" not in cols:
        await db.execute("ALTER TABLE stickers ADD COLUMN embedding BLOB")
        await db.commit()

    has_vec0 = await db.execute_fetchall(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sticker_embeddings'"
    )
    if not has_vec0:
        return

    import sqlite_vec

    await db.enable_load_extension(True)
    await db.load_extension(sqlite_vec.loadable_path())
    await db.enable_load_extension(False)

    legacy_rows = await db.execute_fetchall(
        """
        SELECT s.id, e.embedding
        FROM stickers s
        JOIN sticker_embeddings e ON e.rowid = s.id
        WHERE s.embedding IS NULL
        """
    )
    if legacy_rows:
        updates = [
            (
                np.frombuffer(blob, dtype=np.float32).astype(np.float16).tobytes(),
                row_id,
            )
            for row_id, blob in legacy_rows
            if blob
        ]
        await db.executemany(
            "UPDATE stickers SET embedding = ? WHERE id = ?", updates
        )
        await db.commit()
        logger.info(
            f"sticker_vec: migrated {len(updates)} embeddings from vec0 to float16 BLOBs"
        )

    await db.execute("DROP TABLE IF EXISTS sticker_embeddings")
    await db.commit()
    try:
        await db.execute("VACUUM")
        logger.info("sticker_vec: reclaimed legacy vec0 storage via VACUUM")
    except Exception as e:
        logger.warning(f"sticker_vec: VACUUM after migration skipped: {e}")


async def init(dims: int | None = None) -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    async with _connect(write=True) as db:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS stickers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_unique_id TEXT NOT NULL,
                file_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                description TEXT,
                last_seen INTEGER NOT NULL,
                embedding BLOB,
                UNIQUE(file_unique_id, chat_id)
            );
            CREATE INDEX IF NOT EXISTS idx_stickers_chat ON stickers(chat_id);
            CREATE INDEX IF NOT EXISTS idx_stickers_chat_seen ON stickers(chat_id, last_seen);
        """)
        await db.commit()
        await _migrate_legacy_vec0(db)
    _INITIALIZED = True


async def _lazy_evict(db: aiosqlite.Connection, chat_id: int | None = None) -> None:
    """清理过期贴纸记录，分批处理并按 chat 节流避免频繁扫描。"""
    ttl = app_config.agent_sticker_ttl
    if ttl <= 0:
        return

    now_mono = time.monotonic()
    evict_key = chat_id if chat_id is not None else 0
    if now_mono - _last_evict_at.get(evict_key, 0.0) < _EVICT_INTERVAL_SECONDS:
        return
    _last_evict_at[evict_key] = now_mono

    min_keep = app_config.agent_sticker_min_keep_count

    if chat_id is not None and min_keep > 0:
        total_count = _chat_counts.get(chat_id)
        if total_count is None:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM stickers WHERE chat_id = ?", (chat_id,)
            )
            count_row = await count_cursor.fetchone()
            total_count = count_row[0] if count_row else 0
            _chat_counts[chat_id] = total_count

        if total_count < min_keep:
            logger.debug(
                f"sticker_vec: skip eviction for chat {chat_id}, "
                f"total stickers ({total_count}) < threshold ({min_keep})"
            )
            return

    cutoff = int(time.time()) - ttl

    where_clause = "last_seen < ?"
    params: list = [cutoff, _EVICT_BATCH_SIZE]
    if chat_id is not None:
        where_clause = "chat_id = ? AND last_seen < ?"
        params = [chat_id, cutoff, _EVICT_BATCH_SIZE]

    rows = await db.execute_fetchall(
        f"SELECT id FROM stickers WHERE {where_clause} LIMIT ?",
        params,
    )
    if not rows:
        return
    expired_ids = [row[0] for row in rows]
    placeholders = ",".join("?" * len(expired_ids))
    await db.execute(f"DELETE FROM stickers WHERE id IN ({placeholders})", expired_ids)
    await db.commit()
    if chat_id is not None and chat_id in _chat_counts:
        _chat_counts[chat_id] = max(0, _chat_counts[chat_id] - len(expired_ids))
    elif chat_id is None:
        _chat_counts.clear()
    _invalidate_chat_cache(chat_id)
    logger.debug(f"sticker_vec: evicted {len(expired_ids)} expired stickers")

    if len(expired_ids) >= _EVICT_BATCH_SIZE:
        await asyncio.sleep(0)


async def exists(file_unique_id: str, chat_id: int) -> bool:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT 1 FROM stickers WHERE file_unique_id = ? AND chat_id = ? LIMIT 1",
            (file_unique_id, chat_id),
        )
        row = await cursor.fetchone()
        return row is not None


async def upsert(
    file_unique_id: str,
    file_id: str,
    chat_id: int,
    description: str,
    embedding: list[float],
) -> None:
    packed = _pack(embedding)
    async with _connect(write=True) as db:
        await _lazy_evict(db, chat_id)
        now = int(time.time())
        cursor = await db.execute(
            "SELECT id FROM stickers WHERE file_unique_id = ? AND chat_id = ? LIMIT 1",
            (file_unique_id, chat_id),
        )
        existing = await cursor.fetchone()
        if existing:
            row_id = existing[0]
            await db.execute(
                "UPDATE stickers SET file_id=?, description=?, last_seen=?, embedding=? WHERE id=?",
                (file_id, description, now, packed, row_id),
            )
        else:
            await db.execute(
                "INSERT INTO stickers(file_unique_id, file_id, chat_id, description, last_seen, embedding) "
                "VALUES (?,?,?,?,?,?)",
                (file_unique_id, file_id, chat_id, description, now, packed),
            )
            if chat_id in _chat_counts:
                _chat_counts[chat_id] += 1
        await db.commit()
    _invalidate_chat_cache(chat_id)


async def delete(file_unique_id: str, chat_id: int) -> bool:
    """Remove one sticker from a chat's memory store; False when absent."""
    async with _connect(write=True) as db:
        cursor = await db.execute(
            "SELECT id FROM stickers WHERE file_unique_id = ? AND chat_id = ? LIMIT 1",
            (file_unique_id, chat_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        row_id = row[0]
        await db.execute("DELETE FROM stickers WHERE id = ?", (row_id,))
        await db.commit()
        if chat_id in _chat_counts:
            _chat_counts[chat_id] = max(0, _chat_counts[chat_id] - 1)
    _invalidate_chat_cache(chat_id)
    return True


async def clear(chat_id: int) -> int:
    """Remove every sticker stored for a chat; returns how many were deleted."""
    async with _connect(write=True) as db:
        cursor = await db.execute(
            "DELETE FROM stickers WHERE chat_id = ?", (chat_id,)
        )
        deleted = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        await db.commit()
        _chat_counts[chat_id] = 0
    _invalidate_chat_cache(chat_id)
    return deleted


async def touch(file_unique_id: str, chat_id: int) -> None:
    async with _connect(write=True) as db:
        await db.execute(
            "UPDATE stickers SET last_seen=? WHERE file_unique_id=? AND chat_id=?",
            (int(time.time()), file_unique_id, chat_id),
        )
        await db.commit()


async def count(chat_id: int) -> int:
    """Return the number of stickers stored for a chat (cached in memory)."""
    cached = _chat_counts.get(chat_id)
    if cached is not None:
        return cached
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM stickers WHERE chat_id = ?", (chat_id,)
        )
        row = await cursor.fetchone()
        total = row[0] if row else 0
        _chat_counts[chat_id] = total
        return total


async def _load_chat_index(chat_id: int) -> _ChatVectorIndex | None:
    cached = _chat_index_cache.get(chat_id)
    if cached is not None:
        _chat_index_cache.move_to_end(chat_id)
        return cached

    async with _connect() as db:
        rows = await db.execute_fetchall(
            "SELECT file_id, description, embedding FROM stickers "
            "WHERE chat_id = ? AND embedding IS NOT NULL",
            (chat_id,),
        )
    if not rows:
        return None

    file_ids: list[str] = []
    descriptions: list[str] = []
    vectors: list[np.ndarray] = []
    for fid, desc, blob in rows:
        if not blob:
            continue
        file_ids.append(fid)
        descriptions.append(desc or "")
        vectors.append(_unpack(blob))
    if not vectors:
        return None

    matrix = np.vstack(vectors)
    norms2 = np.einsum("ij,ij->i", matrix, matrix)
    idx = _ChatVectorIndex(
        file_ids=file_ids,
        descriptions=descriptions,
        matrix=matrix,
        norms2=norms2,
    )
    _put_chat_cache(chat_id, idx)
    return idx


async def search(
    chat_id: int,
    embedding: list[float],
    k: int = 5,
) -> list[tuple[str, str, float]]:
    """Return up to k nearest stickers in *chat_id* by exact L2 distance."""
    if k <= 0:
        return []
    idx = await _load_chat_index(chat_id)
    if idx is None or len(idx.file_ids) == 0:
        return []

    q = np.asarray(embedding, dtype=np.float32)
    if idx.matrix.shape[1] != q.shape[0]:
        return []

    q_norm2 = float(np.dot(q, q))
    d2 = np.maximum(0.0, idx.norms2 + q_norm2 - 2.0 * (idx.matrix @ q))
    n = len(idx.file_ids)
    top_k = min(k, n)
    if top_k < n:
        part = np.argpartition(d2, top_k - 1)[:top_k]
        order = part[np.argsort(d2[part])]
    else:
        order = np.argsort(d2)

    dists = np.sqrt(d2[order])
    return [
        (idx.file_ids[i], idx.descriptions[i], float(dist))
        for i, dist in zip(order.tolist(), dists.tolist())
    ]
