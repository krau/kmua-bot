"""A single tool that calls Telegram methods, using Telegram Bot API naming.

The API mirrors the Telegram Bot API: `method` is a Bot API method name and
`params` uses the Bot API field names. Only a whitelist of sending/expressive
methods is exposed, plus kmua-specific extensions. chat_id defaults to the
current chat; the only other allowed target is the current user.
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pyrogram
import pyrogram.errors
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pyrogram.raw.functions.messages import GetAvailableReactions

from kmua.common.memory_store import memttlcache
from kmua.common.safe_http import DEFAULT_MAX_BYTES, UnsafeUrlError, safe_download_bytes
from kmua.common.utils import forum_thread_id
from kmua.logger import logger

from .. import datatype
from . import block, code_repo, io, workspace

# method -> (pyrogram client method, allowed params, required params)
_METHODS: dict[str, tuple[str, set[str], set[str]]] = {
    "sendMessage": (
        "send_message",
        {"text", "parse_mode", "disable_web_page_preview", "reply_to_message_id"},
        {"text"},
    ),
    "sendPhoto": (
        "send_photo",
        {"photo", "caption", "has_spoiler", "reply_to_message_id"},
        {"photo"},
    ),
    "sendDocument": (
        "send_document",
        {"document", "content", "file_name", "caption", "reply_to_message_id"},
        set(),
    ),
    "sendReaction": (
        "send_reaction",
        {"message_id", "emoji"},
        {"emoji"},
    ),
    "sendPoll": (
        "send_poll",
        {
            "question",
            "options",
            "is_anonymous",
            "allows_multiple_answers",
            "reply_to_message_id",
        },
        {"question", "options"},
    ),
    "sendDice": ("send_dice", {"emoji"}, set()),
    "sendAudio": (
        "send_audio",
        {"audio", "caption", "reply_to_message_id"},
        {"audio"},
    ),
    "sendVideo": (
        "send_video",
        {"video", "caption", "reply_to_message_id"},
        {"video"},
    ),
    "sendVoice": (
        "send_voice",
        {"voice", "caption", "reply_to_message_id"},
        {"voice"},
    ),
    "sendAnimation": (
        "send_animation",
        {"animation", "caption", "reply_to_message_id"},
        {"animation"},
    ),
}

_MEDIA_FIELDS = {
    "photo",
    "document",
    "audio",
    "video",
    "voice",
    "animation",
}

_THREAD_ID_METHODS = frozenset(
    {
        "sendMessage",
        "sendPhoto",
        "sendDocument",
        "sendPoll",
        "sendDice",
        "sendAudio",
        "sendVideo",
        "sendVoice",
        "sendAnimation",
    }
)

# Standard Telegram reaction emojis accepted by messages.SendReaction.
_STANDARD_REACTION_EMOJIS: tuple[str, ...] = (
    "👍", "👎", "❤", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢",
    "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡", "🥱", "🥴", "😍", "🐳",
    "❤‍🔥", "🌚", "🌭", "💯", "🤣", "⚡", "🍌", "🏆", "💔", "🤨", "😐", "🍓",
    "🍾", "💋", "🖕", "😈", "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈",
    "😇", "😨", "🤝", "✍", "🤗", "🫡", "🎅", "🎄", "☃", "💅", "🤪", "🗿",
    "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂", "🤷",
    "🤷‍♀", "😡",
)

# Common non-reaction emojis mapped to the closest standard Telegram reaction
# (applied only when the target emoji is permitted in the chat).
_REACTION_ALIASES: dict[str, str] = {
    "😂": "🤣",
    "😊": "🥰",
    "😄": "🤗",
    "😃": "🤗",
    "😀": "🤗",
    "🙂": "👍",
    "😅": "🙈",
    "😆": "🤣",
    "✨": "🤩",
    "⭐": "🤩",
    "🌟": "🤩",
    "✅": "👍",
    "✔": "👍",
    "❌": "👎",
    "✖": "👎",
    "💪": "🔥",
    "😮": "🤯",
    "😲": "🤯",
    "🥺": "😢",
    "😞": "😢",
    "😔": "😢",
    "💖": "💘",
    "💕": "💘",
    "💗": "💘",
    "💓": "💘",
    "😠": "😡",
    "😪": "😴",
    "🥳": "🎉",
    "👋": "🤗",
    "🙌": "👏",
    "🫶": "❤",
    "💀": "👻",
}

_CHAT_REACTIONS_TTL = 600
_CHAT_REACTIONS_FAIL_TTL = 60
_STANDARD_REACTIONS_CACHE_KEY = "tg:standard_reactions"
_STANDARD_REACTIONS_TTL = 21600
_STANDARD_REACTIONS_FAIL_TTL = 300


async def _get_standard_reactions(
    client: Any, *, refresh: bool = False
) -> tuple[str, ...]:
    """Fetch standard non-premium Telegram reaction emojis via MTProto, cached globally."""
    if not refresh:
        cached = await memttlcache.get(_STANDARD_REACTIONS_CACHE_KEY)
        if isinstance(cached, tuple) and cached:
            return cached

    invoke = getattr(client, "invoke", None)
    if callable(invoke):
        try:
            res = await invoke(GetAvailableReactions(hash=0))
            raw_reactions = getattr(res, "reactions", None) or []
            emojis = tuple(
                r.reaction
                for r in raw_reactions
                if getattr(r, "reaction", None)
                and not getattr(r, "inactive", False)
                and not getattr(r, "premium", False)
            )
            if emojis:
                await memttlcache.set(
                    _STANDARD_REACTIONS_CACHE_KEY,
                    emojis,
                    ttl=_STANDARD_REACTIONS_TTL,
                )
                return emojis
        except Exception as e:
            logger.debug(
                f"tg: GetAvailableReactions failed, using static fallback: "
                f"{e.__class__.__name__}: {e}"
            )

    await memttlcache.set(
        _STANDARD_REACTIONS_CACHE_KEY,
        _STANDARD_REACTION_EMOJIS,
        ttl=_STANDARD_REACTIONS_FAIL_TTL,
    )
    return _STANDARD_REACTION_EMOJIS


def _emoji_key(emoji: str) -> str:
    """Normalize an emoji by stripping variation selectors and skin-tone modifiers."""
    return "".join(
        ch
        for ch in emoji.strip()
        if ch != "\ufe0f" and not (0x1F3FB <= ord(ch) <= 0x1F3FF)
    )


def _resolve_reaction_emoji(
    raw_emoji: str, allowed: tuple[str, ...]
) -> str | None:
    """Match `raw_emoji` (or a close alias) to an exact emoji in `allowed`."""
    key = _emoji_key(raw_emoji)
    if not key:
        return None
    allowed_by_key = {_emoji_key(e): e for e in allowed}
    if key in allowed_by_key:
        return allowed_by_key[key]
    alias = _REACTION_ALIASES.get(key)
    if alias is not None:
        alias_key = _emoji_key(alias)
        if alias_key in allowed_by_key:
            return allowed_by_key[alias_key]
    return None


async def get_chat_allowed_reactions(
    client: Any,
    chat_id: int,
    *,
    is_private: bool,
    refresh: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """Return `(kind, allowed_emojis)` for `chat_id` (`all` | `some` | `none`)."""
    if is_private:
        return "all", await _get_standard_reactions(client, refresh=refresh)

    cache_key = f"chat_allowed_reactions:{chat_id}"
    if not refresh:
        cached = await memttlcache.get(cache_key)
        if isinstance(cached, tuple) and len(cached) == 2:
            if cached[0] == "all":
                return "all", await _get_standard_reactions(client)
            return cached

    try:
        chat = await client.get_chat(chat_id)
        ar = getattr(chat, "available_reactions", None)
        if ar is None:
            result: tuple[str, tuple[str, ...]] = ("none", ())
        elif getattr(ar, "all_are_enabled", False):
            standard = await _get_standard_reactions(client, refresh=refresh)
            result = ("all", standard)
        else:
            reactions = getattr(ar, "reactions", None) or []
            emojis = tuple(
                r.emoji for r in reactions if getattr(r, "emoji", None)
            )
            result = ("some", emojis) if emojis else ("none", ())
        await memttlcache.set(cache_key, result, ttl=_CHAT_REACTIONS_TTL)
        return result
    except Exception as e:
        logger.debug(
            f"tg: failed to fetch available_reactions for chat {chat_id}: "
            f"{e.__class__.__name__}: {e}"
        )
        standard = await _get_standard_reactions(client)
        fallback: tuple[str, tuple[str, ...]] = ("all", standard)
        await memttlcache.set(cache_key, fallback, ttl=_CHAT_REACTIONS_FAIL_TTL)
        return fallback


async def prepare_tg_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Mirror this chat's `available_reactions` into `tg`'s description."""
    if not tool_def.description:
        return tool_def
    kind, allowed = await get_chat_allowed_reactions(
        ctx.deps.client, ctx.deps.chat_id, is_private=ctx.deps.is_private
    )
    new_lines: list[str] = []
    skip_send_reaction_cont = False
    for ln in tool_def.description.splitlines():
        stripped = ln.lstrip()
        if skip_send_reaction_cont:
            if stripped and not stripped.startswith("-"):
                continue
            skip_send_reaction_cont = False
        if stripped.startswith("- sendReaction:"):
            if kind == "none":
                skip_send_reaction_cont = True
                continue
            if kind == "some":
                allowed_str = " ".join(allowed)
                new_lines.append(
                    f"    - sendReaction: emoji (ONLY allowed in this chat: "
                    f"{allowed_str}); message_id is optional (omit it to react "
                    "to the message being answered)"
                )
                skip_send_reaction_cont = True
                continue
        new_lines.append(ln)
    updated = "\n".join(new_lines)
    if updated != tool_def.description:
        tool_def.description = updated
    return tool_def


def _session_key(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Workspace session key: chat id for groups, user id for private chats."""
    deps = ctx.deps
    return str(deps.user_id) if deps.is_private else str(deps.chat_id)


_KMUA_EXTENSIONS = {
    "blockUser",
    "giveGift",
}


def _method_list() -> str:
    standard = ", ".join(sorted(_METHODS))
    ext = ", ".join(sorted(_KMUA_EXTENSIONS))
    return f"{standard}, {ext}"


async def _call_kmua_extension(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any],
    chat_id: int,
) -> str:
    if method == "blockUser":
        try:
            duration = int(params.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            return "Error: blockUser requires duration_minutes (integer)."
        if duration <= 0:
            return "Error: blockUser requires duration_minutes (1-10080)."
        return await block.block_user(
            ctx,
            duration,
            ctx.deps.user_id,
            str(params.get("reason") or ""),
        )
    if method == "giveGift":
        from kmua import gift
        from kmua.gift import service as gift_service

        raw_gid = params.get("gift_id")
        chosen_gid = None
        if raw_gid:
            try:
                chosen_gid = gift.GiftID(str(raw_gid))
            except ValueError:
                chosen_gid = None
        try:
            row = await gift_service.grant_bot_return_gift(
                ctx.deps.user_id, gift_id=chosen_gid
            )
        except ValueError as e:
            return f"Cannot give gift right now: {e}"
        label = gift_service.format_gift_label(row.gift_id, row.rarity)
        return (
            f"Gave the user {label} (saved into their gift bag; "
            "they can check it via /gift in DM). Mention it naturally in your reply."
        )
    return f"Error: Unknown method: {method}"


def _as_message_id(value: Any) -> int | None:
    """value as a Telegram message id, or None when it cannot be one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _as_chat_id(value: Any) -> int | None:
    """value as a Telegram chat id, including negative ids."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        token = value.strip()
        if token.lstrip("-").isdigit():
            return int(token)
    return None


def _resolve_chat_id(
    ctx: RunContext[datatype.ContextDeps], params: dict[str, Any]
) -> tuple[int | None, str | None]:
    """Pop ``chat_id`` and restrict it to the current chat or current user."""
    raw = params.pop("chat_id", None)
    if raw is None:
        return ctx.deps.chat_id, None
    target = _as_chat_id(raw)
    if target is None or target not in (ctx.deps.chat_id, ctx.deps.user_id):
        return None, (
            f"Error: chat_id must be the current chat ({ctx.deps.chat_id}) "
            f"or current user ({ctx.deps.user_id})."
        )
    return target, None


async def _convert_params(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Map Bot API params to pyrogram kwargs. Returns (kwargs, error)."""
    _, allowed, required = _METHODS[method]
    unknown = set(params) - allowed
    if unknown:
        return None, (
            f"Error: Unknown field(s) for {method}: {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )
    if method == "sendDocument" and "content" in params and "document" in params:
        return None, "Error: sendDocument takes either document or content, not both."
    if (
        method == "sendDocument"
        and "content" not in params
        and "document" not in params
    ):
        return None, "Error: sendDocument requires document or content."
    missing = required - set(params)
    if missing:
        return (
            None,
            f"Error: Missing required field(s) for {method}: {', '.join(sorted(missing))}.",
        )
    kwargs: dict[str, Any] = {}
    for key, value in params.items():
        if key == "parse_mode":
            if value is None:
                kwargs[key] = None
            elif isinstance(value, str):
                normalized = value.strip().lower()
                mapping = {
                    "html": pyrogram.enums.ParseMode.HTML,
                    "markdown": pyrogram.enums.ParseMode.MARKDOWN,
                    "markdownv2": pyrogram.enums.ParseMode.MARKDOWN,
                    "markdown2": pyrogram.enums.ParseMode.MARKDOWN,
                    "md": pyrogram.enums.ParseMode.MARKDOWN,
                    "default": pyrogram.enums.ParseMode.DEFAULT,
                    "disabled": pyrogram.enums.ParseMode.DISABLED,
                    "none": None,
                }
                if normalized in mapping:
                    kwargs[key] = mapping[normalized]
                else:
                    return None, (
                        f"Error: Invalid parse_mode '{value}'. "
                        "Allowed: HTML, Markdown, MarkdownV2, disabled, default."
                    )
            elif isinstance(value, pyrogram.enums.ParseMode):
                kwargs[key] = value
            else:
                return None, (
                    f"Error: Invalid parse_mode '{value}'. "
                    "Allowed: HTML, Markdown, MarkdownV2, disabled, default."
                )
            continue
        if key == "reply_to_message_id":
            kwargs["reply_parameters"] = pyrogram.types.ReplyParameters(
                message_id=int(value)
            )
        elif method == "sendReaction" and key == "message_id":
            if value is None:
                # JSON null means "not given": fall through to the default below.
                continue
            target = _as_message_id(value)
            if target is None:
                return None, (
                    f"Error: Invalid message_id for sendReaction: {value!r}. "
                    "Use a positive Telegram message id, or omit message_id to "
                    "react to the message being answered."
                )
            kwargs[key] = target
        elif key == "disable_web_page_preview":
            kwargs["link_preview_options"] = pyrogram.types.LinkPreviewOptions(
                is_disabled=bool(value)
            )
        elif key == "options":
            kwargs["options"] = list(value)
        elif method == "sendDocument" and key == "content":
            kwargs["document"] = _named_media(
                method,
                str(params.get("file_name") or "document.txt"),
                str(value).encode("utf-8"),
            )
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("kmua://")
        ):
            # kmua:// references read a file from the bot's own codebase
            # (read-only, same access as the read tool).
            rest = "/" + value[len("kmua://") :].lstrip("/")
            try:
                agent = await code_repo.get_code_agentfs()
                if agent is None:
                    return None, "Error: Code repository not initialized."
                raw = await agent.fs.read_file(rest)
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
            except Exception as e:
                return None, f"Error: {e}"
            kwargs[key] = _named_media(method, value, raw)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("work://")
        ):
            # work:// references read a file from this session's workspace.
            rest = "/" + value[len("work://") :].lstrip("/")
            try:
                raw = await workspace.read_file_bytes(_session_key(ctx), rest)
            except Exception as e:
                return None, f"Error: {e}"
            kwargs[key] = _named_media(method, value, raw)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("sandbox://")
        ):
            # sandbox:// references read a file from this session's shell
            # sandbox (same symlink-guarded access as the io tools).
            try:
                raw = await io.read_bytes(value, ctx)
            except Exception as e:
                return None, f"Error: {e}"
            kwargs[key] = _named_media(method, value, raw)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith(("http://", "https://"))
        ):
            # Media URLs are downloaded through the SSRF-guarded client so
            # pyrogram never fetches an arbitrary address itself. The in-memory
            # file must carry a .name so pyrogram can infer type and file name
            # (its docs require file-like objects to set ".name").
            try:
                raw = await safe_download_bytes(value, max_bytes=DEFAULT_MAX_BYTES)
            except UnsafeUrlError as e:
                return None, f"Error: {e}"
            except Exception as e:
                return (
                    None,
                    f"Error: Failed to download {key}: {e.__class__.__name__}",
                )
            kwargs[key] = _named_media(method, value, raw)
        elif key in _MEDIA_FIELDS:
            return None, (
                f"Error: {key} must be an http(s) URL, a work:// file reference "
                "or a kmua:// codebase file."
            )
        else:
            kwargs[key] = value
    if method == "sendReaction" and "message_id" not in kwargs:
        if not ctx.deps.message.id:
            return None, (
                "Error: sendReaction requires an explicit message_id when there is "
                "no triggering message."
            )
        # No target given: react to the message being answered. That is the
        # only id this tool can vouch for, so the common case never depends on
        # an id the model had to produce.
        kwargs["message_id"] = ctx.deps.message.id
    return kwargs, None


# Fallback extensions per method when the URL carries no recognizable one.
_DEFAULT_MEDIA_EXT: dict[str, str] = {
    "sendPhoto": ".jpg",
    "sendDocument": ".bin",
    "sendAudio": ".mp3",
    "sendVideo": ".mp4",
    "sendVoice": ".ogg",
    "sendAnimation": ".gif",
}


def _named_media(method: str, url: str, raw: bytes) -> BytesIO:
    """Wrap bytes in a BytesIO carrying a filename for pyrogram.

    url is an http(s) URL, a work:// reference or a plain file name.
    """
    from urllib.parse import unquote, urlparse

    if url.startswith("work://"):
        path_part = url[len("work://") :].lstrip("/")
    elif url.startswith(("http://", "https://")):
        path_part = unquote(urlparse(url).path)
    else:
        path_part = url
    name = path_part.rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        name = "file"
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if not suffix:
        # No extension: fall back to the method's default so pyrogram can
        # infer the media type. Any explicit extension is kept as-is.
        name += _DEFAULT_MEDIA_EXT.get(method, ".bin")
    media = BytesIO(raw)
    media.name = name
    return media


async def tg(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any] = {},
) -> str:
    """Call a Telegram method, using Telegram Bot API naming.

    chat_id is optional: omit it for the current chat, or pass the current
    chat id or current user id. Other targets are rejected.

    Standard methods (params follow Bot API field names; chat_id is accepted by all):
    - sendPhoto: photo (http(s) URL, work:// or kmua:// reference), caption, has_spoiler, reply_to_message_id
    - sendDocument: document (http(s) URL or a work:// / kmua:// reference) OR content (plain text made into the document), plus file_name, caption, reply_to_message_id
    - sendReaction: emoji; message_id is optional (omit it to react to the message being answered). Match the vibe (Chinese/Telegram usage):
      warm/friendly: ❤ 🥰 🤗 😘 | praise/hype: 👍 🔥 🎉 👏 💯 🤩 🫡 | hilarious: 🤣 | shocked/curious: 😱 🤯 🤔 🤨 👀 | sad/shy: 😭 😢 🙈
      deadpan: 😐 🗿 🤷 😴 | teasing/banter/sarcastic ONLY (not for friendly greetings): 😁 (smug/mocking grin), 🤡 (clown/self-own), 🤓 (nerd/nitpick), 🌚 (suggestive/knowing), 😈 (mischievous) | negative: 👎 💩 🤮 🤬
    - sendPoll: question, options (2-8 strings), is_anonymous, allows_multiple_answers, reply_to_message_id
    - sendDice: emoji (🎲 🎯 🎳 🎰 🎲 variants)
    - sendAudio / sendVideo / sendVoice / sendAnimation: the media field, caption, reply_to_message_id
    - sendMessage: text, parse_mode (HTML / MarkdownV2), disable_web_page_preview, reply_to_message_id

    Media fields accept a public http(s) URL, a work:// file reference from this chat's workspace, or a kmua:// codebase file.

    kmua extensions:
    - blockUser: duration_minutes (1-10080), reason (optional).
    - giveGift: optionally send a small spontaneous return gift to the current user's bag when on warm terms (e.g. thanking them for a gift or a heartwarming chat; server enforces affection >= 20 and a 7-day cooldown). Optional param: gift_id (firefly_wind_chime / lucky_clover / amaranth_heart_lamp / mirror_butterfly).

    Note: your text output is automatically sent as a reply to the current user --
          you do not need `sendMessage` for normal replies. Use this tool only when you need some extra message sending beyond the default reply (e.g. reply to others, second message).

    Example: tg("sendPoll", {"question": "Lunch?", "options": ["noodles", "rice"]})
    Example with target: tg("sendMessage", {"chat_id": <current_user_id>, "text": "..."})
    """
    if ctx.deps.message is None:
        return "Error: Current message context is unavailable."

    target_params = dict(params)
    target_chat_id, error = _resolve_chat_id(ctx, target_params)
    if error:
        return error
    assert target_chat_id is not None

    if ctx.deps.is_scheduled_run or getattr(ctx.deps, "is_proactive_run", False):
        run_label = "scheduled runs" if ctx.deps.is_scheduled_run else "proactive check-ins"
        if target_chat_id != ctx.deps.chat_id:
            return f"Error: Cross-chat tg calls are disabled during {run_label}."
        if method in _KMUA_EXTENSIONS:
            return f"Error: {method} is disabled during {run_label}."

    if method in _KMUA_EXTENSIONS:
        return await _call_kmua_extension(ctx, method, target_params, target_chat_id)
    if method not in _METHODS:
        return f"Error: Unknown method: {method}. Supported: {_method_list()}."

    kwargs, error = await _convert_params(ctx, method, target_params)
    if error:
        return error
    assert kwargs is not None

    if method == "sendReaction":
        is_private_target = target_chat_id > 0
        kind, allowed = await get_chat_allowed_reactions(
            ctx.deps.client, target_chat_id, is_private=is_private_target
        )
        if kind == "none":
            return "Error: Reactions are disabled in this chat."
        raw_emoji = str(kwargs.get("emoji") or "")
        resolved = _resolve_reaction_emoji(raw_emoji, allowed)
        if resolved is None:
            if kind == "some":
                return (
                    f"Error: Reaction {raw_emoji!r} is not allowed in this chat. "
                    f"Allowed emojis: {' '.join(allowed)}"
                )
            return (
                f"Error: Reaction {raw_emoji!r} is not a valid Telegram reaction emoji. "
                "Use a standard one such as: 👍 👎 ❤ 🔥 🥰 🤗 👏 🤔 🤯 😱 😢 🎉 🤩 🤣 💯 🙏 👌 👀 🤡 😭 😎"
            )
        kwargs["emoji"] = resolved

    if target_chat_id == ctx.deps.chat_id and method in _THREAD_ID_METHODS:
        thread_id = forum_thread_id(ctx.deps.message)
        if thread_id is not None:
            kwargs.setdefault("message_thread_id", thread_id)

    client_method = _METHODS[method][0]
    try:
        result = await getattr(ctx.deps.client, client_method)(
            chat_id=target_chat_id, **kwargs
        )
    except pyrogram.errors.TopicClosed:
        logger.warning(
            f"tg {method} skipped in chat {target_chat_id}: TopicClosed"
        )
        return (
            f"Error: {method} failed because this forum topic is closed. "
            "Do not retry sending to this topic."
        )
    except (
        pyrogram.errors.ChatWriteForbidden,
        pyrogram.errors.ChatSendPlainForbidden,
        pyrogram.errors.ChatSendMediaForbidden,
    ) as e:
        logger.warning(
            f"tg {method} skipped in chat {target_chat_id}: {e.__class__.__name__}"
        )
        return (
            f"Error: {method} is not permitted in this chat ({e.__class__.__name__}). "
            "Do not retry."
        )
    except pyrogram.errors.ReactionInvalid:
        logger.warning(
            f"tg sendReaction rejected {kwargs.get('emoji')!r} in chat {target_chat_id}; "
            "refreshing available_reactions cache"
        )
        kind, allowed = await get_chat_allowed_reactions(
            ctx.deps.client,
            target_chat_id,
            is_private=target_chat_id > 0,
            refresh=True,
        )
        if kind == "none":
            return "Error: Reactions are disabled in this chat."
        if kind == "some":
            return (
                f"Error: Reaction {kwargs.get('emoji')!r} is not allowed in this chat. "
                f"Allowed emojis: {' '.join(allowed)}"
            )
        return (
            f"Error: Reaction {kwargs.get('emoji')!r} was rejected by Telegram. "
            "Try a common standard reaction such as: 👍 ❤ 🥰 🤗 🔥 🎉 🤣 🤔 🙏"
        )
    except pyrogram.errors.MessageIdInvalid:
        logger.error(f"tg {method} error: target message not in this chat")
        if method == "sendReaction":
            return (
                "Error: sendReaction target is not a message of this chat. "
                "Omit message_id to react to the message being answered."
            )
        return f"Error: {method} failed: MessageIdInvalid"
    except Exception as e:
        logger.error(f"tg {method} error: {e.__class__.__name__}: {e}")
        return f"Error: {method} failed: {e.__class__.__name__}"
    message_id = getattr(result, "id", None) or getattr(result, "message_id", None)
    if isinstance(message_id, int) and message_id > 0:
        if target_chat_id < 0:
            from kmua.common import tgmethod

            await tgmethod.record_chat_latest_message_id(target_chat_id, message_id)
        if method == "sendMessage" and target_chat_id == ctx.deps.chat_id:
            return (
                f"{method} sent (message_id={message_id}). "
                "Already visible in this chat; do not repeat this text in your final reply "
                "(call EndTurn if you have nothing new to add)."
            )
        return f"{method} sent (message_id={message_id})."
    return f"{method} OK."


__all__ = ["get_chat_allowed_reactions", "prepare_tg_tools", "tg"]
