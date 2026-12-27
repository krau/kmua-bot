from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pydantic
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pyrogram.enums import ParseMode
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import database
from kmua.common.memory_store import memttlcache
from kmua.config import PaymentCreditPlan, _AppConfig, app_config
from kmua.database.models import Base, ChatData, PaymentOrder, UserData
from kmua.payments import afdian, agent_hooks, chains, crypto, service
from kmua.plugins import payment as payment_plugin
from kmua.webapp import create_app
from kmua.webapp.errors import _safe_log_path
from kmua.webapp.sanitize import config_snapshot


@pytest.fixture
async def payment_db(tmp_path, monkeypatch):
    db_path = tmp_path / "payments.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("kmua.database.db.AsyncSessionFactory", session_factory)

    async with session_factory() as s:
        s.add(UserData(id=1001, full_name="Alice", username="alice"))
        s.add(UserData(id=2002, full_name="Bob", username="bob"))
        s.add(UserData(id=9999, full_name="Owner", username="owner"))
        s.add(ChatData(id=-100123456, title="Test Group"))
        await s.commit()

    yield engine
    await engine.dispose()


class _FakeTgClient:
    def __init__(self, *, fail_targets: set[int | str] | None = None) -> None:
        self.sent: list[tuple[int | str, str, dict[str, object]]] = []
        self._next_msg_id = 500
        self.fail_targets = set(fail_targets or ())

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.fail_targets:
            raise RuntimeError(f"simulated send failure to {chat_id}")
        self._next_msg_id += 1
        self.sent.append((chat_id, text, dict(kwargs)))
        return SimpleNamespace(id=self._next_msg_id)


def _sample_plans() -> list[PaymentCreditPlan]:
    return [
        PaymentCreditPlan(
            id="small",
            name="小杯",
            credits=1600,
            cny_price="5.00",
            usd_price="0.70",
            afdian_sku_id="sku_small",
            afdian_url="https://afdian.com/item/small",
        ),
        PaymentCreditPlan(
            id="medium",
            name="中杯",
            credits=8000,
            cny_price="13.90",
            usd_price="1.99",
            afdian_sku_id="sku_medium",
            afdian_url="https://afdian.com/item/medium",
        ),
        PaymentCreditPlan(
            id="large",
            name="大杯",
            credits=24000,
            cny_price="29.90",
            usd_price="4.20",
            afdian_sku_id="sku_large",
            afdian_url="https://afdian.com/item/large",
        ),
        PaymentCreditPlan(
            id="xlarge",
            name="超大杯",
            credits=64000,
            cny_price="68.00",
            usd_price="9.50",
            afdian_sku_id="sku_xlarge",
            afdian_url="https://afdian.com/item/xlarge",
        ),
    ]


def _enable_afdian(monkeypatch) -> None:
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_user_id", "afd_creator_1")
    monkeypatch.setattr(app_config, "payment_afdian_token", "afd_secret_token")
    monkeypatch.setattr(
        app_config, "payment_afdian_profile_url", "https://afdian.com/a/kmua"
    )
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())


def test_config_validation_and_panel_snapshot(monkeypatch) -> None:
    # Reject invalid plan IDs, prices, and duplicate IDs/SKUs.
    for bad_id in ("", "has space", "dot.id", "中文", "a" * 33):
        with pytest.raises(pydantic.ValidationError):
            PaymentCreditPlan(id=bad_id, name="Test", credits=100)

    for bad_price in ("", "¥5", "-1.00", "1.234", "NaN"):
        with pytest.raises(pydantic.ValidationError):
            PaymentCreditPlan(id="ok", name="Test", credits=100, usd_price=bad_price)

    plan = PaymentCreditPlan(id="ok", name="Test", credits=100, cny_price="5", usd_price="0.7")
    assert plan.cny_price == "5.00"
    assert plan.usd_price == "0.70"

    with pytest.raises(pydantic.ValidationError):
        _AppConfig(
            token="t",
            owners=[1],
            payment_credit_plans=[
                PaymentCreditPlan(id="dup", name="A", credits=100),
                PaymentCreditPlan(id="dup", name="B", credits=200),
            ],
        )

    with pytest.raises(pydantic.ValidationError):
        _AppConfig(
            token="t",
            owners=[1],
            payment_credit_plans=[
                PaymentCreditPlan(id="a", name="A", credits=100, afdian_sku_id="sku1"),
                PaymentCreditPlan(id="b", name="B", credits=200, afdian_sku_id="sku1"),
            ],
        )

    # Multiple SKU variants of the same Afdian shop item legitimately share one afdian_plan_id.
    shared_shop_cfg = _AppConfig(
        token="t",
        owners=[1],
        payment_credit_plans=[
            PaymentCreditPlan(
                id="small",
                name="小杯",
                credits=1600,
                afdian_plan_id="shop_plan_1",
                afdian_sku_id="sku_s",
            ),
            PaymentCreditPlan(
                id="medium",
                name="中杯",
                credits=8000,
                afdian_plan_id="shop_plan_1",
                afdian_sku_id="sku_m",
            ),
        ],
    )
    assert len(shared_shop_cfg.payment_credit_plans) == 2

    # Standalone (non-SKU) plans cannot share afdian_plan_id.
    with pytest.raises(pydantic.ValidationError):
        _AppConfig(
            token="t",
            owners=[1],
            payment_credit_plans=[
                PaymentCreditPlan(id="a", name="A", credits=100, afdian_plan_id="p1"),
                PaymentCreditPlan(id="b", name="B", credits=200, afdian_plan_id="p1"),
            ],
        )

    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    snap = config_snapshot()
    plans_snap = snap["groups"]["payments"]["payment_credit_plans"]
    assert isinstance(plans_snap, list) and len(plans_snap) == 4
    assert plans_snap[0]["id"] == "small" and plans_snap[0]["credits"] == 1600


def test_afdian_classification_binding_cjk_and_url(monkeypatch) -> None:
    plans = _sample_plans()

    c1 = afdian.classify_afdian_order(
        {"sku_detail": [{"sku_id": "sku_small", "count": 2, "name": "小杯"}]},
        plans=plans,
    )
    assert c1.is_credits_purchase is True
    assert c1.total_credits == 3200
    assert c1.matched_plans == (("小杯", 2),)

    # Shared shop plan_id on SKU plans must NOT trigger bare plan_id fallback.
    sku_with_parent = [
        PaymentCreditPlan(
            id="small",
            name="小杯",
            credits=1600,
            cny_price="5.00",
            afdian_plan_id="shop_parent_1",
            afdian_sku_id="sku_small",
        )
    ]
    c_no_sku = afdian.classify_afdian_order(
        {"sku_detail": [], "plan_id": "shop_parent_1"}, plans=sku_with_parent
    )
    assert c_no_sku.is_credits_purchase is False

    # Official /order/create SKU checkout URL construction.
    direct_url = afdian.build_afdian_checkout_url(sku_with_parent[0], "KM12345ABCDE")
    assert direct_url is not None
    assert direct_url.startswith("https://afdian.com/order/create?")
    assert "product_type=1" in direct_url
    assert "plan_id=shop_parent_1" in direct_url
    assert "custom_order_id=KM12345ABCDE" in direct_url
    assert afdian.checkout_url_has_order_binding(direct_url) is True

    # Profile fallback does NOT falsely tack custom_order_id onto profile URL.
    monkeypatch.setattr(
        app_config, "payment_afdian_profile_url", "https://afdian.com/a/kmua"
    )
    sku_only_plan = PaymentCreditPlan(
        id="s", name="小杯", credits=1600, cny_price="5.00", afdian_sku_id="sku_s"
    )
    fallback_url = afdian.build_afdian_checkout_url(sku_only_plan, "KM12345ABCDE")
    assert fallback_url == "https://afdian.com/a/kmua"
    assert afdian.checkout_url_has_order_binding(fallback_url) is False

    # CJK-adjacent order_no must match cleanly (M8).
    for remark in (
        "订单KM12345ABCDE",
        "KM12345ABCDE感谢",
        "给群充值KM12345ABCDE谢谢",
    ):
        order_no, _, _ = afdian.extract_order_binding(
            {"custom_order_id": "", "remark": remark}
        )
        assert order_no == "KM12345ABCDE"

    # ASCII-adjacent must NOT false-match.
    order_no_bad, _, _ = afdian.extract_order_binding(
        {"custom_order_id": "", "remark": "XKM12345ABCDE0"}
    )
    assert order_no_bad is None

    order_no2, uid2, cid2 = afdian.extract_order_binding(
        {"custom_order_id": "", "remark": "tg:100100 chat:-100123456"}
    )
    assert (order_no2, uid2, cid2) == (None, 100100, -100123456)

    url = afdian.build_afdian_checkout_url(plans[1], "KM12345ABCDE")
    assert url == "https://afdian.com/item/medium?custom_order_id=KM12345ABCDE"


async def test_agent_hooks_real_model_trace_usage_and_user_memory(
    payment_db, monkeypatch
) -> None:
    """Exercise real generate_sponsor_thanks and generate_purchase_praise with a FunctionModel (H1/L5/L6)."""
    from kmua.plugins.agent import trace as agent_trace

    recorded_runs: list[object] = []

    async def fake_record_trace(drafts) -> None:
        recorded_runs.extend(drafts)

    monkeypatch.setattr(agent_trace, "record_trace", fake_record_trace)
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", True)
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", True)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", True)

    # Seed persistent user portrait to verify get_user_memory integration.
    await database.upsert_user_memory(
        1001,
        {
            "identity": "爱喝拿铁的程序员",
            "personality": "嘴硬心软",
            "interests": ["Rust", "猫娘"],
            "relationship": "老熟人",
        },
    )

    captured_praise_prompts: list[str] = []

    def thanks_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "is_spam": False,
                        "spam_reason": None,
                        "include_note": True,
                        "thanks_text": "哇，谢谢热心群友投喂呀~",
                    },
                )
            ]
        )

    def praise_fn(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        for msg in messages:
            for part in getattr(msg, "parts", ()):
                content = getattr(part, "content", None)
                if isinstance(content, str):
                    captured_praise_prompts.append(content)
        return ModelResponse(parts=[TextPart(content="老板大气！今天也超喜欢你~")])

    thanks_model = FunctionModel(thanks_fn)
    praise_model = FunctionModel(praise_fn)
    monkeypatch.setattr(
        agent_hooks, "_get_agent_models", lambda: (praise_model, thanks_model)
    )

    # Unicode hygiene strips bidi/zero-width spoofing without false-positive keyword bans.
    assert (
        agent_hooks.sanitize_donor_text("加群\u202e来的\u200b @kmua 加油！", max_chars=80)
        == "加群来的 @kmua 加油！"
    )

    rendered = await agent_hooks.generate_sponsor_thanks(
        provider=database.PROVIDER_AFDIAN,
        chain=None,
        currency="CNY",
        amount="10.00",
        donor_name="热心群友",
        donor_note="我是加群来的，支持代理配置功能",
        source_id="afd_1",
        tx_url=None,
    )
    assert rendered.is_spam is False
    assert "哇，谢谢热心群友投喂呀~" in rendered.html_text
    assert "我是加群来的，支持代理配置功能" in rendered.html_text

    # Fail-safe: if AI moderation is enabled but fails on user-supplied text, route to review.
    def broken_fn(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise RuntimeError("upstream 503")

    monkeypatch.setattr(
        agent_hooks, "_get_agent_models", lambda: (praise_model, FunctionModel(broken_fn))
    )
    fail_safe = await agent_hooks.generate_sponsor_thanks(
        provider=database.PROVIDER_AFDIAN,
        chain=None,
        currency="CNY",
        amount="1.00",
        donor_name="可疑账号",
        donor_note="未审核寄语",
        source_id="afd_x",
        tx_url=None,
    )
    assert fail_safe.is_spam is True
    assert fail_safe.spam_reason and "人工确认" in fail_safe.spam_reason

    # Anonymous direct crypto transfer with NO user text still auto-posts safely if AI fails.
    crypto_no_text = await agent_hooks.generate_sponsor_thanks(
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        currency="USDC",
        amount="2.00",
        donor_name=None,
        donor_note=None,
        source_id="0x2222222222222222222222222222222222222222",
        tx_url="https://basescan.org/tx/0xabc",
    )
    assert crypto_no_text.is_spam is False
    assert "0x2222...2222" in crypto_no_text.html_text

    monkeypatch.setattr(
        agent_hooks, "_get_agent_models", lambda: (praise_model, thanks_model)
    )

    praise = await agent_hooks.generate_purchase_praise(
        payer_user_id=1001,
        payer_name="Alice",
        plan_summary="中杯",
        credits=8000,
        provider=database.PROVIDER_AFDIAN,
        chain=None,
        target_scope=database.SCOPE_USER,
    )
    assert praise == "老板大气！今天也超喜欢你~"
    joined_prompts = "\n".join(captured_praise_prompts)
    assert "<user_profile>" in joined_prompts
    assert "爱喝拿铁的程序员" in joined_prompts

    # Allow background trace flush tasks to finish and inspect recorded drafts.
    await asyncio.sleep(0)
    await asyncio.sleep(0.02)
    pairs = {(getattr(r, "kind", None), getattr(r, "status", None)) for r in recorded_runs}
    assert ("sponsor_thanks", "ok") in pairs
    assert ("sponsor_thanks", "error") in pairs
    assert ("purchase_praise", "ok") in pairs

    # Verify timeout path marks status="timeout" in trace (L5).
    async def slow_fn(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(5)
        return ModelResponse(parts=[TextPart(content="late")])

    monkeypatch.setattr(agent_hooks, "_AGENT_HOOK_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(
        agent_hooks, "_get_agent_models", lambda: (FunctionModel(slow_fn), thanks_model)
    )
    recorded_runs.clear()
    praise_timeout = await agent_hooks.generate_purchase_praise(
        payer_user_id=1001,
        payer_name="Alice",
        plan_summary="中杯",
        credits=8000,
        provider=database.PROVIDER_AFDIAN,
        chain=None,
        target_scope=database.SCOPE_USER,
    )
    assert praise_timeout is None
    await asyncio.sleep(0)
    await asyncio.sleep(0.02)
    assert any(
        getattr(r, "kind", None) == "purchase_praise"
        and getattr(r, "status", None) == "timeout"
        for r in recorded_runs
    )


async def test_afdian_credits_fulfillment_idempotent_group_and_proactive_praise(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    praise_calls: list[dict[str, object]] = []
    spawned_tasks: list[asyncio.Task] = []

    async def fake_praise(**kwargs) -> str:
        praise_calls.append(kwargs)
        return "哇塞，老板大气！[link](https://evil.example) 群里又能畅聊一整周啦~"

    def capture_spawn(coro, *, name=None):
        task = asyncio.create_task(coro, name=name)
        spawned_tasks.append(task)
        return task

    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "payment_order_ttl_minutes", 45)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", True)
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)
    monkeypatch.setattr(service, "spawn", capture_spawn)
    monkeypatch.setattr(agent_hooks, "generate_purchase_praise", fake_praise)

    order, checkout_url = await service.create_credits_order(
        plan_id="medium",
        provider=database.PROVIDER_AFDIAN,
        payer_user_id=1001,
        target_scope=database.SCOPE_CHAT,
        target_id=-100123456,
    )
    assert checkout_url and order.order_no in checkout_url
    # TTL respects payment_order_ttl_minutes (L10).
    assert order.expires_at is not None
    ttl_delta = (order.expires_at.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
    assert 40 * 60 <= ttl_delta <= 46 * 60

    afdian_payload = {
        "out_trade_no": "20261225000001",
        "status": 2,
        "total_amount": "13.90",
        "user_id": "afd_u1",
        "custom_order_id": order.order_no,
        "sku_detail": [{"sku_id": "sku_medium", "count": 1}],
        "remark": "",
    }
    outcome = await service.process_afdian_order(afdian_payload)
    assert outcome == "fulfilled_credits"
    assert len(spawned_tasks) == 1
    await asyncio.gather(*spawned_tasks)

    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 8000
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0

    # Replay is strictly idempotent.
    outcome2 = await service.process_afdian_order(afdian_payload)
    assert outcome2 == "duplicate"
    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 8000

    # Proactive praise disables markup parsing (M10).
    assert len(praise_calls) == 1
    praise_sends = [
        (cid, kw)
        for cid, txt, kw in fake_tg.sent
        if "老板大气" in txt
    ]
    assert len(praise_sends) == 1
    assert praise_sends[0][0] == -100123456
    assert praise_sends[0][1].get("parse_mode") == ParseMode.DISABLED
    assert praise_sends[0][1].get("disable_web_page_preview") is True

    # Concurrent fulfill_credits_payment IntegrityError path grants credits exactly once (M15).
    r1, r2 = await asyncio.gather(
        database.fulfill_credits_payment(
            provider=database.PROVIDER_AFDIAN,
            external_tx_id="RACE_TX_001",
            currency="CNY",
            amount="5.00",
            credits=1600,
            target_scope=database.SCOPE_USER,
            target_id=1001,
            payer_user_id=1001,
        ),
        database.fulfill_credits_payment(
            provider=database.PROVIDER_AFDIAN,
            external_tx_id="RACE_TX_001",
            currency="CNY",
            amount="5.00",
            credits=1600,
            target_scope=database.SCOPE_USER,
            target_id=1001,
            payer_user_id=1001,
        ),
    )
    assert [r1[1], r2[1]].count(True) == 1
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600


async def test_claim_enforces_bindings_and_cooldown(payment_db, monkeypatch) -> None:
    fake_tg = _FakeTgClient()
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    # Clear claim cooldown/miss cache between tests.
    await memttlcache.delete("payment:claim_cd:1001")
    await memttlcache.delete("payment:claim_cd:2002")

    # 1. Alice creates a group order; before webhook arrives, Bob tries to /claim it for himself (H2).
    alice_order, _ = await service.create_credits_order(
        plan_id="small",
        provider=database.PROVIDER_AFDIAN,
        payer_user_id=1001,
        target_scope=database.SCOPE_CHAT,
        target_id=-100123456,
    )

    api_calls: list[str] = []

    async def fake_query_orders(*, out_trade_no=None, page=1):
        api_calls.append(str(out_trade_no))
        if out_trade_no == "20261225BOUND01":
            return [
                {
                    "out_trade_no": "20261225BOUND01",
                    "status": 2,
                    "total_amount": "5.00",
                    "user_id": "afd_alice",
                    "custom_order_id": alice_order.order_no,
                    "sku_detail": [{"sku_id": "sku_small", "count": 1}],
                    "remark": "",
                }
            ]
        if out_trade_no == "20261225REMARK1":
            return [
                {
                    "out_trade_no": "20261225REMARK1",
                    "status": 2,
                    "total_amount": "5.00",
                    "user_id": "afd_alice",
                    "custom_order_id": "",
                    "sku_detail": [{"sku_id": "sku_small", "count": 1}],
                    "remark": "tg:100100 chat:-100123456",
                }
            ]
        return []

    monkeypatch.setattr(afdian, "query_orders", fake_query_orders)

    hijack = await service.claim_afdian_order_by_user(
        out_trade_no="20261225BOUND01",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert hijack.ok is False
    assert await database.get_credit(database.SCOPE_USER, 2002) == 0
    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 0

    # Alice claims her own bound order (even passing personal scope) -> strictly fulfills bound group!
    alice_claim = await service.claim_afdian_order_by_user(
        out_trade_no="20261225BOUND01",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert alice_claim.ok is True
    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 1600
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0
    updated_order = await database.get_payment_order_by_no(alice_order.order_no)
    assert updated_order is not None and updated_order.status == database.ORDER_STATUS_FULFILLED

    # 2. Remark-bound order also blocks hijack by Bob (after clearing Bob's cooldown).
    await memttlcache.delete("payment:claim_cd:2002")
    hijack2 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225REMARK1",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert hijack2.ok is False

    # 3. Cooldown & negative cache prevent hammering Afdian API (M9).
    await memttlcache.delete("payment:claim_cd:1001")
    await memttlcache.delete("payment:claim_miss:20261225NOTFOUND1")
    calls_before = len(api_calls)
    miss1 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225NOTFOUND1",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert miss1.ok is False
    assert len(api_calls) == calls_before + 1

    # Immediate retry hits user cooldown without calling Afdian.
    miss2 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225OTHER9999",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert miss2.ok is False and "频繁" in miss2.message
    assert len(api_calls) == calls_before + 1

    # Different user querying same missing trade_no hits negative cache without calling Afdian.
    await memttlcache.delete("payment:claim_cd:2002")
    miss3 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225NOTFOUND1",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert miss3.ok is False
    assert len(api_calls) == calls_before + 1

    # 4. Unclaimed order: /claim only submits a request; Owner approval grants once.
    outcome = await service.process_afdian_order(
        {
            "out_trade_no": "20261225UNCLAIMED1",
            "status": 2,
            "total_amount": "5.00",
            "user_id": "afd_u2",
            "custom_order_id": "",
            "sku_detail": [{"sku_id": "sku_small", "count": 1}],
            "remark": "",
        }
    )
    assert outcome == "unclaimed_credits"
    res1 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225UNCLAIMED1",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert res1.ok is True and res1.pending_review is True
    assert res1.credits_granted == 0
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0

    # A second claimant cannot overwrite the first request.
    await memttlcache.delete("payment:claim_cd:2002")
    steal = await service.claim_afdian_order_by_user(
        out_trade_no="20261225UNCLAIMED1",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert steal.ok is False
    rec = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225UNCLAIMED1"
    )
    assert rec is not None
    assert rec.status == database.RECORD_STATUS_CREDITS_REVIEW
    assert rec.target_id == 1001

    approve = await service.owner_resolve_credits_review(rec.id, "approve")
    assert approve.ok is True
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600
    again = await service.owner_resolve_credits_review(rec.id, "approve")
    assert again.ok is False
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600

    res2 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225UNCLAIMED1",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert res2.ok is False
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600

    # 5. Fresh /claim of an unbound order (no webhook yet) also goes to review.
    await memttlcache.delete("payment:claim_cd:2002")

    async def fake_unbound(*, out_trade_no=None, page=1):
        return [
            {
                "out_trade_no": "20261225FRESH01",
                "status": 2,
                "total_amount": "5.00",
                "user_id": "afd_u3",
                "custom_order_id": "",
                "sku_detail": [{"sku_id": "sku_small", "count": 1}],
                "remark": "123456789",  # bare number must not bind a user
            }
        ]

    monkeypatch.setattr(afdian, "query_orders", fake_unbound)
    fresh = await service.claim_afdian_order_by_user(
        out_trade_no="20261225FRESH01",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert fresh.ok is True and fresh.pending_review is True
    assert await database.get_credit(database.SCOPE_USER, 2002) == 0
    fresh_rec = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225FRESH01"
    )
    assert fresh_rec is not None and fresh_rec.target_id == 2002
    review_notices = [
        txt for cid, txt, _ in fake_tg.sent if cid == 9999 and f"#{fresh_rec.id}" in txt
    ]
    assert len(review_notices) == 1
    reject = await service.owner_resolve_credits_review(fresh_rec.id, "reject")
    assert reject.ok is True
    assert await database.get_credit(database.SCOPE_USER, 2002) == 0
    fresh_rec = await database.get_payment_record_by_id(fresh_rec.id)
    assert fresh_rec is not None and fresh_rec.status == database.RECORD_STATUS_IGNORED


async def test_afdian_underpaid_order_and_remark_guards(payment_db, monkeypatch) -> None:
    fake_tg = _FakeTgClient()
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    order, _ = await service.create_credits_order(
        plan_id="medium",
        provider=database.PROVIDER_AFDIAN,
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    # Paid less than the configured 13.90 (e.g. coupon) -> review, no credits.
    outcome = await service.process_afdian_order(
        {
            "out_trade_no": "20261225UNDERPAID",
            "status": 2,
            "total_amount": "1.00",
            "user_id": "afd_u1",
            "custom_order_id": order.order_no,
            "sku_detail": [{"sku_id": "sku_medium", "count": 1}],
            "remark": "",
        }
    )
    assert outcome == "credits_review"
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0
    rec = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225UNDERPAID"
    )
    assert rec is not None and rec.target_id == 1001
    approved = await service.owner_resolve_credits_review(rec.id, "approve")
    assert approved.ok is True
    assert await database.get_credit(database.SCOPE_USER, 1001) == 8000
    updated_order = await database.get_payment_order_by_no(order.order_no)
    assert updated_order is not None
    assert updated_order.status == database.ORDER_STATUS_FULFILLED

    # Bare numeric remark no longer binds a user.
    assert afdian.extract_order_binding({"remark": "123456789"}) == (None, None, None)

    # Remark naming an unknown chat is not auto-fulfilled.
    outcome2 = await service.process_afdian_order(
        {
            "out_trade_no": "20261225BADCHAT1",
            "status": 2,
            "total_amount": "5.00",
            "user_id": "afd_u9",
            "custom_order_id": "",
            "sku_detail": [{"sku_id": "sku_small", "count": 1}],
            "remark": "chat:-100777777777",
        }
    )
    assert outcome2 == "unclaimed_credits"
    assert await database.get_credit(database.SCOPE_CHAT, -100777777777) == 0

    # Receipt delivery failures never propagate after credits are committed.
    async def boom(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "_deliver_credits_receipt", boom)
    outcome3 = await service.process_afdian_order(
        {
            "out_trade_no": "20261225RECEIPT1",
            "status": 2,
            "total_amount": "5.00",
            "user_id": "afd_u1",
            "custom_order_id": "",
            "sku_detail": [{"sku_id": "sku_small", "count": 1}],
            "remark": "tg:100100",
        }
    )
    assert outcome3 == "fulfilled_credits"
    assert await database.get_credit(database.SCOPE_USER, 100100) == 1600


async def test_crypto_near_miss_amount_goes_to_review(payment_db, monkeypatch) -> None:
    fake_tg = _FakeTgClient()
    receive_evm = "0x1111111111111111111111111111111111111111"
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_crypto_enabled", True)
    monkeypatch.setattr(app_config, "payment_evm_address", receive_evm)
    monkeypatch.setattr(app_config, "payment_evm_chains", ["base"])
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "@kmua_channel")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    order, _ = await service.create_credits_order(
        plan_id="medium",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )

    def _tx(amount: str, n: int) -> crypto.CryptoTransfer:
        return crypto.CryptoTransfer(
            provider=database.PROVIDER_EVM_USDC,
            chain="base",
            currency="USDC",
            tx_hash=f"0x{n:064x}",
            log_index=0,
            from_address="0x2222222222222222222222222222222222222222",
            to_address=receive_evm,
            amount=Decimal(amount),
            tx_url=f"https://basescan.org/tx/0x{n:064x}",
            block_or_ts=1,
        )

    # Paid the plan price without the unique suffix -> review, not a donation.
    assert await service.process_crypto_transfer(_tx("1.99", 1)) == "credits_review"
    rec = await database.get_payment_record_by_external(
        database.PROVIDER_EVM_USDC, _tx("1.99", 1).external_tx_id
    )
    assert rec is not None
    assert rec.status == database.RECORD_STATUS_CREDITS_REVIEW
    assert rec.target_id == 1001 and rec.credits_granted == 8000
    assert not any(cid == "@kmua_channel" for cid, _, _ in fake_tg.sent)
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0
    assert (await service.owner_resolve_credits_review(rec.id, "approve")).ok
    assert await database.get_credit(database.SCOPE_USER, 1001) == 8000

    # Approval marks the candidate order fulfilled, so its suffix can't be reused.
    approved_order = await database.get_payment_order_by_no(order.order_no)
    assert approved_order is not None
    assert approved_order.status == database.ORDER_STATUS_FULFILLED

    # The exact suffixed amount of a pending order still auto-fulfills.
    order2, _ = await service.create_credits_order(
        plan_id="medium",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert (
        await service.process_crypto_transfer(_tx(order2.expected_amount, 2))
        == "fulfilled_credits"
    )
    assert await database.get_credit(database.SCOPE_USER, 1001) == 16000

    # An amount far from any order price stays a donation.
    assert await service.process_crypto_transfer(_tx("50", 3)) == "donation"


def test_plan_id_fits_callback_budget() -> None:
    with pytest.raises(pydantic.ValidationError):
        PaymentCreditPlan(id="x" * 13, name="Too long", credits=1)
    longest = f"pay_go:chat:-1009999999999999:{'x' * 12}:trc20_usdt:optimism"
    assert len(longest.encode()) <= 64


async def test_donation_sponsor_pagination_html_escape_failure_recovery_and_review_races(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "@kmua_channel")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    monkeypatch.setattr(app_config, "sponsor_thanks_rate_limit_window_seconds", 600)
    monkeypatch.setattr(app_config, "sponsor_thanks_rate_limit_max", 5)
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    # Verify paginated query_sponsor_name (page 2, without unsupported user_id param) (M7).
    await memttlcache.delete("afdian:sponsor_name:afd_old_donor")
    sponsor_params_seen: list[dict] = []

    async def fake_post_afdian(endpoint: str, params: dict):
        assert endpoint == "query-sponsor"
        sponsor_params_seen.append(dict(params))
        assert "user_id" not in params
        if params["page"] == 1:
            return {
                "total_page": 2,
                "list": [{"user": {"user_id": "someone_else", "name": "其他人"}}],
            }
        return {
            "total_page": 2,
            "list": [{"user": {"user_id": "afd_old_donor", "name": "热心群友<script>"}}],
        }

    monkeypatch.setattr(afdian, "_post_afdian", fake_post_afdian)

    out1 = await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON001",
            "status": 2,
            "total_amount": "1.00",
            "user_id": "afd_old_donor",
            "sku_detail": [],
            "remark": "加油 <b>&</b> 继续做下去！",
        }
    )
    assert out1 == "donation"
    assert [p["page"] for p in sponsor_params_seen] == [1, 2]
    channel_posts = [txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]
    assert len(channel_posts) == 1
    # Verify sponsor name resolved AND HTML-escaped (M14).
    assert "热心群友&lt;script&gt;" in channel_posts[0]
    assert "加油 &lt;b&gt;&amp;&lt;/b&gt; 继续做下去！" in channel_posts[0]

    # Channel send failure moves donation to pending_review and notifies Owner (M3).
    fake_tg.fail_targets.add("@kmua_channel")
    await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON_FAIL",
            "status": 2,
            "total_amount": "2.00",
            "user_id": "afd_old_donor",
            "sku_detail": [],
            "remark": "支持一下",
        }
    )
    rec_fail = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225DON_FAIL"
    )
    assert rec_fail is not None and rec_fail.status == database.RECORD_STATUS_PENDING_REVIEW
    assert rec_fail.thanks_message_id is None
    assert any(cid == 9999 and "频道自动发送失败" in txt for cid, txt, _ in fake_tg.sent)

    # Retrying while channel still fails keeps pending_review and returns finalized=False (M11).
    retry_fail = await service.owner_resolve_donation_review(rec_fail.id, "approve")
    assert retry_fail.ok is False and retry_fail.finalized is False
    rec_still = await database.get_payment_record_by_id(rec_fail.id)
    assert rec_still is not None and rec_still.status == database.RECORD_STATUS_PENDING_REVIEW

    # Restore channel and test concurrent Owner approve race -> only ONE channel post (M4)!
    fake_tg.fail_targets.discard("@kmua_channel")
    r_a, r_b = await asyncio.gather(
        service.owner_resolve_donation_review(rec_fail.id, "approve"),
        service.owner_resolve_donation_review(rec_fail.id, "approve"),
    )
    assert [r_a.ok, r_b.ok].count(True) == 1
    assert len([txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]) == 2

    # AI flags spam -> pending_review; ignore sets ignored and subsequent approve cannot override (M4/M15).
    async def fake_spam_thanks(**kwargs):
        return agent_hooks.RenderedSponsorThanks(
            is_spam=True,
            spam_reason="广告引流",
            include_note=False,
            html_text="fallback",
        )

    monkeypatch.setattr(agent_hooks, "generate_sponsor_thanks", fake_spam_thanks)
    await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON_SPAM",
            "status": 2,
            "total_amount": "5.00",
            "user_id": "afd_old_donor",
            "sku_detail": [],
            "remark": "欢迎访问 https://spam-casino.example",
        }
    )
    rec_spam = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225DON_SPAM"
    )
    assert rec_spam is not None and rec_spam.status == database.RECORD_STATUS_PENDING_REVIEW
    ign = await service.owner_resolve_donation_review(rec_spam.id, "ignore")
    assert ign.ok is True and ign.finalized is True
    rec_ign = await database.get_payment_record_by_id(rec_spam.id)
    assert rec_ign is not None and rec_ign.status == database.RECORD_STATUS_IGNORED

    approve_after_ignore = await service.owner_resolve_donation_review(
        rec_spam.id, "approve_no_note"
    )
    assert approve_after_ignore.ok is False and approve_after_ignore.finalized is True
    assert len([txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]) == 2

    # Crash recovery: stale `publishing` donation reverts to `pending_review`.
    rec_stuck, _ = await database.record_donation_payment(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id="20261225DON_STUCK",
        currency="CNY",
        amount="3.00",
        status=database.RECORD_STATUS_PUBLISHING,
        donor_name="中断赞助者",
    )
    recovered = await database.recover_stale_publishing_donations(
        stale_minutes=10,
        now=datetime.now(UTC) + timedelta(minutes=15),
    )
    assert [r.id for r in recovered] == [rec_stuck.id]
    rec_reloaded = await database.get_payment_record_by_id(rec_stuck.id)
    assert (
        rec_reloaded is not None
        and rec_reloaded.status == database.RECORD_STATUS_PENDING_REVIEW
    )


async def test_crypto_exact_matching_grace_window_concurrency_and_guards(
    payment_db, monkeypatch
) -> None:
    receive_evm = "0x1111111111111111111111111111111111111111"
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_crypto_enabled", True)
    monkeypatch.setattr(app_config, "payment_evm_address", receive_evm)
    monkeypatch.setattr(app_config, "payment_evm_chains", ["base"])
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())

    # 1. Concurrent unique suffix allocation yields 10 distinct amounts (M2).
    orders = await asyncio.gather(
        *[
            service.create_credits_order(
                plan_id="medium",
                provider=database.PROVIDER_EVM_USDC,
                chain="base",
                payer_user_id=1001,
                target_scope=database.SCOPE_USER,
                target_id=1001,
            )
            for _ in range(10)
        ]
    )
    amounts = {o.expected_amount for o, _ in orders}
    assert len(amounts) == 10

    # 2. Exact 4-decimal matching rejects 5/6-decimal amounts that would round (M1).
    target_order = orders[0][0]
    exact_match = await database.find_matching_pending_crypto_order(
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        amount_str=target_order.expected_amount,
    )
    assert exact_match is not None and exact_match.id == target_order.id

    # Subtract 0.00005 -> would round UP to target_order.expected_amount under ROUND_HALF_EVEN!
    tricky = str(Decimal(target_order.expected_amount) - Decimal("0.00005"))
    assert database.exact_decimal_str(tricky, places=4) is None
    assert (
        await database.find_matching_pending_crypto_order(
            provider=database.PROVIDER_EVM_USDC,
            chain="base",
            amount_str=tricky,
        )
        is None
    )

    # 3. Recently-expired order within grace window reserves its amount from reuse (M2).
    # Create an expired order 5 minutes ago with fixed amount 9.5001 and force suffix=1.
    async with database.get_session() as s:
        s.add(
            PaymentOrder(
                order_no="KMEXPIRED001",
                provider=database.PROVIDER_EVM_USDC,
                chain="base",
                plan_id="xlarge",
                credits=64000,
                target_scope=database.SCOPE_USER,
                target_id=1001,
                payer_user_id=1001,
                currency="USDC",
                expected_amount="9.5001",
                pay_address=receive_evm,
                status=database.ORDER_STATUS_EXPIRED,
                expires_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        await s.commit()

    monkeypatch.setattr("kmua.database.payment.secrets.randbelow", lambda _n: 0)  # always tries suffix 1 first
    new_xlarge, _ = await service.create_credits_order(
        plan_id="xlarge",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=2002,
        target_scope=database.SCOPE_USER,
        target_id=2002,
    )
    assert new_xlarge.expected_amount != "9.5001"

    # 4. Plan with usd_price="0.00" is blocked from crypto orders (H5).
    zero_usd_plan = PaymentCreditPlan(
        id="cny_only",
        name="仅人民币",
        credits=64000,
        cny_price="68.00",
        usd_price="0.00",
        afdian_sku_id="sku_cny_only",
        afdian_url="https://afdian.com/item/cny",
    )
    unbound_afdian_plan = PaymentCreditPlan(
        id="unbound",
        name="未绑定爱发电",
        credits=1600,
        cny_price="5.00",
        usd_price="0.70",
    )
    monkeypatch.setattr(
        app_config, "payment_credit_plans", [zero_usd_plan, unbound_afdian_plan]
    )
    assert service.is_plan_crypto_ready(zero_usd_plan) is False
    with pytest.raises(ValueError, match="美元价格"):
        await service.create_credits_order(
            plan_id="cny_only",
            provider=database.PROVIDER_EVM_USDC,
            chain="base",
            payer_user_id=1001,
            target_scope=database.SCOPE_USER,
            target_id=1001,
        )

    # 5. Plan without Afdian SKU/plan binding is blocked from Afdian orders (H6).
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_user_id", "u1")
    monkeypatch.setattr(app_config, "payment_afdian_token", "t1")
    monkeypatch.setattr(app_config, "payment_afdian_profile_url", "https://afdian.com/a/k")
    assert service.is_plan_afdian_ready(unbound_afdian_plan) is False
    with pytest.raises(ValueError, match="爱发电商品绑定"):
        await service.create_credits_order(
            plan_id="unbound",
            provider=database.PROVIDER_AFDIAN,
            payer_user_id=1001,
            target_scope=database.SCOPE_USER,
            target_id=1001,
        )

    # 6. Non-existent chat target and payment_enabled=False are rejected (M5).
    with pytest.raises(ValueError, match="目标群聊"):
        await service.create_credits_order(
            plan_id="unbound",
            provider=database.PROVIDER_EVM_USDC,
            chain="base",
            payer_user_id=1001,
            target_scope=database.SCOPE_CHAT,
            target_id=-100999999,
        )
    monkeypatch.setattr(app_config, "payment_enabled", False)
    with pytest.raises(ValueError, match="暂未开启"):
        await service.create_credits_order(
            plan_id="unbound",
            provider=database.PROVIDER_EVM_USDC,
            chain="base",
            payer_user_id=1001,
            target_scope=database.SCOPE_USER,
            target_id=1001,
        )


async def test_crypto_pollers_strict_params_pagination_redaction_and_cursor_safety(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    receive_evm = "0x1111111111111111111111111111111111111111"
    receive_tron = "TReceiveAddr1111111111111111111111"

    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_crypto_enabled", True)
    monkeypatch.setattr(app_config, "payment_evm_address", receive_evm)
    monkeypatch.setattr(app_config, "payment_evm_chains", ["base"])
    monkeypatch.setattr(app_config, "payment_trc20_address", receive_tron)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "@kmua_channel")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    base_chain = chains.EVM_USDC_CHAINS["base"]  # confirmations=6
    order1, _ = await service.create_credits_order(
        plan_id="large",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    order1_units = int(Decimal(order1.expected_amount) * Decimal(1_000_000))
    to_topic = chains.pad_evm_address_topic(receive_evm)
    from_topic = chains.pad_evm_address_topic("0x2222222222222222222222222222222222222222")

    # 1. EVM strict parameter assertions + confirmation math (L2/M14) + result:null guard (H3).
    rpc_step = {"n": 0, "null_once": True}
    seen_get_logs: list[dict] = []

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        method = body["method"]
        if method == "eth_blockNumber":
            rpc_step["n"] += 1
            block = 1000 if rpc_step["n"] == 1 else 1010
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(block)})
        if method == "eth_getLogs":
            flt = body["params"][0]
            seen_get_logs.append(flt)
            assert flt["address"] == base_chain.usdc_contract
            assert flt["topics"] == [chains.ERC20_TRANSFER_TOPIC, None, to_topic]
            if rpc_step["null_once"]:
                rpc_step["null_once"] = False
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": None})
            logs = [
                # Confirmed at block 1005 (1010 - 1005 + 1 = 6 confirmations == safe_head 1005)
                {
                    "transactionHash": "0xorder1tx",
                    "logIndex": "0x1",
                    "blockNumber": hex(1005),
                    "topics": [chains.ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                    "data": hex(order1_units),
                },
                # Unconfirmed at block 1006 (> safe_head 1005) -> MUST be excluded!
                {
                    "transactionHash": "0xunconfirmedtx",
                    "logIndex": "0x2",
                    "blockNumber": hex(1006),
                    "topics": [chains.ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                    "data": hex(5_000_000),
                },
            ]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": logs})
        raise AssertionError(f"Unexpected RPC {method}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(rpc_handler)) as hc:
        # Poll 1 seeds cursor at 1000 - (6 - 1) = 995.
        assert await crypto.poll_evm_usdc_chain(base_chain, http_client=hc) == []
        assert await database.get_payment_cursor("evm_usdc:base") == "995"

        # Poll 2 gets result: null -> raises and does NOT advance cursor (H3).
        with pytest.raises(RuntimeError, match="NoneType"):
            await crypto.poll_evm_usdc_chain(base_chain, http_client=hc)
        assert await database.get_payment_cursor("evm_usdc:base") == "995"

        # Poll 3 fetches blocks 996..1005 without committing yet (fetch_evm_usdc_chain_batches).
        batches = await crypto.fetch_evm_usdc_chain_batches(base_chain, http_client=hc)
        assert seen_get_logs[-1]["fromBlock"] == hex(996)
        assert seen_get_logs[-1]["toBlock"] == hex(1005)
        assert len(batches) == 1
        assert len(batches[0].transfers) == 1  # unconfirmed block 1006 excluded!
        assert batches[0].next_cursor == "1005"
        assert await database.get_payment_cursor("evm_usdc:base") == "995"  # not committed yet!

    # 2. poll_payments_tick does NOT commit cursor when processing fails, and succeeds on retry (H3/M15).
    monkeypatch.setattr(app_config, "payment_afdian_enabled", False)
    monkeypatch.setattr(crypto, "fetch_all_crypto_batches", lambda: asyncio.sleep(0, result=[batches]))

    real_process = service.process_crypto_transfer
    fail_once = {"flag": True}

    async def flaky_process(tx):
        if fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("transient db error")
        return await real_process(tx)

    monkeypatch.setattr(service, "process_crypto_transfer", flaky_process)
    await service.poll_payments_tick()
    # Cursor stayed at 995 because processing failed!
    assert await database.get_payment_cursor("evm_usdc:base") == "995"
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0

    # Retry succeeds -> grants credits AND commits cursor to 1005.
    await service.poll_payments_tick()
    assert await database.get_payment_cursor("evm_usdc:base") == "1005"
    assert await database.get_credit(database.SCOPE_USER, 1001) == 24000

    # Replaying the exact same crypto TX is strictly idempotent (M15).
    dup = await real_process(batches[0].transfers[0])
    assert dup == "duplicate"
    assert await database.get_credit(database.SCOPE_USER, 1001) == 24000

    # 3. RPC HTTP error redacts Alchemy/Infura API key from URL (L1).
    secret_rpc = "https://base-mainnet.g.alchemy.com/v2/SUPER_SECRET_KEY_12345"
    monkeypatch.setattr(app_config, "payment_evm_rpc_overrides", {"base": secret_rpc})

    def err_rpc_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    async with httpx.AsyncClient(transport=httpx.MockTransport(err_rpc_handler)) as hc:
        with pytest.raises(RuntimeError) as exc_info:
            await crypto.fetch_evm_usdc_chain_batches(base_chain, http_client=hc)
    assert "SUPER_SECRET_KEY_12345" not in str(exc_info.value)
    assert "base-mainnet.g.alchemy.com/***" in str(exc_info.value)

    # 4. TRC20 multi-page pagination past dust rows + query param checks (H4/M14).
    tron_queries: list[dict[str, str]] = []

    def tron_handler(request: httpx.Request) -> httpx.Response:
        qp = dict(request.url.params)
        tron_queries.append(qp)
        assert qp["only_confirmed"] == "true"
        assert qp["only_to"] == "true"
        assert qp["contract_address"] == app_config.payment_trc20_usdt_contract
        assert "min_timestamp" in qp
        if "fingerprint" not in qp:
            # Page 1: 50 dust rows at same timestamp + fingerprint pointing to page 2.
            dust_rows = [
                {
                    "transaction_id": f"dust_tx_{i}",
                    "from": "TSpammer11111111111111111111111111",
                    "to": receive_tron,
                    "value": "100",  # 0.0001 USDT (dust)
                    "block_timestamp": 1_900_000_000_000,
                    "token_info": {"decimals": 6},
                }
                for i in range(50)
            ]
            return httpx.Response(
                200, json={"data": dust_rows, "meta": {"fingerprint": "fp_page_2"}}
            )
        assert qp["fingerprint"] == "fp_page_2"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "transaction_id": "real_tron_tx_page2",
                        "from": "TSenderAddr9999999999999999999999",
                        "to": receive_tron,
                        "value": "3000000",
                        "block_timestamp": 1_900_000_005_000,
                        "token_info": {"decimals": 6},
                    }
                ],
                "meta": {},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(tron_handler)) as hc:
        assert await crypto.poll_trc20_usdt(http_client=hc) == []
        trc_txs = await crypto.poll_trc20_usdt(http_client=hc)
    assert len(tron_queries) == 2
    assert len(trc_txs) == 1
    assert trc_txs[0].tx_hash == "real_tron_tx_page2"
    assert trc_txs[0].amount == Decimal("3")
    assert await database.get_payment_cursor("trc20_usdt:tron") == "1900000005000"


async def test_afdian_poller_pagination_error_isolation_and_unpaid_holdback(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "@kmua_channel")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)
    monkeypatch.setattr(afdian, "query_sponsor_name", lambda _uid: asyncio.sleep(0, result="赞助大佬"))

    # First boot seeds cursor and returns 0 (M15).
    assert await service.poll_afdian_orders() == 0
    now_sec = int(time.time())
    base_ts = now_sec - 100
    await database.set_payment_cursor("afdian:poll_since", str(base_ts))

    # Multi-page orders: page 1 has a newer paid order + an unpaid order; page 2 has an older paid order with huge remark.
    unpaid_state = {"status": 1}

    async def fake_query_orders_page(*, out_trade_no=None, page=1):
        if page == 1:
            return (
                [
                    {
                        "out_trade_no": "20261225P1_PAID",
                        "status": 2,
                        "create_time": base_ts + 80,
                        "total_amount": "5.00",
                        "user_id": "afd_p1",
                        "sku_detail": [],
                        "remark": "第一页已付",
                    },
                    {
                        "out_trade_no": "20261225P1_UNPAID",
                        "status": unpaid_state["status"],
                        "create_time": base_ts + 40,
                        "total_amount": "5.00",
                        "user_id": "afd_unpaid",
                        "sku_detail": [],
                        "remark": "待支付订单",
                    },
                ],
                2,
            )
        if page == 2:
            return (
                [
                    {
                        "out_trade_no": "20261225P2_LONG",
                        "status": 2,
                        "create_time": base_ts + 20,
                        "total_amount": "1.00",
                        "user_id": "afd_p2",
                        "sku_detail": [],
                        "remark": "长寄语" * 150,  # > 256 chars, must be safely truncated!
                    }
                ],
                2,
            )
        return [], 2

    monkeypatch.setattr(afdian, "query_orders_page", fake_query_orders_page)

    count1 = await service.poll_afdian_orders()
    assert count1 == 2  # P2_LONG and P1_PAID processed across 2 pages!
    rec_long = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225P2_LONG"
    )
    assert rec_long is not None and rec_long.donor_note is not None
    assert len(rec_long.donor_note) <= 256
    # Cursor held back before unpaid order (base_ts + 40 - 1 = base_ts + 39) so it isn't skipped!
    assert int(await database.get_payment_cursor("afdian:poll_since") or "0") <= base_ts + 39

    # Once unpaid order becomes paid, next poll picks it up and advances cursor to base_ts + 80!
    unpaid_state["status"] = 2
    count2 = await service.poll_afdian_orders()
    assert count2 == 1
    assert int(await database.get_payment_cursor("afdian:poll_since") or "0") == base_ts + 80

    # Per-order exception isolation: one failing order does NOT block other orders (H7).
    real_process = service.process_afdian_order

    async def failing_one(item):
        if item.get("out_trade_no") == "20261225BAD_ORDER":
            raise RuntimeError("boom")
        return await real_process(item)

    async def page_with_bad(*, out_trade_no=None, page=1):
        return (
            [
                {
                    "out_trade_no": "20261225GOOD_AFTER_BAD",
                    "status": 2,
                    "create_time": base_ts + 95,
                    "total_amount": "2.00",
                    "user_id": "afd_good",
                    "sku_detail": [],
                    "remark": "好订单",
                },
                {
                    "out_trade_no": "20261225BAD_ORDER",
                    "status": 2,
                    "create_time": base_ts + 90,
                    "total_amount": "2.00",
                    "user_id": "afd_bad",
                    "sku_detail": [],
                    "remark": "坏订单",
                },
            ],
            1,
        )

    monkeypatch.setattr(afdian, "query_orders_page", page_with_bad)
    monkeypatch.setattr(service, "process_afdian_order", failing_one)
    count3 = await service.poll_afdian_orders()
    assert count3 == 1
    assert (
        await database.get_payment_record_by_external(
            database.PROVIDER_AFDIAN, "20261225GOOD_AFTER_BAD"
        )
        is not None
    )


async def test_afdian_webhook_real_verification_and_security_edge_cases(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "payment_afdian_webhook_secret", "super-secret-path")
    monkeypatch.setattr(app_config, "payment_trc20_trongrid_api_key", "tron-secret")
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    order, _ = await service.create_credits_order(
        plan_id="small",
        provider=database.PROVIDER_AFDIAN,
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )

    # Mock only the lowest-level Afdian HTTP call so real handle_afdian_webhook runs (M13)!
    queried_trade_nos: list[str] = []

    async def fake_post_afdian(endpoint: str, params: dict):
        assert endpoint == "query-order"
        trade_no = params.get("out_trade_no", "")
        queried_trade_nos.append(trade_no)
        if trade_no == "20261225REAL":
            return {
                "total_page": 1,
                "list": [
                    {
                        "out_trade_no": "20261225REAL",
                        "status": 2,
                        "total_amount": "5.00",
                        "user_id": "afd_real",
                        "custom_order_id": order.order_no,
                        "sku_detail": [{"sku_id": "sku_small", "count": 1}],
                        "remark": "",
                    }
                ],
            }
        return {"total_page": 1, "list": []}

    monkeypatch.setattr(afdian, "_post_afdian", fake_post_afdian)

    # Verify MD5 signature helper deterministically.
    sig = afdian.sign_afdian_request(
        user_id="u1", token="tok", params_json='{"page":1}', ts=1700000000
    )
    assert len(sig) == 32

    # Run webhook HTTP tests in a thread-backed TestClient context manager (M13).
    app = create_app(panel_enabled=False)

    def _run_http_checks() -> None:
        with TestClient(app) as client:
            # Wrong secret -> 404.
            assert (
                client.post(
                    "/api/webhooks/afdian/wrong-secret",
                    json={"data": {"order": {"out_trade_no": "FAKE123"}}},
                ).status_code
                == 404
            )
            # Non-ASCII secret -> 404, NEVER 500 TypeError (M6).
            assert (
                client.post(
                    "/api/webhooks/afdian/%E4%B8%AD%E6%96%87",
                    json={"data": {"order": {"out_trade_no": "FAKE123"}}},
                ).status_code
                == 404
            )
            # Malformed JSON shape ({"data": "x"}) -> 200 without 500 (M6).
            r_malformed = client.post(
                "/api/webhooks/afdian/super-secret-path",
                json={"data": "x"},
            )
            assert r_malformed.status_code == 200
            assert r_malformed.json() == {"ec": 200, "em": ""}

    await asyncio.to_thread(_run_http_checks)
    assert queried_trade_nos == []

    # Verify real handle_afdian_webhook fulfills verified order and ignores nonexistent ones.
    assert await service.handle_afdian_webhook("20261225MISSING") == "not_found"
    assert await service.handle_afdian_webhook("20261225REAL") == "fulfilled_credits"
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600

    # Verify webhook path redaction helper hides secret (M6).
    assert _safe_log_path("/api/webhooks/afdian/super-secret-path") == "/api/webhooks/afdian/***"

    # Verify secrets are redacted in panel config snapshot.
    snap = config_snapshot()
    assert snap["secrets"]["payment_afdian_token"] == "***"
    assert snap["secrets"]["payment_afdian_webhook_secret"] == "***"
    assert snap["secrets"]["payment_trc20_trongrid_api_key"] == "***"
    assert "super-secret-path" not in str(snap)
    assert "afd_secret_token" not in str(snap)


async def test_plugin_callbacks_channel_availability_and_negative_int_parsing(
    payment_db, monkeypatch
) -> None:
    # Multi-hyphen negative int parsing (L7).
    assert payment_plugin._parse_negative_int("-100123456") == -100123456
    assert payment_plugin._parse_negative_int("--123") is None
    assert payment_plugin._parse_negative_int("123") is None
    assert payment_plugin._parse_negative_int("-0") is None

    # Channel availability helpers match real readiness (M12/L4).
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", False)
    monkeypatch.setattr(app_config, "payment_crypto_enabled", False)
    assert service.has_any_buy_channel() is False
    assert service.has_any_donate_channel() is False
    assert service.is_afdian_ready() is False

    # Callback rejects when payment_enabled=False (M5/M15).
    answered: list[tuple[str, bool]] = []
    edited: list[tuple[str, object]] = []

    class _FakeMsg:
        text = "review card"

        async def edit_text(self, text, **kwargs):
            edited.append((text, kwargs.get("reply_markup")))

    class _FakeCQ:
        def __init__(self, uid: int, data: str) -> None:
            self.from_user = SimpleNamespace(id=uid)
            self.message = _FakeMsg()
            self.data = data

        async def answer(self, text="", show_alert=False):
            answered.append((text, show_alert))

    cq_disabled = _FakeCQ(1001, "pay_menu:user:1001")
    await payment_plugin.cb_pay_menu(None, cq_disabled)  # type: ignore[arg-type]
    assert answered and answered[-1][1] is True and "暂未开启" in answered[-1][0]
    assert edited == []

    # cb_pay_review keeps keyboard on retryable failure and removes keyboard once finalized (M11).
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    rec, _ = await database.record_donation_payment(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id="REV_CB_001",
        currency="CNY",
        amount="1.00",
        status=database.RECORD_STATUS_PENDING_REVIEW,
        donor_name="Tester",
    )
    cq_rev_fail = _FakeCQ(9999, f"pay_review:approve:{rec.id}")
    await payment_plugin.cb_pay_review(None, cq_rev_fail)  # type: ignore[arg-type]
    assert edited == []  # keyboard NOT cleared!
    assert answered[-1][1] is True

    cq_rev_ignore = _FakeCQ(9999, f"pay_review:ignore:{rec.id}")
    await payment_plugin.cb_pay_review(None, cq_rev_ignore)  # type: ignore[arg-type]
    assert len(edited) == 1 and edited[-1][1] is None


async def test_evm_catchup_gap_notifies_owner_and_trc20_skips_malformed_rows(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    receive_evm = "0x1111111111111111111111111111111111111111"
    receive_tron = "TReceiveAddr1111111111111111111111"
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_crypto_enabled", True)
    monkeypatch.setattr(app_config, "payment_evm_address", receive_evm)
    monkeypatch.setattr(app_config, "payment_evm_chains", ["base"])
    monkeypatch.setattr(app_config, "payment_trc20_address", receive_tron)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", False)
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    base_chain = chains.EVM_USDC_CHAINS["base"]
    cap = base_chain.max_block_span * 10
    await database.set_payment_cursor("evm_usdc:base", "100")
    head = 100 + cap + 1000 + (base_chain.confirmations - 1)

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content.decode())["method"]
        if method == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(head)})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(rpc_handler)) as hc:
        batches = await crypto.fetch_evm_usdc_chain_batches(base_chain, http_client=hc)
    safe_head = head - (base_chain.confirmations - 1)
    assert batches[0].skipped_range == (101, safe_head - cap - 1)
    assert all(b.skipped_range is None for b in batches[1:])

    monkeypatch.setattr(
        crypto, "fetch_all_crypto_batches", lambda: asyncio.sleep(0, result=[batches])
    )
    await service.poll_payments_tick()
    gap_notices = [txt for cid, txt, _ in fake_tg.sent if cid == 9999 and "跳过区块" in txt]
    assert len(gap_notices) == 1
    assert str(safe_head - cap - 1) in gap_notices[0]

    # TRC20: a malformed row is skipped without failing the whole poll.
    await database.set_payment_cursor("trc20_usdt:tron", "1000")

    def tron_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "transaction_id": "badrow",
                        "to": receive_tron,
                        "from": "TFrom",
                        "value": "1000000",
                        "token_info": {"decimals": "not-a-number"},
                        "block_timestamp": 2000,
                    },
                    {
                        "transaction_id": "goodrow",
                        "to": receive_tron,
                        "from": "TFrom",
                        "value": "2500000",
                        "token_info": {"decimals": 6},
                        "block_timestamp": 3000,
                    },
                ],
                "meta": {},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(tron_handler)) as hc:
        tron_batches = await crypto.fetch_trc20_usdt_batches(http_client=hc)
    assert [t.tx_hash for t in tron_batches[0].transfers] == ["goodrow"]
    assert tron_batches[0].transfers[0].amount == Decimal("2.5")


async def test_plugin_claim_reply_order_error_and_credit_review_callback(
    payment_db, monkeypatch
) -> None:
    _enable_afdian(monkeypatch)
    monkeypatch.setattr(app_config, "owners", [9999])
    replies: list[str] = []

    class _Msg:
        def __init__(self, text: str) -> None:
            self.text = text
            self.from_user = SimpleNamespace(id=1001)

        async def reply_text(self, text, **_kwargs):
            replies.append(text)

    async def fake_claim(**_kwargs):
        return service.ClaimResult(True, "认领成功！已发放 +1,600 Credits。")

    monkeypatch.setattr(service, "claim_afdian_order_by_user", fake_claim)
    await payment_plugin.claim_command(None, _Msg("/claim 20261225ABCDEF"))  # type: ignore[arg-type]
    assert replies == ["认领成功！已发放 +1,600 Credits。"]

    answered: list[tuple[str, bool]] = []
    edited: list[tuple[str, object]] = []

    class _FakeMsg:
        text = "card"

        async def edit_text(self, text, **kwargs):
            edited.append((text, kwargs.get("reply_markup")))

    class _FakeCQ:
        def __init__(self, uid: int, data: str) -> None:
            self.from_user = SimpleNamespace(id=uid)
            self.message = _FakeMsg()
            self.data = data

        async def answer(self, text="", show_alert=False):
            answered.append((text, show_alert))

    # Internal errors never leak raw exception text to users.
    async def broken_order(**_kwargs):
        raise RuntimeError("sqlite3.OperationalError: database is locked at /srv/db")

    monkeypatch.setattr(service, "create_credits_order", broken_order)
    await payment_plugin.cb_pay_go(
        None, _FakeCQ(1001, "pay_go:user:1001:small:afdian:-")  # type: ignore[arg-type]
    )
    assert answered[-1] == ("创建订单失败，请稍后再试。", True)

    # Only Owners may resolve credits reviews.
    record, _ = await database.record_unclaimed_credits_payment(
        provider=database.PROVIDER_AFDIAN,
        external_tx_id="20261225CBREVIEW",
        currency="CNY",
        amount="5.00",
        credits=1600,
        status=database.RECORD_STATUS_CREDITS_REVIEW,
        target_scope=database.SCOPE_USER,
        target_id=2002,
        payer_user_id=2002,
    )
    await payment_plugin.cb_pay_credit_review(
        None, _FakeCQ(2002, f"pay_credit:approve:{record.id}")  # type: ignore[arg-type]
    )
    assert answered[-1][1] is True and "Owner" in answered[-1][0]
    assert await database.get_credit(database.SCOPE_USER, 2002) == 0

    monkeypatch.setattr(service, "_get_tg_client", lambda: _FakeTgClient())
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    await payment_plugin.cb_pay_credit_review(
        None, _FakeCQ(9999, f"pay_credit:approve:{record.id}")  # type: ignore[arg-type]
    )
    assert await database.get_credit(database.SCOPE_USER, 2002) == 1600
    assert edited and edited[-1][1] is None
