from __future__ import annotations

from types import SimpleNamespace

import httpx
import pyrogram.errors
from pydantic_ai.tools import ToolDefinition

from kmua.common.memory_store import memttlcache
from kmua.plugins.agent.tools import bot as bot_tools
from kmua.plugins.agent.tools.io.prepares import prepare_search
from kmua.plugins.agent.tools.tg_ops import (
    get_chat_allowed_reactions,
    prepare_tg_tools,
    tg,
)
from kmua.services import btts


def _make_ctx(*, chat_id: int, is_group_chat: bool, client=None):
    return SimpleNamespace(
        deps=SimpleNamespace(
            user_id=1001,
            chat_id=chat_id,
            is_group_chat=is_group_chat,
            is_private=not is_group_chat,
            is_scheduled_run=False,
            powermemory=None,
            client=client or SimpleNamespace(),
            message=SimpleNamespace(id=42, chat=SimpleNamespace(id=chat_id)),
        )
    )


async def test_btts_indexed_gates_prepare_search_and_search_messages(
    monkeypatch,
) -> None:
    await memttlcache.delete("btts:indexed_chats")
    client = btts._BTTSClient(api_key="k", api_url="http://btts.local")
    indexed_calls = 0
    search_calls = 0

    async def fake_indexed():
        nonlocal indexed_calls
        indexed_calls += 1
        return [123456], ""

    async def fake_search(**_kwargs):
        nonlocal search_calls
        search_calls += 1
        return btts.SearchResultResponse(
            results=btts.SearchResult(hits=[]), status="ok"
        ), ""

    monkeypatch.setattr(client, "indexed", fake_indexed)
    monkeypatch.setattr(client, "search", fake_search)
    monkeypatch.setattr(btts, "btts_client", client)

    base_desc = "Search targets:\n- chat:// history\n- work:// workspace"

    # Unindexed group hides chat:// and never hits BTTS search.
    unindexed_ctx = _make_ctx(chat_id=-100999999, is_group_chat=True)
    td_unindexed = await prepare_search(
        unindexed_ctx, ToolDefinition(name="search", description=base_desc)  # type: ignore[arg-type]
    )
    assert td_unindexed is not None
    assert "chat://" not in (td_unindexed.description or "")

    msg = await bot_tools.search_messages(unindexed_ctx, "hello")  # type: ignore[arg-type]
    assert "not enabled" in msg
    assert search_calls == 0

    # Indexed supergroup (-100123456 -> 123456) exposes chat:// and uses cached indexed list.
    indexed_ctx = _make_ctx(chat_id=-100123456, is_group_chat=True)
    td_indexed = await prepare_search(
        indexed_ctx, ToolDefinition(name="search", description=base_desc)  # type: ignore[arg-type]
    )
    assert td_indexed is not None
    assert "chat://" in (td_indexed.description or "")
    assert indexed_calls == 1  # served from cache


async def test_btts_404_returns_empty_result_without_error() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(404, text="No results found")
    )
    client = btts._BTTSClient(api_key="k", api_url="http://btts.local")
    client.client = httpx.AsyncClient(transport=transport, base_url="http://btts.local")

    resp, err = await client.search(query="nope", chat_id=123456)
    await client.client.aclose()
    assert err == ""
    assert resp is not None
    assert resp.results.hits == []


async def test_prepare_tg_tools_mirrors_chat_available_reactions() -> None:
    await memttlcache.delete("chat_allowed_reactions:-100501")
    await memttlcache.delete("chat_allowed_reactions:-100502")

    class _ClientNone:
        async def get_chat(self, _cid: int):
            return SimpleNamespace(available_reactions=None)

    class _ClientSome:
        async def get_chat(self, _cid: int):
            return SimpleNamespace(
                available_reactions=SimpleNamespace(
                    all_are_enabled=False,
                    reactions=[
                        SimpleNamespace(emoji="👍"),
                        SimpleNamespace(emoji="❤"),
                        SimpleNamespace(emoji=None, custom_emoji_id=999),
                    ],
                )
            )

    base_desc = (
        "Standard methods:\n"
        "    - sendPhoto: photo\n"
        "    - sendReaction: emoji; message_id is optional. Match the vibe:\n"
        "      warm/friendly: ❤ 🥰 🤗 | teasing ONLY: 😁 🤡\n"
        "    - sendMessage: text"
    )

    # Chat with reactions disabled omits sendReaction and its continuation lines.
    ctx_none = _make_ctx(chat_id=-100501, is_group_chat=True, client=_ClientNone())
    td_none = await prepare_tg_tools(
        ctx_none, ToolDefinition(name="tg", description=base_desc)  # type: ignore[arg-type]
    )
    assert td_none is not None
    assert "sendReaction" not in (td_none.description or "")
    assert "warm/friendly" not in (td_none.description or "")
    assert "sendMessage" in (td_none.description or "")

    # Chat with custom subset injects only the allowed emojis without generic examples.
    ctx_some = _make_ctx(chat_id=-100502, is_group_chat=True, client=_ClientSome())
    td_some = await prepare_tg_tools(
        ctx_some, ToolDefinition(name="tg", description=base_desc)  # type: ignore[arg-type]
    )
    assert td_some is not None
    assert "ONLY allowed in this chat: 👍 ❤" in (td_some.description or "")
    assert "warm/friendly" not in (td_some.description or "")
    assert "sendMessage" in (td_some.description or "")


async def test_send_reaction_normalizes_validates_and_refreshes_on_invalid() -> None:
    chat_id = -100601
    await memttlcache.delete(f"chat_allowed_reactions:{chat_id}")

    sent_reactions: list[str] = []
    chat_state = {
        "reactions": [SimpleNamespace(emoji="👍"), SimpleNamespace(emoji="❤")]
    }
    fail_next = {"value": False}

    class _FakeClient:
        async def get_chat(self, _cid: int):
            return SimpleNamespace(
                available_reactions=SimpleNamespace(
                    all_are_enabled=False,
                    reactions=chat_state["reactions"],
                )
            )

        async def send_reaction(self, *, chat_id: int, message_id: int, emoji: str):
            if fail_next["value"]:
                fail_next["value"] = False
                raise pyrogram.errors.ReactionInvalid()
            sent_reactions.append(emoji)
            return SimpleNamespace(message_id=None)

    ctx = _make_ctx(chat_id=chat_id, is_group_chat=True, client=_FakeClient())

    # Variation selector / skin-tone modifier normalizes to the chat's exact emoji.
    ok1 = await tg(ctx, "sendReaction", {"emoji": "❤️"})  # type: ignore[arg-type]
    assert ok1 == "sendReaction OK."
    ok2 = await tg(ctx, "sendReaction", {"emoji": "👍🏻"})  # type: ignore[arg-type]
    assert ok2 == "sendReaction OK."
    assert sent_reactions == ["❤", "👍"]

    # Disallowed emoji (even if standard, e.g. 🔥 or alias 😂 -> 🤣) is blocked locally.
    bad = await tg(ctx, "sendReaction", {"emoji": "😂"})  # type: ignore[arg-type]
    assert "not allowed in this chat" in bad and "👍 ❤" in bad
    assert len(sent_reactions) == 2

    # Stale cache + ReactionInvalid triggers cache refresh and returns updated list.
    chat_state["reactions"] = [SimpleNamespace(emoji="🔥")]
    fail_next["value"] = True
    stale = await tg(ctx, "sendReaction", {"emoji": "👍"})  # type: ignore[arg-type]
    assert "not allowed in this chat" in stale and "🔥" in stale

    kind, allowed = await get_chat_allowed_reactions(
        ctx.deps.client, chat_id, is_private=False
    )
    assert kind == "some" and allowed == ("🔥",)


async def test_standard_reactions_fetched_dynamically_filtering_premium_and_inactive() -> None:
    await memttlcache.delete("tg:standard_reactions")
    invoke_calls = 0

    class _DynamicClient:
        async def invoke(self, _req):
            nonlocal invoke_calls
            invoke_calls += 1
            return SimpleNamespace(
                reactions=[
                    SimpleNamespace(reaction="👍", inactive=False, premium=False),
                    SimpleNamespace(reaction="🧪", inactive=False, premium=False),
                    SimpleNamespace(reaction="💎", inactive=False, premium=True),
                    SimpleNamespace(reaction="🪦", inactive=True, premium=False),
                ]
            )

    client = _DynamicClient()
    kind, allowed = await get_chat_allowed_reactions(
        client, 1001, is_private=True
    )
    assert kind == "all"
    assert allowed == ("👍", "🧪")
    assert invoke_calls == 1

    # Second call uses cached result without re-invoking MTProto.
    kind2, allowed2 = await get_chat_allowed_reactions(
        client, 1001, is_private=True
    )
    assert kind2 == "all" and allowed2 == ("👍", "🧪")
    assert invoke_calls == 1


def test_friendly_smile_reaction_aliases_do_not_map_to_grinning_face() -> None:
    from kmua.plugins.agent.tools.tg_ops import (
        _REACTION_ALIASES,
        _STANDARD_REACTION_EMOJIS,
        _resolve_reaction_emoji,
    )

    for emoji in ("😊", "😄", "😃", "😀", "🙂", "😅"):
        resolved = _resolve_reaction_emoji(emoji, _STANDARD_REACTION_EMOJIS)
        assert resolved is not None
        assert resolved != "😁"
        assert _REACTION_ALIASES[emoji] != "😁"
    assert _resolve_reaction_emoji("😊", _STANDARD_REACTION_EMOJIS) == "🥰"
    assert _resolve_reaction_emoji("😄", _STANDARD_REACTION_EMOJIS) == "🤗"
    assert _resolve_reaction_emoji("😅", _STANDARD_REACTION_EMOJIS) == "🙈"
