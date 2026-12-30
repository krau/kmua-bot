"""Telegram user profiles for ``user://`` read targets.

Reads are scoped to the current chat: in a group only its members, in a
private chat only the current user. Group reads also include the member's
current role and Telegram-visible custom title/tag. ``?include=`` optionally adds
affection, memory, coins, marriage, activity stats and account data.
"""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic_ai import RunContext
from pyrogram.enums import ChatMemberStatus, ChatType

from kmua import affection, common, database
from kmua.config import app_config

from ...user_memory import (
    delete_user_memory_fact,
    get_user_memory,
    store_user_memory_fact,
)
from .. import datatype
from .media import MediaPayload

_CURRENT_USER_ALIAS = "current"
_RESERVED_USER_NAMES = {"me", "self", "empty"}
_EXTENDED_FIELDS = (
    "affection",
    "memory",
    "coins",
    "marriage",
    "gifts",
    "stats",
    "account",
)


def _profile_photo(chat: Any) -> Any | None:
    """The photo Telegram would show for this user, if any."""
    return (
        getattr(chat, "personal_photo", None)
        or getattr(chat, "photo", None)
        or getattr(chat, "public_photo", None)
    )


def _isoformat(value: Any) -> str | None:
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    return str(isoformat()) if callable(isoformat) else str(value)


def _active_usernames(chat: Any) -> list[str]:
    entries = getattr(chat, "usernames", None)
    names: list[str] = []
    for entry in entries or []:
        name = getattr(entry, "username", None)
        if not name and isinstance(entry, str):
            name = entry
        if not name or getattr(entry, "active", True) is False:
            continue
        name = str(name).strip()
        if name and name not in names:
            names.append(name)
    return names


def _channel_data(channel: Any | None) -> dict[str, Any] | None:
    if channel is None:
        return None
    data: dict[str, Any] = {}
    for key in ("id", "title", "username"):
        value = getattr(channel, key, None)
        if value is not None and value != "":
            data[key] = value
    return data or None


def _birthday_data(birthday: Any | None) -> dict[str, int] | None:
    if birthday is None:
        return None
    data: dict[str, int] = {}
    for key in ("day", "month", "year"):
        value = getattr(birthday, key, None)
        if value is not None:
            data[key] = value
    return data or None


def _group_member_data(member: Any | None) -> dict[str, Any] | None:
    """Current-chat membership details, including Telegram title and tag."""
    if member is None:
        return None
    status = getattr(member, "status", None)
    role = getattr(status, "value", status)
    data: dict[str, Any] = {}
    if role is not None:
        data["role"] = str(role)
        role_name = str(role)
        if role_name in {"owner", "administrator", "creator"}:
            # Supergroup admins expose custom_title; legacy basic groups only
            # populate tag with the admin rank.
            value = getattr(member, "custom_title", None) or getattr(
                member, "tag", None
            )
            key = "custom_title"
        elif role_name in {"member", "restricted"}:
            value = getattr(member, "tag", None)
            key = "tag"
        else:
            value = None
            key = ""
        if isinstance(value, str):
            value = value.strip()
        if key and value:
            data[key] = value
    privileges = getattr(member, "privileges", None)
    is_anonymous = getattr(privileges, "is_anonymous", None)
    if str(role) in {"owner", "administrator", "creator"} and is_anonymous is not None:
        data["is_anonymous"] = is_anonymous
    if str(role) in {"member", "restricted", "banned", "kicked"}:
        raw_until = getattr(member, "until_date", None)
        if raw_until is None and str(role) == "member":
            # Pyrogram maps Bot API ChatMemberMember.until_date here.
            raw_until = getattr(member, "subscription_until_date", None)
        until_date = _isoformat(raw_until)
        if until_date is not None:
            data["until_date"] = until_date
    return data


def _profile_data(chat: Any, *, group_member: Any | None = None) -> dict[str, Any]:
    photo = _profile_photo(chat)
    user = getattr(group_member, "user", None)
    is_bot = getattr(user, "is_bot", None) if user is not None else None
    if is_bot is None:
        is_bot = chat.type == ChatType.BOT
    data: dict[str, Any] = {
        "id": chat.id,
        "is_bot": is_bot,
        "has_photo": photo is not None,
    }
    for key in ("first_name", "last_name", "full_name", "username"):
        value = getattr(chat, key, None)
        if value is None and user is not None:
            value = getattr(user, key, None)
        if value is not None:
            data[key] = value
    bio = getattr(chat, "bio", None)
    if bio is not None:
        data["bio"] = bio
    usernames = _active_usernames(chat)
    if usernames:
        data["active_usernames"] = usernames

    is_premium = getattr(user, "is_premium", None) if user is not None else None
    if is_premium:
        data["is_premium"] = True
    language_code = getattr(user, "language_code", None) if user is not None else None
    if language_code:
        data["language_code"] = language_code

    birthday = getattr(chat, "birthday", None)
    birthday_data = _birthday_data(birthday)
    if birthday_data is not None:
        data["birthday"] = birthday_data

    personal_channel = getattr(chat, "personal_channel", None)
    channel_data = _channel_data(personal_channel)
    if channel_data is not None:
        data["personal_channel"] = channel_data

    member_data = _group_member_data(group_member)
    if member_data is not None:
        data["group_member"] = member_data
    if photo is not None:
        data["avatar"] = f"user://{chat.id}/avatar"
    return data


def _resolve_user_token(token: str, current_id: int) -> int | str:
    """Resolve ``current``, a numeric user id, or a @username."""
    if token.lower() == _CURRENT_USER_ALIAS:
        return current_id
    if token.lstrip("-").isdigit():
        target = int(token)
        if target <= 0:
            raise ValueError("user:// target must be a user id, not a chat id.")
        return target
    username = token.removeprefix("@")
    if not username or token.startswith("+") or username.isdigit():
        raise ValueError("user:// target must be a numeric user id or a @username.")
    if username.lower() in _RESERVED_USER_NAMES:
        raise ValueError(f"user://{username} is not a target; use user://current.")
    return token


def _user_target(rest: str, current_id: int) -> tuple[int | str, bool]:
    """Resolve a ``user://`` path to a user reference and avatar flag."""
    parts = [part for part in rest.split("/") if part]
    avatar = len(parts) > 1 and parts[-1] in ("avatar", "photo")
    if avatar:
        parts.pop()
    if not parts:
        raise ValueError(
            "Missing user:// target; use user://current or user://<user_id>."
        )
    if len(parts) != 1:
        raise ValueError(
            f"Invalid user:// target {rest!r}; use user://<user_id>[/avatar]."
        )
    return _resolve_user_token(parts[0], current_id), avatar


def _user_memory_target(
    rest: str, current_id: int, *, allow_match: bool = False
) -> tuple[int | str, str | None, str | None]:
    """Resolve ``user://<target>/memory[/<field>][?match=<keyword>]``.

    Returns `(target, canonical_field_or_none, match_or_none)`.
    """
    parsed = urlsplit(rest)
    if parsed.fragment:
        raise ValueError("user:// memory targets take no URL fragment.")
    match: str | None = None
    if parsed.query:
        if not allow_match:
            raise ValueError(
                "user:// memory writes take no query parameters; "
                "use user://<target>/memory/<field>."
            )
        query = parse_qs(parsed.query)
        unknown = set(query) - {"match"}
        if unknown:
            raise ValueError(
                f"Unknown query parameter(s): {', '.join(sorted(unknown))}; supported: match."
            )
        vals = query.get("match") or []
        match = vals[0].strip() if vals else None
        if not match:
            raise ValueError("match query parameter must not be empty.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[1] != "memory":
        raise ValueError("Only user://<target>/memory[/<field>] is supported.")
    if len(parts) > 3:
        raise ValueError(
            "Invalid user:// memory target; use user://<target>/memory[/<field>]."
        )
    field: str | None = None
    if len(parts) == 3:
        field = datatype.resolve_memory_field(parts[2])
    return _resolve_user_token(parts[0], current_id), field, match


def _user_query(rest: str) -> tuple[str, tuple[str, ...]]:
    """Split a ``user://`` path into its target path and requested extras."""
    parts = urlsplit(rest)
    query = parse_qs(parts.query)
    unknown = set(query) - {"include"}
    if unknown:
        raise ValueError(
            f"Unknown user:// query parameter(s): {', '.join(sorted(unknown))}; "
            f"supported: include={','.join(_EXTENDED_FIELDS)} (or include=all)."
        )
    requested: set[str] = set()
    for value in query.get("include", []):
        for item in value.split(","):
            field = item.strip().lower()
            if not field:
                continue
            if field == "all":
                requested.update(_EXTENDED_FIELDS)
            elif field in _EXTENDED_FIELDS:
                requested.add(field)
            else:
                raise ValueError(
                    f"Unknown user:// include field {field!r}; supported: "
                    f"{', '.join(_EXTENDED_FIELDS)}, all."
                )
    return parts.path, tuple(field for field in _EXTENDED_FIELDS if field in requested)


async def _extended_profile(
    user_id: int,
    fields: tuple[str, ...],
    *,
    is_group_chat: bool = False,
    is_self: bool = True,
) -> dict[str, Any]:
    """Persistent user state that the basic Telegram profile does not carry."""
    user_data = await database.get_user_by_id(user_id) if fields else None
    data: dict[str, Any] = {}
    if "affection" in fields:
        if user_data is None:
            data["affection"] = None
        else:
            base_val = await affection.get_base_affection(user_id)
            temp_bonus = await affection.get_temporary_affection_bonus(user_id)
            effective = await affection.get_user_affection(user_id)
            score = affection.affection_to_score(effective)
            percentile = await database.get_affection_percentile(effective)
            data["affection"] = {
                "value": effective,
                "base": base_val,
                "temp_bonus": temp_bonus,
                "score": round(score, 4),
                "percentile": round(percentile, 4),
                "rank": round(percentile, 4),
            }
    if "memory" in fields:
        memory = await get_user_memory(user_id)
        if memory is None:
            data["memory"] = None
        else:
            # Never expose private portrait fields in group chats or for other users.
            scoped = memory.to_dict(is_group_chat=(is_group_chat or not is_self))
            data["memory"] = scoped or None
    if "coins" in fields:
        data["coins"] = user_data.user_config.coins if user_data is not None else None
    if "marriage" in fields:
        if user_data is None:
            data["marriage"] = None
        else:
            partner_id = user_data.married_waifu_id
            partner_name = None
            if partner_id is not None:
                partner = await database.get_user_by_id(partner_id)
                partner_name = partner.full_name if partner is not None else None
            data["marriage"] = {
                "is_married": user_data.is_married,
                "partner_id": partner_id,
                "partner_name": partner_name,
                "waifu_mention": user_data.waifu_mention,
            }
    if "gifts" in fields:
        from kmua.gift import effects as gift_effects
        from kmua.gift import service as gift_service

        herbarium = await gift_service.get_herbarium(user_id)
        active_buffs = await gift_effects.get_active_buffs(user_id)
        recent = await gift_effects.get_recent_gift(user_id)
        data["gifts"] = {
            "unlocked_species": sum(1 for e in herbarium if e.unlocked),
            "total_species": len(herbarium),
            "in_bag_total": sum(e.in_bag for e in herbarium),
            "sent_total": sum(e.sent_count for e in herbarium),
            "recent_gift": (
                {
                    "gift_id": recent.gift_id,
                    "display_name": recent.display_name,
                    "rarity_name": recent.rarity_name,
                }
                if recent is not None
                else None
            ),
            "active_buffs": [
                {
                    "name": b.name,
                    "summary": b.summary,
                    "remaining_minutes": max(1, b.remaining_seconds // 60),
                }
                for b in active_buffs
            ],
            "collection": [
                {
                    "gift_id": str(e.gift_id),
                    "name": e.display_name,
                    "in_bag": e.in_bag,
                    "sent": e.sent_count,
                    "max_rarity": e.max_rarity_name or None,
                }
                for e in herbarium
                if e.unlocked
            ],
        }
    if "stats" in fields:
        if user_data is None:
            data["stats"] = None
        else:
            quotes = await database.get_user_quote_count(user_id)
            gifts = await database.count_user_gifts(user_id)
            chats = await database.get_user_chats(user_id)
            data["stats"] = {
                "quote_count": quotes,
                "gift_count": gifts,
                "chat_count": len(chats),
            }
    if "account" in fields:
        if user_data is None:
            data["account"] = None
        else:
            config = user_data.user_config
            data["account"] = {
                "lang": config.lang,
                "is_real_user": user_data.is_real_user,
                "is_blocked": user_data.is_blocked,
                "created_at": (
                    user_data.created_at.isoformat()
                    if user_data.created_at is not None
                    else None
                ),
            }
    return data


async def _load_user(ctx: RunContext[datatype.ContextDeps], target: int | str) -> Any:
    try:
        chat = await ctx.deps.client.get_chat(target)
    except Exception as e:
        raise ValueError(
            f"Cannot read the profile of {target!r}: {e.__class__.__name__}."
        ) from e
    if chat is None:
        raise ValueError(f"No profile found for {target!r}.")
    if chat.type not in (ChatType.PRIVATE, ChatType.BOT):
        raise ValueError(f"{target!r} is not a user profile.")
    return chat


async def _ensure_target_scope(
    ctx: RunContext[datatype.ContextDeps], target: int | str
) -> Any | None:
    """Reject targets outside the current chat before loading their profile."""
    if ctx.deps.is_private:
        if isinstance(target, int) and target != ctx.deps.user_id:
            raise ValueError(
                "In a private chat only the current user's profile is readable."
            )
        return None
    try:
        member = await common.get_chat_member(
            ctx.deps.client,
            ctx.deps.chat_id,
            target,
            use_cache=False,
        )
    except Exception as e:
        raise ValueError(f"User {target} is not a member of this group.") from e
    if (
        member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
        or getattr(member, "is_member", True) is False
    ):
        raise ValueError(f"User {target} is not a member of this group.")
    return member


def _ensure_resolved_scope(ctx: RunContext[datatype.ContextDeps], chat: Any) -> None:
    """Verify that a private-chat username resolved to the current user."""
    if ctx.deps.is_private and chat.id != ctx.deps.user_id:
        raise ValueError(
            "In a private chat only the current user's profile is readable."
        )


async def _download_avatar(
    ctx: RunContext[datatype.ContextDeps], file_id: str, label: str
) -> bytes:
    timeout = app_config.agent_download_timeout or None
    try:
        media = await asyncio.wait_for(
            ctx.deps.client.download_media(file_id, in_memory=True),
            timeout=timeout,
        )
    except TimeoutError as e:
        raise ValueError(f"{label}: download timed out.") from e
    if not isinstance(media, BytesIO):
        raise ValueError(f"Failed to download {label}.")
    data = media.getvalue()
    max_bytes = app_config.agent_download_max_bytes
    if len(data) > max_bytes:
        raise ValueError(f"{label}: file is over the {max_bytes} byte limit.")
    return data


async def _resolve_current_memory_user_id(
    ctx: RunContext[datatype.ContextDeps],
    target: int | str,
    *,
    action: str = "modified",
) -> int:
    if isinstance(target, str):
        chat = await _load_user(ctx, target)
        _ensure_resolved_scope(ctx, chat)
        target_id = chat.id
    else:
        target_id = target
    if target_id <= 0:
        raise ValueError("user:// memory targets must be users, not chats.")
    if target_id != ctx.deps.user_id:
        raise ValueError(f"Only the current user's memory can be {action}.")
    return target_id


_VAULT_WRITE_KINDS = frozenset({"episode", "fact", "preference", "project"})


async def _write_user_memory(
    ctx: RunContext[datatype.ContextDeps], rest: str, content: str
) -> str:
    """Store one fact into the current user's core card or long-term memory vault."""
    if ctx.deps.is_scheduled_run:
        return "Error: Modifying user memory is disabled during scheduled runs."
    parsed = urlsplit(rest)
    parts = [part for part in parsed.path.split("/") if part]
    if (
        not parsed.query
        and not parsed.fragment
        and len(parts) == 3
        and parts[1] == "memory"
        and parts[2].strip().lower() in _VAULT_WRITE_KINDS
    ):
        kind = parts[2].strip().lower()
        target = _resolve_user_token(parts[0], ctx.deps.user_id)
        target_id = await _resolve_current_memory_user_id(
            ctx, target, action="modified"
        )
        pm = getattr(ctx.deps, "personal_memory", None)
        if (
            app_config.agent_user_long_memory
            and pm is not None
            and getattr(pm, "is_ready", False)
        ):
            vis = "shared" if ctx.deps.is_group_chat else "private"
            item_id = await pm.add_direct(
                user_id=target_id,
                content=content,
                kind=kind,
                visibility=vis,
                source_chat_id=ctx.deps.chat_id,
            )
            return f"Stored personal {kind} memory (#{item_id}, visibility={vis})"
        fallback_field = "preferences" if kind == "preference" else "notes"
        await store_user_memory_fact(target_id, fallback_field, content)
        return f"Stored in user memory [{fallback_field}] (long-term vault unavailable)"

    target, field, _ = _user_memory_target(rest, ctx.deps.user_id, allow_match=False)
    target_id = await _resolve_current_memory_user_id(ctx, target, action="modified")
    canonical = field or "notes"
    await store_user_memory_fact(target_id, canonical, content)
    return f"Stored in user memory [{canonical}]"


async def _search_user_memory(
    ctx: RunContext[datatype.ContextDeps],
    rest: str,
    query: str,
    *,
    max_results: int = 5,
) -> str:
    """Semantic search over the current user's personal long-term memory vault."""
    if ctx.deps.is_scheduled_run:
        return "Error: Personal memory search is disabled during scheduled runs."
    parsed = urlsplit(rest)
    if parsed.fragment:
        raise ValueError("user:// memory search takes no URL fragment.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2 or parts[1] != "memory":
        raise ValueError(
            "Invalid user:// search path; use user://current/memory[?kind=episode|fact|preference|project]."
        )
    target = _resolve_user_token(parts[0], ctx.deps.user_id)
    target_id = await _resolve_current_memory_user_id(ctx, target, action="accessed")

    kind: str | None = None
    if parsed.query:
        qs = parse_qs(parsed.query)
        unknown = set(qs) - {"kind"}
        if unknown:
            raise ValueError(
                f"Unknown query parameter(s): {', '.join(sorted(unknown))}; supported: kind."
            )
        vals = qs.get("kind") or []
        if vals:
            cand = vals[0].strip().lower()
            if cand not in ("episode", "fact", "preference", "project"):
                raise ValueError(
                    f"Unknown memory kind {cand!r}; expected episode, fact, preference, or project."
                )
            kind = cand

    pm = getattr(ctx.deps, "personal_memory", None)
    if (
        not app_config.agent_user_long_memory
        or pm is None
        or not getattr(pm, "is_ready", False)
    ):
        return "Personal long-term memory search is not available."

    hits = await pm.search(
        user_id=target_id,
        query=query,
        is_group_chat=ctx.deps.is_group_chat,
        limit=min(max_results, 10),
        kind=kind,
    )
    if not hits:
        return "No matching personal memories found."
    return "\n".join(f"- {h.format_line()}" for h in hits)


async def _delete_user_memory(ctx: RunContext[datatype.ContextDeps], rest: str) -> str:
    """Delete part or all of the current user's core portrait or long-term vault items."""
    if ctx.deps.is_scheduled_run:
        return "Error: Deleting user memory is disabled during scheduled runs."
    if getattr(ctx.deps, "is_proactive_run", False):
        return "Error: Deleting user memory is disabled during proactive check-ins."
    parsed = urlsplit(rest)
    if parsed.fragment:
        raise ValueError("user:// memory targets take no URL fragment.")
    parts = [part for part in parsed.path.split("/") if part]
    # Support deleting a single long-term item: user://current/memory/item/<id>
    if len(parts) == 4 and parts[1] == "memory" and parts[2] == "item":
        if parsed.query:
            raise ValueError("user://current/memory/item/<id> takes no query parameters.")
        target = _resolve_user_token(parts[0], ctx.deps.user_id)
        target_id = await _resolve_current_memory_user_id(
            ctx, target, action="modified"
        )
        if not parts[3].isdigit():
            raise ValueError(f"Invalid personal memory item id {parts[3]!r}.")
        item_id = int(parts[3])
        pm = getattr(ctx.deps, "personal_memory", None)
        if (
            not app_config.agent_user_long_memory
            or pm is None
            or not getattr(pm, "is_ready", False)
        ):
            return "Personal long-term memory vault is not available."
        deleted = await pm.delete_item(target_id, item_id)
        return (
            f"Deleted personal memory item #{item_id}."
            if deleted
            else f"No personal memory item #{item_id} found."
        )
    # Support keyword delete in vault: user://current/memory/items?match=<keyword>
    if len(parts) == 3 and parts[1] == "memory" and parts[2] == "items":
        target = _resolve_user_token(parts[0], ctx.deps.user_id)
        target_id = await _resolve_current_memory_user_id(
            ctx, target, action="modified"
        )
        qs = parse_qs(parsed.query) if parsed.query else {}
        unknown = set(qs) - {"match"}
        if unknown:
            raise ValueError(
                f"Unknown query parameter(s): {', '.join(sorted(unknown))}; supported: match."
            )
        vals = qs.get("match") or []
        match = vals[0].strip() if vals else ""
        if not match:
            raise ValueError(
                "Specify ?match=<keyword> when deleting vault items, e.g. user://current/memory/items?match=..."
            )
        pm = getattr(ctx.deps, "personal_memory", None)
        if (
            not app_config.agent_user_long_memory
            or pm is None
            or not getattr(pm, "is_ready", False)
        ):
            return "Personal long-term memory vault is not available."
        removed = await pm.delete_matching(target_id, match)
        return (
            f"Removed {removed} personal memory item(s) matching {match!r}."
            if removed
            else f"No personal memory items matching {match!r}."
        )

    target, field, match = _user_memory_target(rest, ctx.deps.user_id, allow_match=True)
    target_id = await _resolve_current_memory_user_id(ctx, target, action="modified")
    if match is not None and field is None:
        raise ValueError(
            "Specify a field when using ?match=<keyword>, e.g. user://current/memory/notes?match=..."
        )
    _, summary = await delete_user_memory_fact(target_id, field, match=match)
    return summary


async def _read_user(
    ctx: RunContext[datatype.ContextDeps], rest: str
) -> str | MediaPayload:
    path, include = _user_query(rest)
    target, want_avatar = _user_target(path, ctx.deps.user_id)
    if want_avatar and include:
        raise ValueError(
            "include is only available for profile metadata; call the target "
            "without /avatar for extras, or read /avatar separately."
        )
    group_member = await _ensure_target_scope(ctx, target)
    chat = await _load_user(ctx, target)
    _ensure_resolved_scope(ctx, chat)
    if not want_avatar:
        data = _profile_data(chat, group_member=group_member)
        if include:
            data.update(
                await _extended_profile(
                    chat.id,
                    include,
                    is_group_chat=ctx.deps.is_group_chat,
                    is_self=(chat.id == ctx.deps.user_id),
                )
            )
        return json.dumps(data, ensure_ascii=False, indent=2)

    photo = _profile_photo(chat)
    if photo is None:
        return f"User {chat.id} has no profile photo."
    label = f"profile photo of user {chat.id}"
    return MediaPayload(
        data=await _download_avatar(ctx, photo.big_file_id, label),
        media_type="image/jpeg",
        label=label,
    )


__all__ = [
    "_delete_user_memory",
    "_read_user",
    "_search_user_memory",
    "_write_user_memory",
]
