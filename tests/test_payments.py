from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from kmua import database
from kmua.config import PaymentCreditPlan, app_config
from kmua.database.models import Base, ChatData, UserData
from kmua.payments import afdian, agent_hooks, chains, crypto, service
from kmua.webapp import create_app
from kmua.webapp.sanitize import config_snapshot


@pytest.fixture
async def payment_db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("kmua.database.db.AsyncSessionFactory", session_factory)

    async with session_factory() as s:
        s.add(UserData(id=1001, full_name="Alice", username="alice"))
        s.add(UserData(id=9999, full_name="Owner", username="owner"))
        s.add(ChatData(id=-100123456, title="Test Group"))
        await s.commit()

    yield engine
    await engine.dispose()


class _FakeTgClient:
    def __init__(self) -> None:
        self.sent: list[tuple[int | str, str, object]] = []
        self._next_msg_id = 500

    async def send_message(self, chat_id, text, **kwargs):
        self._next_msg_id += 1
        self.sent.append((chat_id, text, kwargs.get("reply_markup")))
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


def test_afdian_classification_binding_and_url() -> None:
    plans = _sample_plans()

    # Multi-quantity SKU purchase -> credits order.
    c1 = afdian.classify_afdian_order(
        {"sku_detail": [{"sku_id": "sku_small", "count": 2, "name": "小杯"}]},
        plans=plans,
    )
    assert c1.is_credits_purchase is True
    assert c1.total_credits == 3200
    assert c1.matched_plans == (("小杯", 2),)

    # Unmatched order (pure sponsorship / custom amount) -> donation.
    c2 = afdian.classify_afdian_order(
        {"sku_detail": [], "plan_id": "some_monthly_tip_plan"},
        plans=plans,
    )
    assert c2.is_credits_purchase is False
    assert c2.total_credits == 0

    # Order binding extraction.
    order_no, uid, cid = afdian.extract_order_binding(
        {"custom_order_id": "KM12345ABCDE", "remark": "给群续命"}
    )
    assert (order_no, uid, cid) == ("KM12345ABCDE", None, None)

    order_no2, uid2, cid2 = afdian.extract_order_binding(
        {"custom_order_id": "", "remark": "tg:100100 chat:-100123456"}
    )
    assert (order_no2, uid2, cid2) == (None, 100100, -100123456)

    url = afdian.build_afdian_checkout_url(plans[1], "KM12345ABCDE")
    assert url == "https://afdian.com/item/medium?custom_order_id=KM12345ABCDE"


async def test_afdian_credits_fulfillment_idempotent_group_and_proactive_praise(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    praise_calls: list[dict[str, object]] = []

    async def fake_praise(**kwargs) -> str:
        praise_calls.append(kwargs)
        return "哇塞，老板大气！群里又能畅聊一整周啦~"

    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", True)
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)
    monkeypatch.setattr(agent_hooks, "generate_purchase_praise", fake_praise)

    # Create group top-up order for "中杯" (8000 credits).
    order, checkout_url = await service.create_credits_order(
        plan_id="medium",
        provider=database.PROVIDER_AFDIAN,
        payer_user_id=1001,
        target_scope=database.SCOPE_CHAT,
        target_id=-100123456,
    )
    assert checkout_url and order.order_no in checkout_url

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
    await asyncio.sleep(0.05)

    # Credits granted to group account, NOT personal account.
    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 8000
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0

    # Replay is strictly idempotent: no duplicate credit, no duplicate praise.
    outcome2 = await service.process_afdian_order(afdian_payload)
    assert outcome2 == "duplicate"
    assert await database.get_credit(database.SCOPE_CHAT, -100123456) == 8000

    # Receipt sent to buyer DM + group notice + proactive kmua praise in group.
    assert len(praise_calls) == 1
    assert praise_calls[0]["target_scope"] == database.SCOPE_CHAT
    dest_chats = [c for c, _, _ in fake_tg.sent]
    assert 1001 in dest_chats
    assert dest_chats.count(-100123456) == 2  # receipt notice + proactive praise


async def test_unclaimed_afdian_order_self_claim_flow(payment_db, monkeypatch) -> None:
    fake_tg = _FakeTgClient()
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "payment_purchase_praise_enabled", False)
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    # Direct Afdian SKU purchase with no custom_order_id and empty remark.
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
    assert await database.get_credit(database.SCOPE_USER, 1001) == 0
    assert any(cid == 9999 and "20261225UNCLAIMED1" in txt for cid, txt, _ in fake_tg.sent)

    # Buyer claims it via /claim -> credits granted once.
    res1 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225UNCLAIMED1",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert res1.ok is True
    assert res1.credits_granted == 1600
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600

    # Second claim attempt is rejected without double-granting.
    res2 = await service.claim_afdian_order_by_user(
        out_trade_no="20261225UNCLAIMED1",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert res2.ok is False
    assert await database.get_credit(database.SCOPE_USER, 1001) == 1600


async def test_uncompensated_donation_thanks_anti_spam_and_rate_limit(
    payment_db, monkeypatch
) -> None:
    fake_tg = _FakeTgClient()
    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "sponsor_thanks_channel", "@kmua_channel")
    monkeypatch.setattr(app_config, "sponsor_thanks_agent_enabled", False)
    monkeypatch.setattr(app_config, "sponsor_thanks_rate_limit_window_seconds", 600)
    monkeypatch.setattr(app_config, "sponsor_thanks_rate_limit_max", 2)
    monkeypatch.setattr(app_config, "payment_credit_plans", _sample_plans())
    monkeypatch.setattr(app_config, "owners", [9999])
    monkeypatch.setattr(service, "_get_tg_client", lambda: fake_tg)

    async def fake_sponsor_name(_uid: str) -> str:
        return "热心群友"

    monkeypatch.setattr(afdian, "query_sponsor_name", fake_sponsor_name)

    # 1. Small ¥1.00 normal donation -> auto-posted to channel!
    out1 = await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON001",
            "status": 2,
            "total_amount": "1.00",
            "user_id": "afd_donor_1",
            "sku_detail": [],
            "remark": "加油做下去呀！",
        }
    )
    assert out1 == "donation"
    channel_posts = [txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]
    assert len(channel_posts) == 1
    assert "¥1.00" in channel_posts[0] and "加油做下去呀！" in channel_posts[0]

    # 2. Ad-link donation -> blocked from channel, routed to Owner review.
    out2 = await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON002",
            "status": 2,
            "total_amount": "5.00",
            "user_id": "afd_donor_1",
            "sku_detail": [],
            "remark": "欢迎访问 https://spam-casino.example",
        }
    )
    assert out2 == "donation"
    rec2 = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225DON002"
    )
    assert rec2 is not None and rec2.status == database.RECORD_STATUS_PENDING_REVIEW
    assert len([txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]) == 1

    # Owner approves without note -> posted cleanly to channel without the ad link!
    msg = await service.owner_resolve_donation_review(rec2.id, "approve_no_note")
    assert "已发布频道鸣谢" in msg
    channel_posts = [txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]
    assert len(channel_posts) == 2
    assert "spam-casino" not in channel_posts[1]

    # 3. Third donation from same source within 10 min -> rate-limited to Owner review.
    await service.process_afdian_order(
        {
            "out_trade_no": "20261225DON003",
            "status": 2,
            "total_amount": "1.00",
            "user_id": "afd_donor_1",
            "sku_detail": [],
            "remark": "连刷第三笔",
        }
    )
    rec3 = await database.get_payment_record_by_external(
        database.PROVIDER_AFDIAN, "20261225DON003"
    )
    assert rec3 is not None and rec3.status == database.RECORD_STATUS_PENDING_REVIEW
    assert len([txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]) == 2


async def test_crypto_unique_amount_matching_and_onchain_pollers(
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

    # Create two concurrent Base USDC orders -> distinct 4-decimal amounts.
    order1, _ = await service.create_credits_order(
        plan_id="large",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    order2, _ = await service.create_credits_order(
        plan_id="large",
        provider=database.PROVIDER_EVM_USDC,
        chain="base",
        payer_user_id=1001,
        target_scope=database.SCOPE_USER,
        target_id=1001,
    )
    assert order1.expected_amount != order2.expected_amount

    # Mock EVM JSON-RPC for Base USDC:
    # Poll 1 seeds cursor at head - confirmations (returns []).
    # Poll 2 returns 3 logs: dust (ignored), matching order1 (credits), direct transfer (donation).
    order1_units = int(Decimal(order1.expected_amount) * Decimal(1_000_000))
    dust_units = 100  # 0.0001 USDC (< 0.01 dust threshold)
    tip_units = 2_500_000  # 2.50 USDC direct donation
    rpc_step = {"n": 0}

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode())
        method = body["method"]
        if method == "eth_blockNumber":
            rpc_step["n"] += 1
            block = 1000 if rpc_step["n"] == 1 else 1020
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(block)})
        if method == "eth_getLogs":
            to_topic = chains.pad_evm_address_topic(receive_evm)
            from_topic = chains.pad_evm_address_topic("0x2222222222222222222222222222222222222222")
            logs = [
                {
                    "transactionHash": "0xdusttx",
                    "logIndex": "0x0",
                    "blockNumber": hex(1005),
                    "topics": [chains.ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                    "data": hex(dust_units),
                },
                {
                    "transactionHash": "0xorder1tx",
                    "logIndex": "0x1",
                    "blockNumber": hex(1006),
                    "topics": [chains.ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                    "data": hex(order1_units),
                },
                {
                    "transactionHash": "0xtiptx",
                    "logIndex": "0x2",
                    "blockNumber": hex(1007),
                    "topics": [chains.ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                    "data": hex(tip_units),
                },
            ]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": logs})
        raise AssertionError(f"Unexpected RPC method {method}")

    base_chain = chains.EVM_USDC_CHAINS["base"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(rpc_handler)) as hc:
        first_txs = await crypto.poll_evm_usdc_chain(base_chain, http_client=hc)
        assert first_txs == []
        second_txs = await crypto.poll_evm_usdc_chain(base_chain, http_client=hc)

    assert len(second_txs) == 2  # dust filtered out
    for tx in second_txs:
        await service.process_crypto_transfer(tx)

    # Order 1 granted 24,000 credits; tip posted to sponsor channel with masked address.
    assert await database.get_credit(database.SCOPE_USER, 1001) == 24000
    channel_posts = [txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]
    assert len(channel_posts) == 1
    assert "2.50 USDC" in channel_posts[0] and "0x2222...2222" in channel_posts[0]

    # Mock TronGrid USDT-TRC20 poller (first run seeds cursor, second run ingests transfer).
    def tron_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "transaction_id": "tron_tx_abc",
                        "from": "TSenderAddr9999999999999999999999",
                        "to": receive_tron,
                        "value": "3000000",
                        "block_timestamp": 1_900_000_000_000,
                        "token_info": {"decimals": 6},
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(tron_handler)) as hc:
        assert await crypto.poll_trc20_usdt(http_client=hc) == []
        trc_txs = await crypto.poll_trc20_usdt(http_client=hc)
    assert len(trc_txs) == 1
    assert trc_txs[0].amount == Decimal("3")
    await service.process_crypto_transfer(trc_txs[0])
    channel_posts = [txt for cid, txt, _ in fake_tg.sent if cid == "@kmua_channel"]
    assert len(channel_posts) == 2 and "3.00 USDT" in channel_posts[1]


def test_afdian_webhook_secret_gate_and_config_redaction(monkeypatch) -> None:
    verified: list[str] = []

    async def fake_handle(trade_no: str) -> str:
        verified.append(trade_no)
        return "fulfilled_credits"

    monkeypatch.setattr(app_config, "payment_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_enabled", True)
    monkeypatch.setattr(app_config, "payment_afdian_webhook_secret", "super-secret-path")
    monkeypatch.setattr(app_config, "payment_afdian_token", "tok-secret")
    monkeypatch.setattr(app_config, "payment_trc20_trongrid_api_key", "tron-secret")
    monkeypatch.setattr(service, "handle_afdian_webhook", fake_handle)

    app = create_app(panel_enabled=False)
    client = TestClient(app)

    # Wrong secret -> 404.
    r_bad = client.post(
        "/api/webhooks/afdian/wrong-secret",
        json={"data": {"order": {"out_trade_no": "FAKE123"}}},
    )
    assert r_bad.status_code == 404
    assert verified == []

    # Valid secret -> 200 {"ec": 200, "em": ""} and triggers API verification.
    r_ok = client.post(
        "/api/webhooks/afdian/super-secret-path",
        json={"data": {"order": {"out_trade_no": "20261225REAL"}}},
    )
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ec": 200, "em": ""}
    assert verified == ["20261225REAL"]

    # Secrets are strictly redacted in panel config snapshot.
    snap = config_snapshot()
    assert snap["secrets"]["payment_afdian_token"] == "***"
    assert snap["secrets"]["payment_afdian_webhook_secret"] == "***"
    assert snap["secrets"]["payment_trc20_trongrid_api_key"] == "***"
    assert "super-secret-path" not in str(snap)
    assert "tok-secret" not in str(snap)
