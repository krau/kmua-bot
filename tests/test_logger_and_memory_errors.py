from __future__ import annotations

import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAuthenticationError,
)
from pydantic_ai.models.openai._errors import status_error

import kmua.logger  # noqa: F401  # applies RecordException pickle patch
from kmua.common.memory_store import memttlcache
from kmua.logger import logger
from kmua.plugins.agent import memory as memory_mod
from kmua.plugins.agent import quota


def _make_content_filter_error():
    return status_error(
        "group/deepseek-v4.1-flash",
        "openai",
        status_code=400,
        body={
            "code": None,
            "message": "deepseek-v4.1-flash refused this request (safety filter: content_filter)",
            "param": None,
            "type": "invalid_request_error",
        },
        code=None,
        error_type="invalid_request_error",
        message="deepseek-v4.1-flash refused this request (safety filter: content_filter)",
    )


def test_enqueued_logger_handles_unpicklable_dynamic_exception_classes(capsys) -> None:
    buf = io.StringIO()
    handler_id = logger.add(buf, enqueue=True, level="ERROR")
    try:
        # 1. pydantic_ai dynamic _CategorizedHTTPError subclass (exact production error)
        try:
            raise _make_content_filter_error()
        except Exception:
            logger.exception("group memory failed")

        # 2. Local unpicklable exception class (both type and value unpicklable)
        class _LocalUnpicklableError(RuntimeError):
            pass

        try:
            raise _LocalUnpicklableError("local boom")
        except Exception:
            logger.exception("local dynamic error")

        logger.complete()
    finally:
        logger.remove(handler_id)

    err = capsys.readouterr().err
    assert "Logging error in Loguru Handler" not in err
    assert "PicklingError" not in err
    logged = buf.getvalue()
    assert "ModelRequestRejectedError" in logged
    assert "content_filter" in logged
    assert "_LocalUnpicklableError: local boom" in logged


@pytest.fixture
async def clean_memory_state():
    await memttlcache.cache.clear()
    memory_mod._group_messages_buf.clear()
    memory_mod._group_memory_inflight_chats.clear()
    memory_mod._dialogue_turns_buf.clear()
    memory_mod._dialogue_memory_inflight.clear()
    memory_mod._user_messages_buf.clear()
    memory_mod._user_memory_inflight.clear()
    try:
        yield
    finally:
        await memttlcache.cache.clear()
        memory_mod._group_messages_buf.clear()
        memory_mod._group_memory_inflight_chats.clear()
        memory_mod._dialogue_turns_buf.clear()
        memory_mod._dialogue_memory_inflight.clear()
        memory_mod._user_messages_buf.clear()
        memory_mod._user_memory_inflight.clear()


def _make_group_messages(chat_id: int, count: int, text_len: int = 1200):
    now = datetime.now(UTC)
    return [
        memory_mod.GroupMessage(
            chat_id=chat_id,
            message_id=i,
            text=f"msg-{i}-" + ("x" * text_len),
            sender_name="Alice",
            sender_id=1001,
            date=now,
        )
        for i in range(count)
    ]


async def test_group_memory_drops_content_filter_chunk_and_continues(
    clean_memory_state, monkeypatch
) -> None:
    chat_id = -1004416998847
    last_update_key = f"group_memory_update:{chat_id}"
    subject = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)

    calls: list[str] = []

    async def fake_add(batch_text: str, *, infer: bool, chat_id: int):
        calls.append(batch_text)
        if len(calls) == 1:
            raise _make_content_filter_error()
        return SimpleNamespace(results=[{"event": "ADD"}], usage=None)

    monkeypatch.setattr(
        memory_mod, "_get_powermemory", lambda: SimpleNamespace(add=fake_add)
    )
    monkeypatch.setattr(memory_mod.quota, "settle", AsyncMock())

    # Two messages large enough to split into 2 chunks
    batch = _make_group_messages(chat_id, count=2, text_len=1500)
    memory_mod._group_memory_inflight_chats.add(chat_id)
    await memory_mod._run_group_memory_update(chat_id, batch, subject, last_update_key)

    # First chunk rejected & dropped; second chunk still processed
    assert len(calls) == 2
    assert chat_id not in memory_mod._group_memory_inflight_chats
    # Rejected batch MUST NOT be restored into buffer (no poison-pill retry loop)
    assert memory_mod._group_messages_buf.get(chat_id, []) == []
    # Cooldown marker is set
    assert await memttlcache.get(last_update_key) is True


async def test_group_memory_transient_error_requeues_with_backoff(
    clean_memory_state, monkeypatch
) -> None:
    chat_id = -1004416998848
    last_update_key = f"group_memory_update:{chat_id}"
    subject = quota.Subject(user_id=None, chat_id=chat_id, in_group=True)

    # Auth errors are NOT content rejections and should still restore + back off
    async def fake_add(batch_text: str, *, infer: bool, chat_id: int):
        raise ModelAuthenticationError("m", "bad key")

    monkeypatch.setattr(
        memory_mod, "_get_powermemory", lambda: SimpleNamespace(add=fake_add)
    )

    batch = _make_group_messages(chat_id, count=2, text_len=20)
    memory_mod._group_memory_inflight_chats.add(chat_id)
    await memory_mod._run_group_memory_update(chat_id, batch, subject, last_update_key)

    assert len(memory_mod._group_messages_buf[chat_id]) == 2
    assert await memttlcache.get(last_update_key) is True


async def test_user_and_dialogue_memory_drop_rejected_batch(
    clean_memory_state, monkeypatch
) -> None:
    user_id = 1001
    subject = quota.Subject(user_id=user_id, chat_id=user_id, in_group=False)

    monkeypatch.setattr(memory_mod, "_get_memory_agent", lambda: object())
    monkeypatch.setattr(
        memory_mod,
        "update_user_memory",
        AsyncMock(side_effect=ContentFilterError("blocked by safety filter")),
    )

    turn = memory_mod.DialogueTurn(
        chat_id=user_id,
        chat_name="",
        is_group=False,
        date=datetime.now(UTC),
        user_text="flagged text",
        bot_reply="reply",
    )
    memory_mod._dialogue_memory_inflight.add(user_id)
    await memory_mod._run_dialogue_memory_update(
        user_id, [turn], subject, f"dialogue_cd:{user_id}"
    )
    assert memory_mod._dialogue_turns_buf.get(user_id, []) == []
    assert await memttlcache.get(f"dialogue_cd:{user_id}") is True

    msg = memory_mod.UserMessageGlobal(
        chat_id=-1001,
        chat_name="G",
        is_group=True,
        message_id=1,
        date=datetime.now(UTC),
        text="flagged text",
    )
    memory_mod._user_memory_inflight.add(user_id)
    await memory_mod._run_user_memory_update(
        user_id, "formatted", subject, f"user_cd:{user_id}", [msg]
    )
    assert memory_mod._user_messages_buf.get(user_id, []) == []
    assert await memttlcache.get(f"user_cd:{user_id}") is True
