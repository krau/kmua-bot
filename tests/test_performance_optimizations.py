from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from kmua import database
from kmua.common import tgmethod
from kmua.common.memory_store import _BoundedTTLCache
from kmua.config import app_config
from kmua.database import association as assoc_db
from kmua.database import bottle as bottle_db
from kmua.database import chat as chat_db
from kmua.database import db as db_mod
from kmua.database import user as user_db
from kmua.database import verify as verify_db
from kmua.database.models import Base, Bottle, UserData


@pytest.fixture
async def temp_db(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'perf.db'}", future=True)
    factory = async_sessionmaker(bind=engine, autoflush=True, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(db_mod, "AsyncSessionFactory", factory)
    monkeypatch.setattr(user_db, "AsyncSessionFactory", factory)
    monkeypatch.setattr(chat_db, "AsyncSessionFactory", factory)
    monkeypatch.setattr(assoc_db, "AsyncSessionFactory", factory)

    user_db._upsert_user_cache.clear()
    chat_db._upsert_chat_cache.clear()
    chat_db._chat_config_l1.clear()
    assoc_db._association_cache.clear()
    verify_db._verified_cache.clear()

    try:
        yield factory
    finally:
        await engine.dispose()


async def test_bounded_ttl_cache_eviction_and_expiry():
    cache = _BoundedTTLCache(maxsize=3)
    await cache.set("k:1", "a", ttl=60)
    await cache.set("k:2", "b", ttl=60)
    await cache.set("k:3", "c", ttl=60)
    assert await cache.get("k:1") == "a"  # promotes k:1
    await cache.set("k:4", "d", ttl=60)   # evicts LRU k:2
    assert await cache.get("k:2") is None
    assert await cache.get("k:1") == "a"
    assert await cache.delete_prefix("k:") == 3
    assert await cache.get("k:4") is None

    await cache.set("short", "val", ttl=0.01)
    await asyncio.sleep(0.02)
    assert await cache.get("short") is None


async def test_user_sync_cache_and_block_invalidation(temp_db):
    tg_user = UserData(id=42, username="alice", full_name="Alice", is_bot=False, is_real_user=True)
    uid, blocked = await database.ensure_user_synced(tg_user)
    assert uid == 42
    assert blocked is False

    # Block user -> must immediately reflect in fast path
    await database.set_user_blocked(42, True)
    uid2, blocked2 = await database.ensure_user_synced(tg_user)
    assert uid2 == 42
    assert blocked2 is True

    await database.set_user_blocked(42, False)
    _, blocked3 = await database.ensure_user_synced(tg_user)
    assert blocked3 is False


async def test_chat_config_l1_isolation_and_invalidation(temp_db):
    fake_chat = SimpleNamespace(id=-100999, title="Group A", username="grpa")
    cfg = await database.ensure_chat_synced(fake_chat)  # type: ignore[arg-type]
    assert cfg.ai_reply is True

    # Mutating returned ChatConfig must NOT poison L1 cache
    cfg.ai_reply = False
    cfg.parse_sites_enabled["twitter"] = False
    fresh = await database.get_chat_config(-100999)
    assert fresh.ai_reply is True
    assert "twitter" not in fresh.parse_sites_enabled

    # Real update invalidates / updates L1 immediately
    await database.update_chat_config_fields(-100999, {"ai_reply": False})
    updated = await database.get_chat_config(-100999)
    assert updated.ai_reply is False


async def test_bulk_association_removal_and_waifu_graph_snapshot(temp_db):
    u1 = await database.upsert_user(UserData(id=1, username="u1", full_name="U1", is_bot=False, is_real_user=True))
    u2 = await database.upsert_user(UserData(id=2, username="u2", full_name="U2", is_bot=False, is_real_user=True))
    u3 = await database.upsert_user(UserData(id=3, username="u3", full_name="U3", is_bot=False, is_real_user=True))
    c = await database.upsert_chat(SimpleNamespace(id=-1001, title="G", username=None))  # type: ignore[arg-type]

    await database.ensure_association_in_chat(c.id, u1.id)
    await database.ensure_association_in_chat(c.id, u2.id)
    await database.ensure_association_in_chat(c.id, u3.id)
    await database.set_user_waifu_in_chat(u1, c, u2)

    edges, participants = await database.get_chat_waifu_graph_snapshot(c.id)
    assert edges == [(1, 2)]
    assert {u.id for u in participants} == {1, 2}

    removed = await database.remove_associations_and_unset_waifus_bulk(c.id, [2, 3])
    assert removed == 2
    assert (2, c.id) not in assoc_db._association_cache
    assoc1 = await database.get_association(1, c.id)
    assert assoc1 is not None and assoc1.waifu_id is None


async def test_verify_cache_fast_path(temp_db):
    assert database.is_user_verified_cached(-1001, 77) is False
    assert await database.is_user_verified(-1001, 77) is False
    await database.mark_user_verified(-1001, 77)
    assert database.is_user_verified_cached(-1001, 77) is True
    assert await database.is_user_verified(-1001, 77) is True


async def test_message_object_cache_enforces_per_chat_limit(monkeypatch):
    monkeypatch.setattr(app_config, "cache_message_object_per_chat_limit", 3)
    tgmethod._chat_cached_msg_ids.clear()
    chat = SimpleNamespace(id=-100555)
    for mid in range(1, 6):
        msg = SimpleNamespace(id=mid, chat=chat, empty=False)
        await tgmethod.cache_message_object(msg)  # type: ignore[arg-type]

    assert await tgmethod.get_cached_message_object(-100555, 1) is None
    assert await tgmethod.get_cached_message_object(-100555, 2) is None
    assert await tgmethod.get_cached_message_object(-100555, 3) is not None
    assert await tgmethod.get_cached_message_object(-100555, 5) is not None


async def test_sticker_vec_persistent_connection_and_count_cache(monkeypatch, tmp_path):
    from kmua.plugins.agent import sticker_vec

    await sticker_vec.close()
    monkeypatch.setattr(sticker_vec, "_DB_PATH", tmp_path / "vec.db")
    await sticker_vec.init(dims=4)
    try:
        assert await sticker_vec.count(-10010) == 0
        await sticker_vec.upsert("uid1", "fid1", -10010, "happy", [0.1, 0.2, 0.3, 0.4])
        assert await sticker_vec.count(-10010) == 1
        assert await sticker_vec.exists("uid1", -10010) is True
        results = await sticker_vec.search(-10010, [0.1, 0.2, 0.3, 0.4], k=2)
        assert len(results) == 1 and results[0][0] == "fid1"
        assert await sticker_vec.delete("uid1", -10010) is True
        assert await sticker_vec.count(-10010) == 0
    finally:
        await sticker_vec.close()


async def test_pick_random_bottle_uses_pk_seek_and_increments_picks(temp_db):
    await database.upsert_user(UserData(id=9, username="b", full_name="B", is_bot=False, is_real_user=True))
    async with temp_db() as s:
        async with s.begin():
            s.add_all([Bottle(sender_id=9, text=f"bottle {i}") for i in range(10)])

    picked = await bottle_db.pick_random_bottle()
    assert picked is not None
    async with temp_db() as s:
        reloaded = await s.get(Bottle, picked.id)
        assert reloaded is not None and reloaded.picks == 1


async def test_webapp_asgi_middleware_headers_and_orjson():
    from kmua.webapp import create_app

    app = create_app(panel_enabled=False)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/health")
    assert resp.status_code in (200, 503)
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("referrer-policy") == "same-origin"
    assert "status" in resp.json()


async def test_with_session_and_with_tx_handle_explicit_none_and_caller_session(temp_db):
    @db_mod.with_session
    async def read_fn(x: int, session: AsyncSession | None = None) -> tuple[int, AsyncSession]:
        assert isinstance(session, AsyncSession)
        return x, session

    @db_mod.with_tx
    async def write_fn(x: int, session: AsyncSession | None = None) -> tuple[int, AsyncSession]:
        assert isinstance(session, AsyncSession)
        return x, session

    # Omitted, keyword None, positional None
    for fn in (read_fn, write_fn):
        r1, s1 = await fn(1)
        r2, s2 = await fn(2, session=None)
        r3, s3 = await fn(3, None)
        assert (r1, r2, r3) == (1, 2, 3)
        assert isinstance(s1, AsyncSession) and isinstance(s2, AsyncSession) and isinstance(s3, AsyncSession)

    # Caller-provided AsyncSession is reused verbatim
    async with temp_db() as caller_session:
        _, s_kw = await read_fn(10, session=caller_session)
        _, s_pos = await read_fn(11, caller_session)
        _, s_tx = await write_fn(12, session=caller_session)
        assert s_kw is caller_session
        assert s_pos is caller_session
        assert s_tx is caller_session


async def test_sticker_vec_migrates_legacy_vec0_to_float16_blobs(monkeypatch, tmp_path):
    import sqlite3
    import struct
    import sqlite_vec
    from kmua.plugins.agent import sticker_vec

    db_path = tmp_path / "legacy_vec.db"
    con = sqlite3.connect(db_path)
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    con.executescript("""
        CREATE TABLE stickers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_unique_id TEXT NOT NULL,
            file_id TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            description TEXT,
            last_seen INTEGER NOT NULL,
            UNIQUE(file_unique_id, chat_id)
        );
        CREATE VIRTUAL TABLE sticker_embeddings USING vec0(embedding float[4]);
    """)
    con.execute(
        "INSERT INTO stickers(id, file_unique_id, file_id, chat_id, description, last_seen) "
        "VALUES (1, 'u1', 'f1', -1001, 'cat', 100), (2, 'u2', 'f2', -1001, 'dog', 100)"
    )
    con.execute(
        "INSERT INTO sticker_embeddings(rowid, embedding) VALUES (1, ?), (2, ?)",
        (struct.pack("4f", 1.0, 0.0, 0.0, 0.0), struct.pack("4f", 0.0, 1.0, 0.0, 0.0)),
    )
    con.commit()
    con.close()

    await sticker_vec.close()
    monkeypatch.setattr(sticker_vec, "_DB_PATH", db_path)
    await sticker_vec.init()
    try:
        hits = await sticker_vec.search(-1001, [1.0, 0.0, 0.0, 0.0], k=2)
        assert len(hits) == 2
        assert hits[0][0] == "f1"
        assert hits[0][2] < 0.01
    finally:
        await sticker_vec.close()

    # Legacy virtual table must be dropped after lossless migration.
    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "sticker_embeddings" not in tables


def test_powermem_pg_patch_filter_builder_and_payload_strip():
    from kmua.plugins.agent import powermem_pg_patch as patch

    clause, params = patch._build_filter_clause({"user_id": "group_-1001", "a.b": "v", "bad'key": "x"})
    assert "payload->>'user_id' = %s" in clause
    assert "payload #>> string_to_array(%s, '.') = %s" in clause
    assert "payload->>%s = %s" in clause
    assert params == ["group_-1001", "a.b", "v", "bad'key", "x"]

    stripped = patch._strip_payload_embedding({"data": "hello", "embedding": [0.1, 0.2]})
    assert stripped == {"data": "hello"}


async def test_affection_histogram_and_panel_stats_fast_path(temp_db):
    import sqlalchemy as sa
    from kmua.database import affection as aff_db, stats as stats_db
    from kmua.database.affection import AffectionHistogram

    async with temp_db() as s:
        async with s.begin():
            s.add_all(
                [
                    UserData(id=1, username="u1", full_name="U1", is_bot=False, is_real_user=True, is_married=True),
                    UserData(id=2, username="u2", full_name="U2", is_bot=True, is_real_user=False, is_married=False),
                    UserData(id=3, username="u3", full_name="U3", is_bot=False, is_real_user=True, is_bot_global_admin=True),
                    AffectionHistogram(bucket=0, cnt=1),
                    AffectionHistogram(bucket=10, cnt=2),
                ]
            )

    pct = await aff_db._get_affection_percentile_fast(20)  # bucket 10
    assert abs(pct - ((1 + 2 * 0.5) / 3)) < 1e-6

    stats_db._stats_cache = None
    st = await stats_db.get_panel_stats()
    assert st["users"] == 3
    assert st["dashboard"]["user_structure"]["bots"] == 1
    assert st["dashboard"]["user_structure"]["married_users"] == 1
    assert st["dashboard"]["user_structure"]["global_admins"] == 1
    assert st["dashboard"]["user_structure"]["real_users"] == 2


async def test_large_chat_waifu_window_and_random_quote(temp_db):
    import sqlalchemy as sa
    from kmua.database import quote as quote_db
    from kmua.database.models import ChatData, Quote, UserChatAssociation

    async with temp_db() as s:
        async with s.begin():
            s.add(ChatData(id=-10099, title="Big Group"))
            await s.execute(
                sa.insert(UserData),
                [
                    {
                        "id": i,
                        "username": f"u{i}",
                        "full_name": f"User {i}",
                        "is_bot": False,
                        "is_married": False,
                        "is_real_user": True,
                        "is_bot_global_admin": False,
                        "is_blocked": False,
                        "waifu_mention": False,
                        "config": {},
                    }
                    for i in range(1, 101)
                ],
            )
            await s.execute(
                sa.insert(UserChatAssociation),
                [{"user_id": i, "chat_id": -10099, "is_bot_admin": False} for i in range(1, 101)],
            )
            await s.execute(
                sa.insert(Quote),
                [
                    {
                        "link": f"https://t.me/c/99/{i}",
                        "chat_id": -10099,
                        "user_id": i,
                        "qer_id": 1,
                        "message_id": i,
                        "text": f"quote {i}",
                    }
                    for i in range(1, 21)
                ],
            )
        u1 = await s.get(UserData, 1)
        c1 = await s.get(ChatData, -10099)

    picked_waifu = await assoc_db.take_waifu_for_user_in_chat(u1, c1)
    assert picked_waifu is not None and picked_waifu.id != 1

    picked_quote = await quote_db.get_chat_random_quote(-10099, with_text=True)
    assert picked_quote is not None and picked_quote.chat_id == -10099


async def test_avatar_permanent_error_and_no_photo_backoff(monkeypatch):
    import pyrogram.errors
    from kmua.common import avatar as avatar_mod

    avatar_mod._avatar_refresh_backoff_until.clear()
    calls = 0

    async def fake_get_chat(chat_id, *_args, **_kwargs):
        nonlocal calls
        calls += 1
        if chat_id == 111:
            raise pyrogram.errors.PeerIdInvalid()
        return SimpleNamespace(photo=None)

    monkeypatch.setattr(avatar_mod.client, "get_chat", fake_get_chat)

    # Permanent peer error returns None without raising and caches backoff.
    res1 = await avatar_mod._get_avatar_bytes(111, big=True, force_refresh=True)
    res2 = await avatar_mod._get_avatar_bytes(111, big=True, force_refresh=True)
    assert res1 == (None, False) and res2 == (None, False)
    assert calls == 1

    # No-photo user also backs off instead of calling get_chat repeatedly.
    res3 = await avatar_mod._get_avatar_bytes(222, big=True, force_refresh=True)
    res4 = await avatar_mod._get_avatar_bytes(222, big=True, force_refresh=True)
    assert res3 == (None, False) and res4 == (None, False)
    assert calls == 2


def test_uvloop_not_installed_in_main():
    from pathlib import Path

    main_src = Path("/root/workdir/kmua-bot/kmua/__main__.py").read_text(encoding="utf-8")
    assert "uvloop" not in main_src
