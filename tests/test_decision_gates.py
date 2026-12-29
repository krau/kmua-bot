"""Tests for decision gates: nickname wake disambiguation, memory gate, channel comment screening."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pyrogram.enums
import pytest
from pydantic_ai import BinaryContent
from pydantic_ai.usage import RunUsage

from kmua.config import app_config
from kmua.plugins.agent import (
    decision,
    memory,
    myfilter,
    quota,
    runner,
)
from kmua.plugins.agent.decision import (
    DecisionHTTPError,
    DecisionTransportError,
    GeminiDecisionModel,
    SystemOneDecisionModel,
    check_memory_worthiness,
    check_nickname_wake,
    evaluate_channel_post,
)
from kmua.plugins.agent.decision import (
    gates as decision_gates,
)


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _fake_client(bot_id: int = 999, bot_username: str = "kmuabot") -> Any:
    return SimpleNamespace(me=SimpleNamespace(id=bot_id, username=bot_username))


def _fake_message(
    *,
    text: str = "",
    chat_type: pyrogram.enums.ChatType = pyrogram.enums.ChatType.SUPERGROUP,
    chat_id: int = -10012345,
    msg_id: int = 10,
    reply_to_user: Any = None,
    reply_to_text: str | None = None,
    entities: list[Any] | None = None,
) -> Any:
    reply_msg = None
    if reply_to_user is not None or reply_to_text is not None:
        reply_msg = SimpleNamespace(
            from_user=reply_to_user,
            sender_chat=None,
            text=reply_to_text,
            caption=None,
        )
    return SimpleNamespace(
        id=msg_id,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        text=text,
        caption=None,
        entities=entities,
        caption_entities=None,
        reply_to_message=reply_msg,
        reply_to_message_id=1 if reply_msg is not None else None,
        reply_to_top_message_id=None,
        is_topic_message=False,
    )


# ------------------------------------------- 1. Nickname wake disambiguation


def test_is_bare_nickname_mention_distinguishes_explicit_mentions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "nickname", "kmua")
    client = _fake_client(bot_id=999, bot_username="kmuabot")

    # Bare nickname in group -> True
    assert myfilter.is_bare_nickname_mention(
        client, _fake_message(text="昨天 kmua 又挂了")
    )

    # Private chat -> False
    assert not myfilter.is_bare_nickname_mention(
        client,
        _fake_message(
            text="kmua 在吗", chat_type=pyrogram.enums.ChatType.PRIVATE
        ),
    )

    # Explicit @username -> False
    assert not myfilter.is_bare_nickname_mention(
        client, _fake_message(text="@kmuabot kmua 帮我查一下")
    )

    # Explicit reply to bot -> False
    assert not myfilter.is_bare_nickname_mention(
        client,
        _fake_message(
            text="kmua 再解释一下",
            reply_to_user=SimpleNamespace(id=999, username="kmuabot"),
            reply_to_text="上次回复",
        ),
    )

    # Reply to ANOTHER user while mentioning nickname -> True
    assert myfilter.is_bare_nickname_mention(
        client,
        _fake_message(
            text="你刚说的 kmua 那个功能确实好用",
            reply_to_user=SimpleNamespace(id=123, username="alice", full_name="Alice"),
            reply_to_text="我觉得这个 bot 挺不错",
        ),
    )

    # TEXT_MENTION targeting bot -> False
    text_mention = SimpleNamespace(
        type=pyrogram.enums.MessageEntityType.TEXT_MENTION,
        user=SimpleNamespace(id=999),
    )
    assert not myfilter.is_bare_nickname_mention(
        client, _fake_message(text="kmua 你好", entities=[text_mention])
    )

    # /chat command -> False
    assert not myfilter.is_bare_nickname_mention(
        client, _fake_message(text="/chat kmua hi")
    )


@pytest.mark.asyncio
async def test_check_nickname_wake_includes_reply_context() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "should_wake": {"type": "noul", "noul": 0.12, "confidence": 0.88}
                },
                "usage": {"total_input_tokens": 45, "total_output_tokens": 0},
            },
        )

    async with _mock_client(handler) as client:
        model = GeminiDecisionModel(
            "gemini-decision-2",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="k",
            http_client=client,
        )
        res = await check_nickname_wake(
            bot_nickname="kmua",
            message_text="我给 kmua 换了个新头像哈哈",
            sender_name="Bob",
            replied_to_sender="Alice",
            replied_to_text="群里那个 bot 头像真好看",
            model=model,
            threshold=0.5,
        )

    assert res.should_wake is False
    assert res.probability == pytest.approx(0.12)
    assert "Alice" in captured["body"]["input"]
    assert "Bob" in captured["body"]["input"]


@pytest.mark.asyncio
async def test_wake_gate_fallbacks_when_unconfigured_or_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "nickname", "kmua")
    monkeypatch.setattr(app_config, "agent_decision_wake_disambiguation", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    chat_id = -100777111
    user_id = 42
    subject = quota.Subject(user_id=user_id, chat_id=chat_id, in_group=True)
    client = _fake_client()
    msg = _fake_message(text="kmua 昨天好像更新了", chat_id=chat_id)

    async def _can_start(_subj: quota.Subject) -> bool:
        return True

    settled: list[RunUsage] = []

    async def _settle(_subj: quota.Subject, usage: RunUsage) -> None:
        settled.append(usage)

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)
    await runner.set_chat_model_override(chat_id, None, "decision")

    # 1) Unconfigured decision model -> immediate True, no decision call
    monkeypatch.setattr(app_config, "agent_decision_model", None)
    called = False

    async def _should_not_run(**kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("decision model should not be called when unconfigured")

    monkeypatch.setattr(decision_gates, "check_nickname_wake", _should_not_run)
    assert await decision.should_wake_on_bare_nickname(
        client,
        msg,
        chat_id=chat_id,
        user_id=user_id,
        sender_name="Bob",
        subject=subject,
    )
    assert called is False

    # 2) Configured decision model returns False -> suppresses wake & settles usage
    monkeypatch.setattr(app_config, "agent_decision_model", "typesafe/jev-latest")

    async def _return_false(**kwargs: Any) -> decision.WakeDecision:
        return decision.WakeDecision(
            should_wake=False,
            reason="third-person",
            probability=0.08,
            confidence=0.92,
            model="jev-latest",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=30),
            latency_ms=12,
        )

    monkeypatch.setattr(decision_gates, "check_nickname_wake", _return_false)
    assert not await decision.should_wake_on_bare_nickname(
        client,
        msg,
        chat_id=chat_id,
        user_id=user_id,
        sender_name="Bob",
        subject=subject,
    )
    assert len(settled) == 1
    assert settled[0].input_tokens == 30

    # 3) Configured decision model errors -> fail-open (True)
    async def _raise_err(**kwargs: Any) -> Any:
        raise DecisionHTTPError("upstream 500", status_code=500)

    monkeypatch.setattr(decision_gates, "check_nickname_wake", _raise_err)
    assert await decision.should_wake_on_bare_nickname(
        client,
        msg,
        chat_id=chat_id,
        user_id=user_id,
        sender_name="Bob",
        subject=subject,
    )

    # 4) Pending ask_user state -> always bypasses wake gate
    monkeypatch.setattr(decision_gates, "check_nickname_wake", _should_not_run)
    assert await decision.should_wake_on_bare_nickname(
        client,
        msg,
        chat_id=chat_id,
        user_id=user_id,
        sender_name="Bob",
        subject=subject,
        has_pending_ask=True,
    )


# ---------------------------------------------- 2. Memory worthiness gate


@pytest.mark.asyncio
async def test_check_memory_worthiness_group_and_user() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prob = 0.85 if "搬家" in body["state"] else 0.10
        return httpx.Response(
            200,
            json={
                "model": "jev-1.13",
                "answers": {"worthy": {"type": "noul", "noul": prob}},
                "usage": {"input_tokens": 60, "output_tokens": 0},
            },
        )

    async with _mock_client(handler) as client:
        model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            http_client=client,
        )
        r_low = await check_memory_worthiness(
            content="哈哈哈\n草\n确实", kind="group", model=model
        )
        r_high = await check_memory_worthiness(
            content="下个月我要搬家去上海了", kind="user", model=model
        )

    assert r_low.worthy is False
    assert r_high.worthy is True


@pytest.mark.asyncio
async def test_group_memory_gate_skips_noise_and_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_decision_memory_gate", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    chat_id = -100888222
    subject = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)
    await runner.set_chat_model_override(chat_id, None, "decision")

    add_calls: list[str] = []

    class _FakePowerMem:
        async def add(self, text: str, infer: bool = True, chat_id: int = 0) -> Any:
            add_calls.append(text)
            return SimpleNamespace(
                results=[], usage=RunUsage(requests=1, input_tokens=100)
            )

    settled: list[RunUsage] = []

    async def _settle(_subj: quota.Subject, usage: RunUsage) -> None:
        settled.append(usage)

    monkeypatch.setattr(memory, "_get_powermemory", lambda: _FakePowerMem())
    monkeypatch.setattr(quota, "settle", _settle)

    batch = [
        memory.GroupMessage(
            chat_id=chat_id,
            message_id=1,
            text="哈哈哈",
            sender_name="Alice",
            sender_id=1,
            date=datetime.now(UTC),
        )
    ]

    # 1) No decision model configured -> passes straight to powermemory.add
    monkeypatch.setattr(app_config, "agent_decision_model", None)
    memory._group_memory_inflight_chats.add(chat_id)
    await memory._run_group_memory_update(chat_id, batch, subject, "gm:test:1")
    assert len(add_calls) == 1
    assert chat_id not in memory._group_memory_inflight_chats

    # 2) Decision model marks batch unworthy -> skips powermemory.add, cleans inflight, no requeue
    add_calls.clear()
    settled.clear()
    memory._group_messages_buf.pop(chat_id, None)
    monkeypatch.setattr(app_config, "agent_decision_model", "typesafe/jev-latest")

    async def _unworthy(**kwargs: Any) -> decision.MemoryGateDecision:
        return decision.MemoryGateDecision(
            worthy=False,
            reason="noise",
            probability=0.05,
            confidence=0.95,
            model="jev-latest",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=25),
            latency_ms=8,
        )

    monkeypatch.setattr(decision_gates, "check_memory_worthiness", _unworthy)
    memory._group_memory_inflight_chats.add(chat_id)
    await memory._run_group_memory_update(chat_id, batch, subject, "gm:test:2")
    assert add_calls == []
    assert chat_id not in memory._group_memory_inflight_chats
    assert memory._group_messages_buf.get(chat_id) is None
    assert len(settled) == 1 and settled[0].input_tokens == 25

    # 3) Decision model times out -> fail-open, still runs powermemory.add
    async def _timeout(**kwargs: Any) -> Any:
        raise DecisionTransportError("timeout", timed_out=True)

    monkeypatch.setattr(decision_gates, "check_memory_worthiness", _timeout)
    memory._group_memory_inflight_chats.add(chat_id)
    await memory._run_group_memory_update(chat_id, batch, subject, "gm:test:3")
    assert len(add_calls) == 1
    assert chat_id not in memory._group_memory_inflight_chats


# --------------------------------- 3. Channel comment screening & strategy


@pytest.mark.asyncio
async def test_evaluate_channel_post_gemini_multimodal_and_text_only_skip() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "answers": {
                    "worth_commenting": {
                        "type": "noul",
                        "noul": 0.91,
                        "confidence": 0.91,
                    },
                    "should_create_poll": {
                        "type": "noul",
                        "noul": 0.78,
                        "confidence": 0.78,
                    },
                    "comment_style": {
                        "type": "choice",
                        "choice": "banter",
                        "confidence": 0.84,
                        "probabilities": {
                            "banter": 0.84,
                            "insight": 0.08,
                            "empathy": 0.05,
                            "question": 0.03,
                        },
                    },
                },
                "usage": {"total_input_tokens": 220, "total_output_tokens": 0},
            },
        )

    img = BinaryContent(data=b"\x89PNGfake", media_type="image/png")

    # Gemini Decision supports multimodal -> evaluates image + text in one call
    async with _mock_client(handler) as client:
        gemini_model = GeminiDecisionModel(
            "gemini-decision-2",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="AIza-test",
            http_client=client,
        )
        res = await evaluate_channel_post(
            prompts=["新番这两集大家更喜欢哪一集？", img],
            channel_title="动漫情报站",
            model=gemini_model,
        )

    assert res.worth_commenting is True
    assert res.should_create_poll is True
    assert res.comment_style == "banter"
    assert res.skipped_uninspectable_media is False
    assert "banter" in res.steering_hint()
    assert "投票" in res.steering_hint()
    assert any(
        isinstance(b, dict) and b.get("type") == "image"
        for b in captured["body"]["input"]
    )

    # SystemOne (text-only) encountering image-only post -> pass-through without HTTP call
    http_called = False

    def fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        raise AssertionError("Should not invoke text-only model on media-only post")

    async with _mock_client(fail_handler) as client:
        sys1_model = SystemOneDecisionModel(
            "jev-latest",
            base_url="https://api.typesafe.ai/v1",
            http_client=client,
        )
        # Even when get_input_prompt wrapped the captionless photo in group
        # metadata text, explicit has_text=False prevents blind text-only screening.
        media_only_res = await evaluate_channel_post(
            prompts=["[13:00] 插画频道(-100111): [图片 1]", img],
            channel_title="插画频道",
            has_text=False,
            model=sys1_model,
        )

    assert http_called is False
    assert media_only_res.worth_commenting is True
    assert media_only_res.skipped_uninspectable_media is True


@pytest.mark.asyncio
async def test_wake_gate_ignores_forum_topic_auto_reply_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "nickname", "kmua")
    monkeypatch.setattr(app_config, "agent_decision_wake_disambiguation", True)
    monkeypatch.setattr(app_config, "agent_decision_model", "typesafe/jev-latest")
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    chat_id = -100777112
    await runner.set_chat_model_override(chat_id, None, "decision")

    async def _can_start(_subj: quota.Subject) -> bool:
        return True

    async def _settle(_subj: quota.Subject, _usage: RunUsage) -> None:
        return None

    monkeypatch.setattr(quota, "can_start", _can_start)
    monkeypatch.setattr(quota, "settle", _settle)

    seen: dict[str, Any] = {}

    async def _capture_wake(**kwargs: Any) -> decision.WakeDecision:
        seen.update(kwargs)
        return decision.WakeDecision(
            should_wake=True,
            reason="ok",
            probability=0.9,
            confidence=0.9,
            model="jev-latest",
            protocol="systemone",
            usage=RunUsage(requests=1, input_tokens=10),
            latency_ms=5,
        )

    monkeypatch.setattr(decision_gates, "check_nickname_wake", _capture_wake)

    # Forum topic message: topic_message=True and reply_to_top_message_id=None
    # means reply_to_message is the topic creation header, NOT a user reply.
    topic_msg = _fake_message(
        text="kmua 帮我看看这个",
        chat_id=chat_id,
        reply_to_user=SimpleNamespace(id=1, username="admin", full_name="Admin"),
        reply_to_text="Topic Header",
    )
    topic_msg.topic_message = True
    topic_msg.reply_to_top_message_id = None

    assert await decision.should_wake_on_bare_nickname(
        _fake_client(),
        topic_msg,
        chat_id=chat_id,
        user_id=42,
        sender_name="Bob",
        subject=quota.Subject(user_id=42, chat_id=chat_id, in_group=True),
    )
    assert seen["replied_to_text"] is None
    assert seen["replied_to_sender"] is None


@pytest.mark.asyncio
async def test_channel_comment_screen_fallbacks_and_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_config, "agent_decision_channel_comment_gate", True)
    monkeypatch.setattr(app_config, "agent_trace_enabled", False)

    chat_id = -100999333
    subject = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)
    await runner.set_chat_model_override(chat_id, None, "decision")

    settled: list[RunUsage] = []

    async def _settle(_subj: quota.Subject, usage: RunUsage) -> None:
        settled.append(usage)

    monkeypatch.setattr(quota, "settle", _settle)

    # 1) Unconfigured decision model -> (True, None)
    monkeypatch.setattr(app_config, "agent_decision_model", None)
    ok, hint = await decision.screen_channel_post(
        chat_id=chat_id,
        channel_id=-100111,
        message_id=5,
        prompts="普通频道帖子",
        channel_title="测试频道",
        channel_desc=None,
        subject=subject,
    )
    assert (ok, hint) == (True, None)

    # 2) Decision model flags ad post -> (False, None) and settles decision usage
    monkeypatch.setattr(app_config, "agent_decision_model", "gemini/gemini-decision-2")

    async def _reject_ad(**kwargs: Any) -> decision.ChannelCommentDecision:
        return decision.ChannelCommentDecision(
            worth_commenting=False,
            should_create_poll=False,
            comment_style="banter",
            worth_probability=0.05,
            poll_probability=0.01,
            style_confidence=0.6,
            reason="ad",
            model="gemini-decision-2",
            protocol="gemini_decision",
            usage=RunUsage(requests=1, input_tokens=40),
            latency_ms=15,
        )

    monkeypatch.setattr(decision_gates, "evaluate_channel_post", _reject_ad)
    ok, hint = await decision.screen_channel_post(
        chat_id=chat_id,
        channel_id=-100111,
        message_id=6,
        prompts="限时优惠转发抽奖",
        channel_title="测试频道",
        channel_desc=None,
        subject=subject,
    )
    assert (ok, hint) == (False, None)
    assert len(settled) == 1 and settled[0].input_tokens == 40

    # 3) Decision model fails -> fail-open (True, None)
    async def _fail(**kwargs: Any) -> Any:
        raise DecisionHTTPError("service unavailable", status_code=503)

    monkeypatch.setattr(decision_gates, "evaluate_channel_post", _fail)
    ok, hint = await decision.screen_channel_post(
        chat_id=chat_id,
        channel_id=-100111,
        message_id=7,
        prompts="有内容的帖子",
        channel_title="测试频道",
        channel_desc=None,
        subject=subject,
    )
    assert (ok, hint) == (True, None)


def test_agent_runs_router_vocabulary_includes_decision_gate() -> None:
    from kmua.database import agent_trace
    from kmua.webapp.routers import agent_runs  # noqa: F401 - triggers drift check

    assert "decision_gate" in agent_trace.RUN_KINDS
