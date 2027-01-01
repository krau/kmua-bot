import asyncio
import mimetypes
from collections.abc import Iterator
from dataclasses import replace
from io import BytesIO
from typing import Any

import pyrogram
from pydantic_ai import (
    Agent,
    AudioUrl,
    BinaryContent,
    DocumentUrl,
    ImageUrl,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
    VideoUrl,
)
from pydantic_ai.messages import (
    MULTI_MODAL_CONTENT_TYPES,
    ModelMessage,
    ModelRequest,
)
from pyrogram.client import Client as PyrogramClient

from kmua import affection, common
from kmua.common.memory_store import memttlcache
from kmua.common.rich_message import message_plain_text
from kmua.common.utils import GROUP_CHAT_TYPES, is_explicit_reply
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import datatype, input_format, provider, quota, state, trace


def _utf16_len(s: str) -> int:
    """Return the UTF-16 code unit length of a Python str (surrogates counted as 2)."""
    return sum(2 if ord(c) > 0xFFFF else 1 for c in s)


def _utf16_slice(s: str, start: int, end: int) -> str:
    """Slice *s* by UTF-16 code unit offsets [start, end)."""
    result: list[str] = []
    pos = 0
    for ch in s:
        if pos >= end:
            break
        width = 2 if ord(ch) > 0xFFFF else 1
        if pos >= start:
            result.append(ch)
        pos += width
    return "".join(result)


def entities_to_markdown(
    text: str,
    entities: list[pyrogram.types.MessageEntity] | None,
) -> str:
    """Flatten Telegram message entities into a Markdown-like string; entity
    offsets are UTF-16 code units."""
    if not entities:
        return text

    E = pyrogram.enums.MessageEntityType

    # Sort by offset ascending, then by length descending so larger spans
    # come first when two entities start at the same offset.
    sorted_entities = sorted(entities, key=lambda e: (e.offset, -e.length))

    parts: list[str] = []
    cursor: int = 0
    total_utf16 = _utf16_len(text)

    for entity in sorted_entities:
        e_start = entity.offset
        e_end = entity.offset + entity.length

        if e_start >= total_utf16:
            continue
        e_end = min(e_end, total_utf16)

        # Overlaps a previous entity: skip to avoid corrupted markdown.
        if e_start < cursor:
            continue

        if e_start > cursor:
            parts.append(_utf16_slice(text, cursor, e_start))

        span = _utf16_slice(text, e_start, e_end)

        match entity.type:
            case E.TEXT_LINK:
                url = entity.url or ""
                parts.append(f"[{span}]({url})")
            case E.TEXT_MENTION:
                user_id = entity.user.id if entity.user else 0
                name = span
                parts.append(f"[{name}](tg://user?id={user_id})")
            case E.BOLD:
                parts.append(f"**{span}**")
            case E.ITALIC:
                parts.append(f"_{span}_")
            case E.CODE:
                parts.append(f"`{span}`")
            case E.PRE:
                lang = entity.language or ""
                parts.append(f"```{lang}\n{span}\n```")
            case E.STRIKETHROUGH:
                parts.append(f"~~{span}~~")
            case E.SPOILER:
                parts.append(f"||{span}||")
            case E.BLOCKQUOTE:
                quoted = "\n".join(f"> {line}" for line in span.splitlines())
                parts.append(quoted)
            case _:
                parts.append(span)

        cursor = e_end

    if cursor < total_utf16:
        parts.append(_utf16_slice(text, cursor, total_utf16))

    return "".join(parts)


async def _download_media_with_timeout(
    client: PyrogramClient,
    file_id: str,
    timeout: int | None = None,
) -> BytesIO | None:
    """Download media with an optional timeout to prevent long blocking
    (0 disables it, None uses the config default)."""
    timeout_val = timeout if timeout is not None else app_config.agent_download_timeout

    try:
        if timeout_val > 0:
            result = await asyncio.wait_for(
                client.download_media(message=file_id, in_memory=True),
                timeout=timeout_val,
            )
        else:
            result = await client.download_media(message=file_id, in_memory=True)

        if isinstance(result, BytesIO):
            return result
        return None
    except TimeoutError:
        logger.warning(
            f"Download timed out after {timeout_val}s for file_id: {file_id[:20]}..."
        )
        return None
    except Exception as e:
        logger.debug(f"Download failed: {e.__class__.__name__}: {e}")
        return None


def get_agent_affection_prompt(rank: float) -> str | None:
    prompts = app_config.agent_affection_prompts
    sorted_ranks = sorted(prompts.keys(), key=lambda k: float(k), reverse=True)
    for r in sorted_ranks:
        if rank >= float(r):
            return prompts[r]
    return None


async def get_user_affection_prompt(user_id: int) -> str | None:
    """Resolve the static admin-configured affection prompt for `user_id`."""
    affection_rank = await affection.get_affection_rank(user_id)
    return get_agent_affection_prompt(affection_rank)


def format_user_system_reminder(reminder: str | None) -> str | None:
    """Wrap an operator-configured one-shot user reminder for end-of-turn injection."""
    cleaned = (reminder or "").strip()
    if not cleaned:
        return None
    return (
        "<system_reminder>\n"
        f"{cleaned}\n"
        "请在本次回复中以符合你人设的自然语气向对方回应或表达上述反馈，不要提及或暴露这条系统提醒本身。\n"
        "</system_reminder>"
    )


def _needs_fresh_portrait(history: list[ModelMessage]) -> bool:
    """True on the first turn OR on the first turn after handoff compaction.

    Ensures `<user_profile>` is injected once at session start and re-injected
    once after handoff compaction without repeating on ordinary follow-up turns.
    """
    if not history:
        return True
    from pydantic_ai_harness.compaction._summary import is_summary_part

    last_summary_idx = -1
    for idx, msg in enumerate(history):
        if any(is_summary_part(part) for part in getattr(msg, "parts", ())):
            last_summary_idx = idx
    if last_summary_idx == -1:
        return False
    # Check whether any message after the latest compaction already injected <user_profile>.
    for msg in history[last_summary_idx + 1 :]:
        for part in getattr(msg, "parts", ()):
            content = getattr(part, "content", None)
            if isinstance(content, str) and "<user_profile>" in content:
                return False
            if isinstance(content, list) and any(
                isinstance(item, str) and "<user_profile>" in item for item in content
            ):
                return False
    return True


_MEDIA_TYPE_LABELS = {
    pyrogram.enums.MessageMediaType.PHOTO: "图片",
    pyrogram.enums.MessageMediaType.VIDEO: "视频",
    pyrogram.enums.MessageMediaType.AUDIO: "音频",
    pyrogram.enums.MessageMediaType.VOICE: "语音",
    pyrogram.enums.MessageMediaType.DOCUMENT: "文档",
    pyrogram.enums.MessageMediaType.STICKER: "贴纸",
    pyrogram.enums.MessageMediaType.ANIMATION: "动画",
    pyrogram.enums.MessageMediaType.VIDEO_NOTE: "视频消息",
    pyrogram.enums.MessageMediaType.LIVE_PHOTO: "实况照片",
    pyrogram.enums.MessageMediaType.LOCATION: "位置",
    pyrogram.enums.MessageMediaType.VENUE: "地点",
    pyrogram.enums.MessageMediaType.CONTACT: "联系人",
    pyrogram.enums.MessageMediaType.DICE: "骰子",
    pyrogram.enums.MessageMediaType.GAME: "游戏",
    pyrogram.enums.MessageMediaType.GIVEAWAY: "抽奖",
    pyrogram.enums.MessageMediaType.GIVEAWAY_WINNERS: "抽奖结果",
    pyrogram.enums.MessageMediaType.STORY: "故事",
    pyrogram.enums.MessageMediaType.INVOICE: "账单",
    pyrogram.enums.MessageMediaType.PAID_MEDIA: "付费内容",
    pyrogram.enums.MessageMediaType.CHECKLIST: "清单",
    pyrogram.enums.MessageMediaType.UNSUPPORTED: "不支持的内容",
}


def _media_omitted_note(
    media: pyrogram.enums.MessageMediaType,
    media_message: pyrogram.types.Message | None,
) -> str:
    """Placeholder for media the model cannot receive, so it never answers
    as if the message had no media at all."""
    label = _MEDIA_TYPE_LABELS.get(media, "多媒体内容")
    detail = ""
    if (
        media == pyrogram.enums.MessageMediaType.DOCUMENT
        and media_message
        and media_message.document
        and media_message.document.file_name
    ):
        detail = f"《{media_message.document.file_name}》"
    return f"[模型无法处理的内容: {label}{detail}]"


def _is_deleted_message(message: Any) -> bool:
    return bool(getattr(message, "empty", False))


async def _fetch_nearby(
    message: pyrogram.types.Message, include_nearby: int
) -> list[pyrogram.types.Message]:
    """The include_nearby messages before the current one, old to new."""
    if (
        not include_nearby
        or include_nearby <= 0
        or message.chat is None
        or message.chat.id is None
    ):
        return []
    base_id = message.id
    message_ids = [mid for i in range(include_nearby) if (mid := base_id - i - 1) > 0]
    message_ids.reverse()
    if not message_ids:
        return []
    return await common.get_cached_messages_objects(message.chat.id, message_ids)


async def get_input_prompt(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    include_nearby: int = 0,
    ctx: datatype.ContextInfo | Any | None = None,
    coverage: state.PromptCoverage | None = None,
) -> tuple[list[UserContent], bool, dict[str, int]]:
    """Build the user prompt list; the second element is True only when the
    current message (or its direct reply) contributed media, so nearby context
    and deep reply-chain media cannot swap in the multimodal model.

    Group chats always use input_format.build_group_prompt; include_nearby only
    decides whether the 历史消息 section is assembled. Private chats and channel
    comments keep the inline format. The third element maps
    file_unique_id -> media_number for media this turn delivered (empty on the
    legacy path), feeding the coverage cursor so repeated media is referenced,
    not resent.
    """
    is_group = message.chat is not None and message.chat.type in GROUP_CHAT_TYPES
    if is_group:
        nearby = await _fetch_nearby(message, include_nearby)
        prompt, media_meta = await input_format.build_group_prompt(
            client, message, nearby, ctx, coverage=coverage
        )
        needs_multimodal = any(
            isinstance(item, (ImageUrl, AudioUrl, DocumentUrl, VideoUrl, BinaryContent))
            for item in prompt
        )
        return prompt, needs_multimodal, media_meta

    def sender_label(sender: Any) -> str:
        """Label a sender as 'name(id)' so history recall can tell speakers apart."""
        if sender is None:
            return "未知用户"
        name = getattr(sender, "first_name", None) or getattr(sender, "title", None)
        if name:
            sender_id = getattr(sender, "id", None)
            if sender_id is None:
                return name
            return f"{name}({sender_id})"
        if hasattr(sender, "first_name"):
            return "未知用户"
        return "未知频道"

    # 只取当前消息自身的媒体，不含被回复消息的媒体
    def get_media_and_message(
        m: pyrogram.types.Message,
    ) -> tuple[pyrogram.enums.MessageMediaType | None, pyrogram.types.Message | None]:
        if m.media:
            return m.media, m
        return None, None

    async def build_contents_from_message(
        msg: pyrogram.types.Message,
        ctx_text: str | None = None,
        include_media: bool = True,
    ) -> list[UserContent]:
        contents: list[UserContent] = []
        media_included = False
        raw_text = msg.text or msg.caption or ""
        entities = msg.entities or msg.caption_entities
        if not raw_text:
            # rich messages carry no text; render their blocks instead
            raw_text = message_plain_text(msg)
            entities = None
        formatted_text = entities_to_markdown(raw_text, entities)
        if ctx_text and formatted_text:
            text_part = f"{ctx_text}\n\n{formatted_text}".strip()
        else:
            text_part = (ctx_text or formatted_text or "").strip()
        if text_part:
            contents.append(text_part)

        media, media_message = get_media_and_message(msg)

        # Poll: pure-text representation, no multimodal config required
        if (
            media == pyrogram.enums.MessageMediaType.POLL
            and media_message
            and media_message.poll
        ):
            poll = media_message.poll
            poll_type = "quiz" if poll.type == pyrogram.enums.PollType.QUIZ else "poll"
            poll_status = "closed" if poll.is_closed else "active"
            lines = [
                f"[{poll_type}|{poll_status}"
                f"|voters:{poll.total_voter_count}"
                f"{'|multiple_choice' if poll.allows_multiple_answers else ''}"
                f"{'|anonymous' if poll.is_anonymous else ''}]",
                f"Q: {poll.question}",
            ]
            for i, opt in enumerate(poll.options or []):
                marker = ""
                if poll.correct_option_ids is not None and i in poll.correct_option_ids:
                    marker = " ✓"
                lines.append(f"  {i + 1}. {opt.text} ({opt.voter_count} votes){marker}")
            if poll.explanation:
                lines.append(f"Explanation: {poll.explanation}")
            contents.append("\n".join(lines))

        if media and media_message and include_media:
            # Text documents are plain text: readable without multimodal
            # support (only binary media depends on it).
            if media == pyrogram.enums.MessageMediaType.DOCUMENT:
                document = media_message.document
                if (
                    document
                    and document.file_id
                    and document.file_size is not None
                    and document.file_size <= 10 * 1024 * 1024
                ):
                    mime_type = input_format.document_mime(document)
                    if mime_type and mime_type.startswith("text/"):
                        doc_file = await _download_media_with_timeout(
                            client, document.file_id
                        )
                        if doc_file:
                            try:
                                text = doc_file.getvalue().decode("utf-8")
                            except UnicodeDecodeError:
                                logger.debug(
                                    f"text document {document.file_name!r} is not UTF-8"
                                )
                            else:
                                if text.strip():
                                    contents.append(text)
                                    media_included = True
                                else:
                                    logger.debug(
                                        f"text document {document.file_name!r} is empty"
                                    )
            if app_config.agent_multimodal:
                match media:
                    case pyrogram.enums.MessageMediaType.PHOTO:
                        photo = media_message.photo
                        if (
                            "photo" in app_config.agent_multimodal_inputs
                            and photo
                            and photo.file_id
                        ):
                            photo_file = await _download_media_with_timeout(
                                client, photo.file_id
                            )
                            if photo_file:
                                contents.append(
                                    BinaryContent(
                                        data=photo_file.getvalue(),
                                        media_type="image/jpeg",
                                    )
                                )
                                media_included = True
                    case pyrogram.enums.MessageMediaType.VIDEO:
                        video = media_message.video
                        if (
                            video
                            and video.file_id
                            and video.mime_type
                            and video.file_size
                            and video.file_size <= 20 * 1024 * 1024
                        ):
                            if "video" in app_config.agent_multimodal_inputs:
                                video_file = await _download_media_with_timeout(
                                    client, video.file_id
                                )
                                if video_file:
                                    contents.append(
                                        BinaryContent(
                                            data=video_file.getvalue(),
                                            media_type=video.mime_type,
                                        )
                                    )
                                    media_included = True
                    case pyrogram.enums.MessageMediaType.AUDIO:
                        audio = media_message.audio
                        if (
                            audio
                            and audio.file_id
                            and audio.mime_type
                            and audio.file_size
                            and audio.file_size <= 10 * 1024 * 1024
                        ):
                            if "audio" in app_config.agent_multimodal_inputs:
                                audio_file = await _download_media_with_timeout(
                                    client, audio.file_id
                                )
                                if audio_file:
                                    contents.append(
                                        BinaryContent(
                                            data=audio_file.getvalue(),
                                            media_type=audio.mime_type,
                                        )
                                    )
                                    media_included = True
                    case pyrogram.enums.MessageMediaType.VOICE:
                        voice = media_message.voice
                        if (
                            voice
                            and voice.file_id
                            and voice.mime_type
                            and voice.file_size
                            and voice.file_size <= 10 * 1024 * 1024
                        ):
                            if "audio" in app_config.agent_multimodal_inputs:
                                voice_file = await _download_media_with_timeout(
                                    client, voice.file_id
                                )
                                if voice_file:
                                    contents.append(
                                        BinaryContent(
                                            data=voice_file.getvalue(),
                                            media_type=voice.mime_type,
                                        )
                                    )
                                    media_included = True
                    case pyrogram.enums.MessageMediaType.DOCUMENT:
                        document = media_message.document
                        if (
                            document
                            and document.file_id
                            and document.file_size is not None
                            and document.file_size <= 10 * 1024 * 1024
                        ):
                            mime_type = document.mime_type
                            # .txt tg 返回的是 'text/plain; charset=utf-8'
                            # markdown 返回的却是 'text/markdown'...
                            if not mime_type:
                                thetype, _ = mimetypes.guess_type(
                                    document.file_name or ""
                                )
                                mime_type = thetype or "application/octet-stream"
                            if mime_type in app_config.agent_multimodal_inputs:
                                doc_file = await _download_media_with_timeout(
                                    client, document.file_id
                                )
                                if doc_file:
                                    contents.append(
                                        BinaryContent(
                                            data=doc_file.getvalue(),
                                            media_type=mime_type,
                                        )
                                    )
                                    media_included = True
                            elif (
                                mime_type.startswith("image/")
                                and "photo" in app_config.agent_multimodal_inputs
                            ):
                                doc_file = await _download_media_with_timeout(
                                    client, document.file_id
                                )
                                if doc_file:
                                    contents.append(
                                        BinaryContent(
                                            data=doc_file.getvalue(),
                                            media_type=mime_type,
                                        )
                                    )
                                    media_included = True
                    case pyrogram.enums.MessageMediaType.STICKER:
                        sticker = media_message.sticker
                        if (
                            sticker
                            and sticker.file_id
                            and "photo" in app_config.agent_multimodal_inputs
                        ):
                            if sticker.is_animated:
                                pass
                            elif sticker.is_video:
                                sticker_file = await _download_media_with_timeout(
                                    client, sticker.file_id
                                )
                                if sticker_file:
                                    frame = await common.webm_first_frame(
                                        sticker_file.getvalue()
                                    )
                                    if frame:
                                        contents.append(
                                            BinaryContent(
                                                data=frame,
                                                media_type="image/webp",
                                            )
                                        )
                                        media_included = True
                            else:
                                sticker_file = await _download_media_with_timeout(
                                    client, sticker.file_id
                                )
                                if sticker_file:
                                    contents.append(
                                        BinaryContent(
                                            data=sticker_file.getvalue(),
                                            media_type="image/webp",
                                        )
                                    )
                                    media_included = True
        # Unsupported or undeliverable media must not vanish silently: the
        # model would answer as if the message had no media at all. POLL is
        # text-represented above and WEB_PAGE links live in the text part;
        # nearby context media is intentionally skipped (include_media=False).
        if (
            include_media
            and media
            and not media_included
            and media
            not in (
                pyrogram.enums.MessageMediaType.POLL,
                pyrogram.enums.MessageMediaType.WEB_PAGE,
            )
        ):
            contents.append(_media_omitted_note(media, media_message))
        return contents

    user_prompt: list[UserContent] = []
    seen_msg_ids: set[int] = set()

    # 处理回复消息链；话题群组里的自动回复不算用户回复
    reply_chain: list[pyrogram.types.Message] = []
    current = message
    while len(reply_chain) < 10:
        if not is_explicit_reply(current):
            break
        if not current.reply_to_message:
            break
        reply = current.reply_to_message
        if _is_deleted_message(reply):
            break
        reply_chain.append(reply)
        current = reply
    reply_chain.reverse()

    # 检测回复链是否是 bot 与用户交替对话的历史记录（已存在于 message history 中）：
    # 奇数位置为 bot、偶数位置为用户的成对交替，短链遍历完、长链连续满足 6 层即成立；
    # 成立时只保留最后一条（用户直接回复的 bot 消息），避免与 message history 重复。
    _HISTORY_CHAIN_CHECK_DEPTH = 6
    bot_id = client.me.id if client.me else None
    if bot_id is not None and len(reply_chain) >= 2:
        is_history_chain = True
        check_depth = 0
        for i in range(len(reply_chain) - 1, 0, -2):
            bot_msg = reply_chain[i]  # 较新，应为 bot 发送
            user_msg = reply_chain[i - 1]  # 较旧，应为用户发送
            bot_msg_is_bot = (
                bot_msg.from_user is not None and bot_msg.from_user.id == bot_id
            )
            user_msg_is_user = (
                user_msg.from_user is None or user_msg.from_user.id != bot_id
            )
            if not bot_msg_is_bot or not user_msg_is_user:
                is_history_chain = False
                break
            check_depth += 1
            if check_depth >= _HISTORY_CHAIN_CHECK_DEPTH:
                break
        if is_history_chain:
            reply_chain = reply_chain[-1:]

    # 回复链只在最后一条（当前消息直接回复的）中包含媒体
    if reply_chain:
        last_idx = len(reply_chain) - 1
        for idx, reply_msg in enumerate(reply_chain):
            if reply_msg.id in seen_msg_ids:
                continue
            seen_msg_ids.add(reply_msg.id)
            sender_name = sender_label(reply_msg.from_user or reply_msg.sender_chat)
            user_prompt.extend(
                await build_contents_from_message(
                    reply_msg,
                    f"[被引用的消息|发送者:{sender_name}|消息ID:{reply_msg.id}]",
                    include_media=(idx == last_idx),
                )
            )

    if ctx is None:
        ctx_str = ""
    elif isinstance(ctx, datatype.ContextInfo):
        ctx_str = ctx.to_text()
    elif isinstance(ctx, dict):
        ctx_str = "\n".join(f"{k}: {v}" for k, v in ctx.items() if v is not None)
    else:
        ctx_str = str(ctx)
    # This path has no history section, so the label is the only place the
    # model learns the id of the message it is answering. Id-keyed tools
    # (tg sendReaction/reply_to_message_id, chat://media) need it: without it
    # the model makes an id up and hits whichever old message carries it.
    sender = message.sender_chat or message.from_user
    if message.id and message.id > 0:
        current_label = f"[当前消息|发送者:{sender_label(sender)}|消息ID:{message.id}]"
    else:
        current_label = f"[当前消息|发送者:{sender_label(sender)}]"
    ctx_text = f"{current_label}\n{ctx_str}" if ctx_str else current_label
    user_prompt.extend(
        await build_contents_from_message(
            message, ctx_text=ctx_text, include_media=True
        )
    )
    needs_multimodal = any(
        isinstance(item, (ImageUrl, AudioUrl, DocumentUrl, VideoUrl, BinaryContent))
        for item in user_prompt
    )

    return user_prompt, needs_multimodal, {}


async def build_ctx_info(
    message: pyrogram.types.Message,
    user: pyrogram.types.User | pyrogram.types.Chat,
    user_data: Any,
    history: list[ModelMessage],
    is_group_chat: bool,
) -> datatype.ContextInfo | None:
    """Build ContextInfo for the current turn.

    Full user profile, memory, and affection prompt are included on the first
    turn (`history` empty). Recent gift / active buff context is always checked
    so mid-conversation gifts are visible without waiting for `/forget`.
    """
    if user.id is None:
        return None

    from kmua.gift import effects as gift_effects

    gift_parts: list[str] = []
    recent_gift = await gift_effects.get_recent_gift(user.id)
    if recent_gift is not None:
        gift_parts.append(
            f"用户刚刚送了你一件「{recent_gift.rarity_name}·{recent_gift.emoji}{recent_gift.display_name}」"
        )
    active_buffs = await gift_effects.get_active_buffs(user.id)
    if active_buffs:
        buff_str = "、".join(
            f"{b.name}({b.summary}, 剩余{max(1, b.remaining_seconds // 60)}分钟)"
            for b in active_buffs
        )
        gift_parts.append(f"当前生效效果: {buff_str}")
    gift_context = "；".join(gift_parts) if gift_parts else None

    if not _needs_fresh_portrait(history):
        if gift_context is None:
            return None
        return datatype.ContextInfo(
            gift_context=gift_context,
            is_group_chat=is_group_chat,
        )

    is_first_turn = len(history) == 0
    ctx_info = datatype.ContextInfo(
        user_data=(
            datatype.UserData(
                user_id=user.id,
                full_name=user_data.full_name,
                username=user_data.username,
                config={"lang": user_data.user_config.lang}
                if user_data.user_config
                else None,
            )
            if is_first_turn
            else None
        ),
        gift_context=gift_context,
        is_group_chat=is_group_chat,
    )
    from kmua.plugins.agent import user_memory as user_memory_service

    memory = await user_memory_service.get_user_memory(
        user.id, for_prompt=True, touch=True
    )
    if memory is not None:
        ctx_info.memory_about_user = memory

    if (
        ctx_info.user_data is None
        and ctx_info.memory_about_user is None
        and ctx_info.gift_context is None
    ):
        return None
    return ctx_info


def _iter_multimodal_content(value: Any) -> Iterator[Any]:
    if isinstance(value, MULTI_MODAL_CONTENT_TYPES):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_multimodal_content(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_multimodal_content(item)


def _contains_multimodal_content(value: Any) -> bool:
    return next(_iter_multimodal_content(value), None) is not None


def _replace_multimodal_content(
    value: Any, replacements: Iterator[str]
) -> tuple[Any, bool]:
    if isinstance(value, MULTI_MODAL_CONTENT_TYPES):
        return next(replacements), True
    if isinstance(value, list):
        replaced = []
        changed = False
        for item in value:
            new_item, item_changed = _replace_multimodal_content(item, replacements)
            replaced.append(new_item)
            changed = changed or item_changed
        return replaced, changed
    if isinstance(value, tuple):
        replaced_items = []
        changed = False
        for item in value:
            new_item, item_changed = _replace_multimodal_content(item, replacements)
            replaced_items.append(new_item)
            changed = changed or item_changed
        return tuple(replaced_items), changed
    if isinstance(value, dict):
        replaced_dict = {}
        changed = False
        for key, item in value.items():
            new_item, item_changed = _replace_multimodal_content(item, replacements)
            replaced_dict[key] = new_item
            changed = changed or item_changed
        return replaced_dict, changed
    return value, False


def check_needs_multimodal(
    user_prompt: list[UserContent],
    history: list[ModelMessage],
) -> bool:
    if _contains_multimodal_content(user_prompt):
        return True
    for msg in history:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart):
                if _contains_multimodal_content(part.content):
                    return True
            elif isinstance(part, ToolReturnPart):
                if part.has_content() and _contains_multimodal_content(part.content):
                    return True
    return False


def _make_transcribe_agent(model: Any) -> Agent[Any, Any] | None:
    if model is None:
        return None
    return Agent(
        model=model,
        retries=2,
        model_settings=provider.make_model_settings(
            app_config.agent_model_multimodal_options
        ),
        instructions=app_config.agent_multimodal_transcribe_prompt,
        capabilities=[trace.AgentTraceCapability()],
    )


async def _run_transcription(
    agent: Agent[Any, Any], prompt: list[Any], subject: quota.Subject
) -> Any:
    """Describe one media item; recorded as a `transcription` run of its own."""
    async with trace.trace_scope("transcription", model_role="transcribe") as session:
        coro = agent.run(prompt)
        timeout = app_config.agent_model_timeout
        if timeout and timeout > 0:
            result = await asyncio.wait_for(coro, timeout=float(timeout))
        else:
            result = await coro
        # 转写是为主回合服务的独立模型调用, 不计入主回合的 usage: 按同一位付款方结算。
        await quota.settle(subject, result.usage)
        trace.mark_trace(session, usage=result.usage, output=str(result.output))
        return result


def _transcription_request_text(item: Any) -> str:
    media_type = getattr(item, "media_type", "多媒体内容")
    return f"请描述这份多媒体内容（类型: {media_type}），转述其中的关键信息。"


async def _transcribe_one_media(
    agent: Agent[Any, Any], item: Any, subject: quota.Subject
) -> str | None:
    try:
        result = await _run_transcription(
            agent, [_transcription_request_text(item), item], subject
        )
        text = str(result.output).strip()
    except Exception as e:
        logger.error(f"multimodal transcription failed: {e.__class__.__name__} - {e}")
        return None
    return text or None


async def transcribe_binary_content(
    model: Any, data: bytes, media_type: str, subject: quota.Subject
) -> str | None:
    """Describe one raw binary payload for a text-only agent run."""
    agent = _make_transcribe_agent(model)
    if agent is None:
        return None
    return await _transcribe_one_media(
        agent, BinaryContent(data=data, media_type=media_type), subject
    )


async def _transcribe_media_items(
    model: Any,
    media_items: list[Any],
    subject: quota.Subject,
    *,
    failure_text: str,
) -> list[str]:
    """Describe each media item with a text+media user message."""
    transcribe_agent = _make_transcribe_agent(model)
    if transcribe_agent is None:
        return [failure_text] * len(media_items)

    transcriptions: list[str] = []
    for item in media_items:
        text = await _transcribe_one_media(transcribe_agent, item, subject)
        transcriptions.append(text or failure_text)
    return transcriptions


async def transcribe_multimodal_history(
    model: Any, history: list[ModelMessage], subject: quota.Subject
) -> list[ModelMessage]:
    """Replace media in cached requests so text models never receive old media.

    Historical media can predate the current ``transcribe`` mode or come from a
    tool return. Each item is transcribed independently; a failed transcription
    becomes an explicit placeholder rather than leaving the binary in history.
    """
    media_items: list[Any] = []
    for msg in history:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart):
                media_items.extend(_iter_multimodal_content(part.content))
            elif isinstance(part, ToolReturnPart) and part.has_content():
                media_items.extend(_iter_multimodal_content(part.content))
    if not media_items:
        return history

    replacements = await _transcribe_media_items(
        model,
        media_items,
        subject,
        failure_text="[历史多媒体内容转述失败, 已省略]",
    )
    replacement_iter = iter(replacements)
    sanitized: list[ModelMessage] = []
    for msg in history:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue
        parts: list[Any] = []
        changed = False
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and _contains_multimodal_content(
                part.content
            ):
                content, part_changed = _replace_multimodal_content(
                    part.content, replacement_iter
                )
                parts.append(replace(part, content=content))
                changed = changed or part_changed
            elif (
                isinstance(part, ToolReturnPart)
                and part.has_content()
                and _contains_multimodal_content(part.content)
            ):
                content, part_changed = _replace_multimodal_content(
                    part.content, replacement_iter
                )
                parts.append(replace(part, content=content))
                changed = changed or part_changed
            else:
                parts.append(part)
        sanitized.append(replace(msg, parts=parts) if changed else msg)
    return sanitized


async def transcribe_multimodal_content(
    model: Any, user_prompt: list[UserContent], subject: quota.Subject
) -> list[UserContent]:
    """Describe current media and remove every binary before the main run."""
    media_items = list(_iter_multimodal_content(user_prompt))
    if not media_items:
        return user_prompt

    if (
        user_prompt
        and isinstance(user_prompt[0], str)
        and "## 当前消息" in user_prompt[0]
    ):
        transcriptions = await _transcribe_media_items(
            model,
            media_items,
            subject,
            failure_text="[用户发送了多媒体内容, 但转述失败, 已省略]",
        )
        folded = input_format.apply_transcriptions(user_prompt, transcriptions)
        return [
            item for item in folded if not isinstance(item, MULTI_MODAL_CONTENT_TYPES)
        ]

    text_items = [
        item for item in user_prompt if not isinstance(item, MULTI_MODAL_CONTENT_TYPES)
    ]
    transcribe_agent = _make_transcribe_agent(model)
    if transcribe_agent is None:
        return [*text_items, "[用户发送了多媒体内容, 但转述失败, 已省略]"]
    request_items: list[Any] = [*text_items, *media_items]
    if not text_items:
        request_items.insert(0, _transcription_request_text(media_items[0]))
    try:
        result = await _run_transcription(transcribe_agent, request_items, subject)
    except Exception as e:
        logger.error(f"multimodal transcription failed: {e.__class__.__name__} - {e}")
        return [
            *text_items,
            "[用户发送了多媒体内容, 但转述失败, 已省略]",
        ]
    transcription = str(result.output).strip()
    if not transcription:
        return [*text_items, "[用户发送了多媒体内容, 转述为空, 已省略]"]
    logger.debug(f"multimodal transcription: {transcription[:200]}")
    return [*text_items, f"[用户发送了多媒体内容, 模型转述如下]:\n{transcription}"]
