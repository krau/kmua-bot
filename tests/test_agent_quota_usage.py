from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import database
from kmua.common.memory_store import memttlcache
from kmua.config import app_config
from kmua.database import agent_quota as agent_quota_db
from kmua.database import chat as chat_db
from kmua.database import chat_policy as chat_policy_db
from kmua.database import db as db_mod
from kmua.database import user as user_db
from kmua.database.agent_quota import (
    CREDIT_REASON_ADMIN,
    CREDIT_REASON_USAGE,
    SCOPE_CHAT,
    get_balance_spent,
)
from kmua.database.models import (
    AgentCreditLedger,
    Base,
    ChatData,
    ChatPolicy,
    UserChatAssociation,
    UserConfig,
    UserData,
)
from kmua.plugins.agent import billing, quota


async def test_balance_spent_counts_only_usage_deductions_for_the_account_day() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            """
            CREATE TABLE agent_credit_ledger (
                id INTEGER PRIMARY KEY,
                scope VARCHAR(16) NOT NULL,
                scope_id BIGINT NOT NULL,
                delta BIGINT NOT NULL,
                balance_after BIGINT NOT NULL,
                reason VARCHAR(32) NOT NULL,
                ref VARCHAR(128),
                created_at DATETIME NOT NULL
            )
            """
        )

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    day = date(2026, 11, 25)
    start = datetime(2026, 11, 25, tzinfo=UTC)
    async with session_factory() as session:
        session.add_all(
            [
                AgentCreditLedger(
                    scope=SCOPE_CHAT,
                    scope_id=1,
                    delta=-200,
                    balance_after=9_800,
                    reason=CREDIT_REASON_USAGE,
                    created_at=start,
                ),
                AgentCreditLedger(
                    scope=SCOPE_CHAT,
                    scope_id=1,
                    delta=-150,
                    balance_after=9_650,
                    reason=CREDIT_REASON_USAGE,
                    created_at=start + timedelta(hours=1),
                ),
                AgentCreditLedger(
                    scope=SCOPE_CHAT,
                    scope_id=1,
                    delta=500,
                    balance_after=10_150,
                    reason=CREDIT_REASON_ADMIN,
                    created_at=start + timedelta(hours=2),
                ),
                AgentCreditLedger(
                    scope=SCOPE_CHAT,
                    scope_id=1,
                    delta=-900,
                    balance_after=9_250,
                    reason=CREDIT_REASON_USAGE,
                    created_at=start - timedelta(seconds=1),
                ),
                AgentCreditLedger(
                    scope=SCOPE_CHAT,
                    scope_id=2,
                    delta=-50,
                    balance_after=9_950,
                    reason=CREDIT_REASON_USAGE,
                    created_at=start,
                ),
            ]
        )
        await session.commit()

        assert await get_balance_spent(SCOPE_CHAT, 1, day, session=session) == 350

    await engine.dispose()


@pytest.fixture
async def quota_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    for mod in (db_mod, user_db, chat_db, chat_policy_db, agent_quota_db):
        if hasattr(mod, "AsyncSessionFactory"):
            monkeypatch.setattr(mod, "AsyncSessionFactory", session_factory)

    await memttlcache.cache.clear()
    yield session_factory
    await memttlcache.cache.clear()
    await engine.dispose()


def test_dynamic_user_free_limit_tiers(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_quota_free_daily_credits", 300)
    monkeypatch.setattr(app_config, "agent_quota_dynamic_user_enabled", True)

    assert quota.compute_user_free_daily_limit(-50) == 75
    assert quota.compute_user_free_daily_limit(-21) == 75
    assert quota.compute_user_free_daily_limit(-20) == 150
    assert quota.compute_user_free_daily_limit(0) == 150
    assert quota.compute_user_free_daily_limit(19) == 150
    assert quota.compute_user_free_daily_limit(20) == 300
    assert quota.compute_user_free_daily_limit(99) == 300
    assert quota.compute_user_free_daily_limit(100) == 450
    assert quota.compute_user_free_daily_limit(299) == 450
    assert quota.compute_user_free_daily_limit(300) == 600
    assert quota.compute_user_free_daily_limit(1500) == 600

    monkeypatch.setattr(app_config, "agent_quota_dynamic_user_enabled", False)
    assert quota.compute_user_free_daily_limit(0) == 300
    assert quota.compute_user_free_daily_limit(500) == 300

    monkeypatch.setattr(app_config, "agent_quota_free_daily_credits", 0)
    assert quota.compute_user_free_daily_limit(0) is None


def test_dynamic_chat_free_limit_formula_and_policy_override(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "agent_quota_chat_free_daily_credits", 600)
    monkeypatch.setattr(app_config, "agent_quota_dynamic_chat_enabled", True)
    monkeypatch.setattr(app_config, "agent_quota_chat_min_active_members", 5)
    monkeypatch.setattr(app_config, "agent_quota_chat_active_scale", 120.0)
    monkeypatch.setattr(app_config, "agent_quota_chat_min_credits", 200)
    monkeypatch.setattr(app_config, "agent_quota_chat_max_credits", 2500)

    default_policy = ChatPolicy()
    # Small/shell groups (<5 active real members) get 0 free pool.
    assert quota.compute_chat_free_daily_limit(default_policy, 0) == 0
    assert quota.compute_chat_free_daily_limit(default_policy, 1) == 0
    assert quota.compute_chat_free_daily_limit(default_policy, 4) == 0

    # Active groups scale sublinearly and cap at max_credits.
    assert quota.compute_chat_free_daily_limit(default_policy, 5) == 268
    assert quota.compute_chat_free_daily_limit(default_policy, 50) == 849
    assert quota.compute_chat_free_daily_limit(default_policy, 500) == 2500

    # Operator override in ChatPolicy always wins.
    override_policy = ChatPolicy(agent_quota_daily_credits=8000)
    assert quota.compute_chat_free_daily_limit(override_policy, 1) == 8000

    # Global disable (0) disables dynamic pool when no override is set.
    monkeypatch.setattr(app_config, "agent_quota_chat_free_daily_credits", 0)
    assert quota.compute_chat_free_daily_limit(default_policy, 100) == 0
    assert quota.compute_chat_free_daily_limit(override_policy, 100) == 8000


async def test_count_chat_active_real_members_filters_bots_channels_and_stale(
    quota_db,
) -> None:
    now = datetime.now(UTC)
    recent = now - timedelta(days=3)
    stale = now - timedelta(days=30)
    chat_id = -100999

    async with quota_db() as session:
        session.add(ChatData(id=chat_id, title="Active Group"))
        session.add_all(
            [
                # 1. Active real user (recent UserData.updated_at, stale assoc)
                UserData(
                    id=1,
                    full_name="real1",
                    is_real_user=True,
                    is_bot=False,
                    updated_at=recent,
                ),
                # 2. Active real user (stale UserData, recent assoc)
                UserData(
                    id=2,
                    full_name="real2",
                    is_real_user=True,
                    is_bot=False,
                    updated_at=stale,
                ),
                # 3. Stale real user (both stale -> excluded)
                UserData(
                    id=3,
                    full_name="stale",
                    is_real_user=True,
                    is_bot=False,
                    updated_at=stale,
                ),
                # 4. Bot (excluded)
                UserData(
                    id=4,
                    full_name="bot",
                    is_real_user=True,
                    is_bot=True,
                    updated_at=recent,
                ),
                # 5. Non-real user (excluded)
                UserData(
                    id=5,
                    full_name="nonreal",
                    is_real_user=False,
                    is_bot=False,
                    updated_at=recent,
                ),
                # 6. Channel pseudo user id < 0 (excluded)
                UserData(
                    id=-1001,
                    full_name="chan",
                    is_real_user=True,
                    is_bot=False,
                    updated_at=recent,
                ),
            ]
        )
        session.add_all(
            [
                UserChatAssociation(user_id=1, chat_id=chat_id, updated_at=stale),
                UserChatAssociation(user_id=2, chat_id=chat_id, updated_at=recent),
                UserChatAssociation(user_id=3, chat_id=chat_id, updated_at=stale),
                UserChatAssociation(user_id=4, chat_id=chat_id, updated_at=recent),
                UserChatAssociation(user_id=5, chat_id=chat_id, updated_at=recent),
                UserChatAssociation(user_id=-1001, chat_id=chat_id, updated_at=recent),
            ]
        )
        await session.commit()

    assert await database.count_chat_active_real_members(chat_id, days=14) == 2


async def test_chat_pool_per_user_borrow_cap_and_system_reserve(
    quota_db, monkeypatch
) -> None:
    monkeypatch.setattr(app_config, "owners", [])
    monkeypatch.setattr(app_config, "agent_quota_free_daily_credits", 300)
    monkeypatch.setattr(app_config, "agent_quota_dynamic_user_enabled", True)
    monkeypatch.setattr(app_config, "agent_quota_chat_free_daily_credits", 600)
    monkeypatch.setattr(app_config, "agent_quota_dynamic_chat_enabled", True)
    monkeypatch.setattr(app_config, "agent_quota_chat_system_reserve_ratio", 0.2)
    monkeypatch.setattr(app_config, "agent_quota_chat_system_reserve_max", 200)
    monkeypatch.setattr(app_config, "agent_quota_chat_per_user_borrow_ratio", 0.25)

    chat_id = -100123456
    now = datetime.now(UTC)

    async with quota_db() as session:
        session.add(ChatData(id=chat_id, title="Big Active Group"))
        # User A & User B: regular tier (affection=30 -> 300 personal free)
        session.add(
            UserData(
                id=101,
                full_name="Alice",
                config=UserConfig(affection=30).to_dict(),
                updated_at=now,
            )
        )
        session.add(
            UserData(
                id=102,
                full_name="Bob",
                config=UserConfig(affection=30).to_dict(),
                updated_at=now,
            )
        )
        # Seed explicit 1200 chat policy (reserve=200 -> member pool=1000, borrow cap=300)
        await session.commit()

    await database.set_chat_policy(chat_id, ChatPolicy(agent_quota_daily_credits=1200))

    alice = quota.Subject(user_id=101, chat_id=chat_id, in_group=True)
    bob = quota.Subject(user_id=102, chat_id=chat_id, in_group=True)
    system_task = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)

    # Alice spends her 300 personal + 300 borrowed from chat pool (hitting her 300 borrow cap).
    await quota.settle_metered(
        alice,
        billing.BillingUsage(
            input_tokens=600_000,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            credits=600,
        ),
    )

    alice_state = await quota.get_state(alice)
    assert alice_state.user is not None
    assert alice_state.user.free_limit_credits == 300
    assert alice_state.user.free_used_credits == 300
    assert alice_state.chat is not None
    assert alice_state.chat.free_limit_credits == 1200
    assert alice_state.chat.free_used_credits == 300
    assert alice_state.chat_borrow_used == 300
    assert alice_state.chat_borrow_limit == 300
    assert alice_state.exhausted is True
    assert await quota.can_start(alice) is False
    assert "300/300" in quota.status_text(alice_state, "zh-CN")

    # Bob is unaffected by Alice hitting her borrow cap.
    assert await quota.can_start(bob) is True

    # Drain the chat pool up to the member cap (1000 of 1200, leaving 200 system reserve).
    day = database.utc_day()
    await database.spend_free(SCOPE_CHAT, chat_id, day, 1000, 700)

    # Bob spends his own 300 personal free quota; chat pool is now at 1000 (reserve boundary).
    await quota.settle_metered(
        bob,
        billing.BillingUsage(
            input_tokens=300_000,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            credits=300,
        ),
    )
    assert await quota.can_start(bob) is False

    # Group-level system task (user_id=None) can still use the reserved 200 credits.
    assert await quota.can_start(system_task) is True
    await quota.settle_metered(
        system_task,
        billing.BillingUsage(
            input_tokens=200_000,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            credits=200,
        ),
    )
    assert await quota.can_start(system_task) is False
    sys_state = await quota.get_state(system_task)
    assert sys_state.chat is not None
    assert sys_state.chat.free_used_credits == 1200
