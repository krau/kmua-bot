"""Private-chat-only IO handlers for `session://` past conversation logs.

Exposes the current user's own past conversation turns with the bot across ALL
chats (both private chats and group chats) while strictly enforcing:
1. Only usable inside a private chat (`ctx.deps.is_private`) and never in
   scheduled runs.
2. Strictly scoped to `AgentRun.user_id == ctx.deps.user_id`.
3. Extracts only the user's own prompt text and the bot's reply (stripping
   system instructions, portrait/memory blocks, and unrelated group history).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import sqlalchemy
from pydantic_ai import RunContext

from kmua import common, database
from kmua.database.models import AgentRun, AgentRunEvent, ChatData

from ... import state
from .. import datatype

_PREVIEW_MAX_CHARS = 70
_SNIPPET_RADIUS = 80
_SEARCH_SCAN_LIMIT = 300
_TURN_TEXT_MAX_CHARS = 1200

_USER_PROFILE_TAG_RE = re.compile(
    r"<(?:user_profile|gift_context|system_reminder)>.*?</(?:user_profile|gift_context|system_reminder)>\s*",
    re.DOTALL,
)

# Both current 6-field portrait labels and legacy 10-field ChatMemoryy labels
# (stored in historical `agent_run_events` before the memory v2 refactor).
_CONTEXT_AND_MEMORY_PREFIXES = (
    "用户信息:",
    "关于用户的画像与记忆:",
    "关于用户的记忆:",
    "最近礼物与效果:",
    "附加提示:",
    # Current 6-field portrait labels
    "身份称呼:",
    "性格与风格:",
    "兴趣习惯:",
    "近期动态:",
    "与你的关系:",
    "与kmua的关系:",
    "重要备忘:",
    # Legacy 10-field ChatMemoryy labels (must be stripped from historical runs)
    "性格:",
    "对你的态度:",
    "兴趣爱好:",
    "正在做的事情:",
    "工作/职业:",
    "愿望/目标:",
    "担忧/烦恼:",
    "技能/专长:",
    "与你的经历:",
    "其他补充信息:",
)


def _fmt_time(dt: datetime | None) -> str:
    if dt is None:
        return "????-??-?? ??:??"
    return dt.strftime("%Y-%m-%d %H:%M")


def _flatten_prompt_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("kind")
                media_type = item.get("media_type")
                if kind == "binary" or media_type:
                    parts.append(f"[{media_type or '媒体'}]")
                elif isinstance(item.get("url"), str):
                    parts.append(f"[链接: {item['url']}]")
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict) and isinstance(content.get("content"), str):
        return content["content"]
    return ""


def _strip_profile_tags(text: str) -> str:
    return _USER_PROFILE_TAG_RE.sub("", text)


def _clean_group_prompt(raw: str) -> str:
    """Extract only the current user's message from a formatted group prompt."""
    raw = _strip_profile_tags(raw)
    marker = "## 当前消息"
    idx = raw.find(marker)
    if idx == -1:
        return raw.strip()
    section = raw[idx + len(marker) :].strip()
    kept: list[str] = []
    in_reply = False
    in_legacy_memory = False
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if in_legacy_memory:
            if stripped.endswith(")"):
                in_legacy_memory = False
            continue
        if stripped.startswith("关于用户的记忆: ("):
            if not stripped.endswith(")"):
                in_legacy_memory = True
            continue
        if stripped.startswith(
            (
                "当前用户:",
                "消息 ID:",
                "消息媒体编号:",
                "reply_chain_depth=",
                *_CONTEXT_AND_MEMORY_PREFIXES,
            )
        ):
            in_reply = False
            continue
        if stripped == "当前用户所回复的消息:":
            in_reply = True
            kept.append("回复消息:")
            continue
        if in_reply and line.startswith("    "):
            if stripped.startswith(("发送者:", "消息内容:", "消息媒体:")):
                kept.append(f"  {stripped}")
            continue
        in_reply = False
        if stripped.startswith("消息内容:"):
            val = stripped.removeprefix("消息内容:").strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1]
            kept.append(val)
        elif stripped.startswith(("消息媒体:", "消息文件名:", "文件内容:")):
            kept.append(stripped)
    return "\n".join(kept).strip()


def _clean_dm_prompt(raw: str) -> str:
    """Strip injected ContextInfo headers and legacy/new memory blocks from DM prompts."""
    cleaned = _strip_profile_tags(raw)
    lines = cleaned.splitlines()
    out: list[str] = []
    in_legacy_memory = False
    for line in lines:
        stripped = line.strip()
        if in_legacy_memory:
            if stripped.endswith(")") and not stripped.startswith("["):
                in_legacy_memory = False
                continue
            if stripped.startswith(_CONTEXT_AND_MEMORY_PREFIXES):
                if stripped.endswith(")"):
                    in_legacy_memory = False
                continue
            # Defensive exit if closing paren was truncated before the actual message.
            in_legacy_memory = False

        if stripped.startswith("[当前消息|"):
            continue
        if stripped.startswith("关于用户的记忆: ("):
            if not stripped.endswith(")"):
                in_legacy_memory = True
            continue
        if stripped.startswith(_CONTEXT_AND_MEMORY_PREFIXES):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _clean_user_prompt(raw: str, *, is_group: bool) -> str:
    text = raw.strip()
    if not text:
        return ""
    if "## 当前消息" in text:
        return _clean_group_prompt(text)
    if (
        "[当前消息|" in text
        or "<user_profile>" in text
        or "<gift_context>" in text
        or "<system_reminder>" in text
        or any(
            line.strip().startswith(_CONTEXT_AND_MEMORY_PREFIXES)
            for line in text.splitlines()[:4]
        )
    ):
        return _clean_dm_prompt(text)
    if is_group:
        return _clean_group_prompt(text)
    return text


def _extract_user_text(run: AgentRun, events: Sequence[AgentRunEvent]) -> str:
    """Extract the user's message text from the run's first model_request event."""
    is_group = run.chat_id is not None and run.chat_id < 0
    for ev in events:
        if ev.kind != "model_request" or not isinstance(ev.payload, dict):
            continue
        messages = ev.payload.get("messages")
        if not isinstance(messages, list):
            continue
        # The last user-prompt part in the first model_request belongs to this turn.
        user_prompts: list[str] = []
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("kind") != "request":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, dict) and part.get("part_kind") == "user-prompt":
                    flat = _flatten_prompt_content(part.get("content"))
                    if flat.strip():
                        user_prompts.append(flat)
        if user_prompts:
            return _clean_user_prompt(user_prompts[-1], is_group=is_group)
    return ""


def _extract_assistant_text(run: AgentRun, events: Sequence[AgentRunEvent]) -> str:
    """Extract the bot's reply from `output_text` or model_response text parts."""
    if run.output_text and run.output_text.strip():
        return run.output_text.strip()
    texts: list[str] = []
    for ev in events:
        if ev.kind != "model_response" or not isinstance(ev.payload, dict):
            continue
        messages = ev.payload.get("messages")
        if not isinstance(messages, list):
            continue
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, dict) and part.get("part_kind") == "text":
                    content = part.get("content")
                    if isinstance(content, str) and content.strip():
                        texts.append(content.strip())
    return "\n".join(texts)


async def _resolve_chat_labels(
    chat_ids: Iterable[int | None], user_id: int
) -> dict[int, str]:
    labels: dict[int, str] = {}
    group_ids: list[int] = []
    for cid in chat_ids:
        if cid is None or cid in labels:
            continue
        if cid == user_id or cid > 0:
            labels[cid] = "私聊"
        else:
            group_ids.append(cid)
    if group_ids:
        async with database.get_session() as session:
            rows = (
                await session.execute(
                    sqlalchemy.select(ChatData.id, ChatData.title).where(
                        ChatData.id.in_(group_ids)
                    )
                )
            ).all()
        titles = {int(r[0]): str(r[1]) for r in rows if r[1]}
        for gid in group_ids:
            title = titles.get(gid)
            labels[gid] = f"群聊「{title}」" if title else f"群聊 {gid}"
    return labels


def _preview(text: str, max_chars: int = _PREVIEW_MAX_CHARS) -> str:
    one_line = " ".join(text.split())
    if not one_line:
        return "(无文本)"
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max_chars - 1] + "…"


def _numbered_lines(header_title: str, text: str, start_line: int, max_lines: int) -> str:
    lines = text.splitlines()
    start_idx = start_line - 1
    if start_idx >= len(lines):
        return f"No lines at start_line={start_line} (total {len(lines)} lines)."
    end_idx = min(start_idx + max_lines, len(lines))
    body: list[str] = []
    if start_idx > 0:
        body.append(f"... ({start_idx} lines above)")
    for i, line in enumerate(lines[start_idx:end_idx], start=start_line):
        body.append(f"{i:4d}: {line}")
    if end_idx < len(lines):
        body.append(f"... ({len(lines) - end_idx} lines below)")
    header = f"{header_title} (lines {start_line}-{end_idx} of {len(lines)})"
    return f"{header}\n{'=' * len(header)}\n" + "\n".join(body)


async def _list_sessions(ctx: RunContext[datatype.ContextDeps], rest: str) -> str:
    """List past conversation sessions for the current user across all chats."""
    parsed = urlsplit(rest)
    query = parse_qs(parsed.query)
    try:
        limit = int(query["limit"][0]) if "limit" in query else 20
        offset = int(query["offset"][0]) if "offset" in query else 0
    except (ValueError, IndexError):
        return "Error: limit and offset must be integers."

    user_id = ctx.deps.user_id
    summaries, first_runs, first_events = await database.list_user_sessions(
        user_id, limit=limit, offset=offset
    )
    if not summaries:
        return "No past conversation sessions found."

    labels = await _resolve_chat_labels((s.chat_id for s in summaries), user_id)
    current_sid = await common.memstore.get(state.session_key(ctx.deps.chat_id, user_id))

    lines = ["session_id | time (UTC) | chat | turns | preview"]
    for s in summaries:
        chat_label = labels.get(s.chat_id, "未知") if s.chat_id is not None else "未知"
        first_run = first_runs.get(s.first_run_id)
        events = first_events.get(s.first_run_id, [])
        snippet = ""
        if first_run is not None:
            snippet = _extract_user_text(first_run, events) or (
                first_run.output_text or ""
            )
        cur_tag = " (current)" if current_sid and s.session_id == current_sid else ""
        t_start = _fmt_time(s.first_started_at)
        t_end = _fmt_time(s.last_started_at)
        t_range = t_start if t_start == t_end else f"{t_start}~{t_end.split(' ')[-1]}"
        lines.append(
            f"{s.session_id}{cur_tag} | {t_range} | {chat_label} | "
            f"{s.turn_count} turns | {_preview(snippet)}"
        )
    return "\n".join(lines)


def _clip_turn_text(text: str, *, clip: bool) -> str:
    if not clip or len(text) <= _TURN_TEXT_MAX_CHARS:
        return text
    omitted = len(text) - _TURN_TEXT_MAX_CHARS
    return (
        f"{text[:_TURN_TEXT_MAX_CHARS]}… "
        f"[已截断 {omitted} 字，完整内容可用 read('session://run/<id>') 查看]"
    )


def _render_session_transcript(
    session_label: str,
    chat_label: str,
    runs_with_events: Sequence[tuple[AgentRun, list[AgentRunEvent]]],
    *,
    clip_turns: bool = True,
) -> str:
    lines = [
        f"# 会话 {session_label} | 位置: {chat_label} | 共 {len(runs_with_events)} 轮",
        "",
    ]
    for idx, (run, events) in enumerate(runs_with_events, start=1):
        ts = _fmt_time(run.started_at)
        user_text = _clip_turn_text(_extract_user_text(run, events), clip=clip_turns)
        bot_text = _clip_turn_text(_extract_assistant_text(run, events), clip=clip_turns)
        lines.append(f"## 第 {idx} 轮 [{ts} UTC] (run #{run.id}, {run.kind})")
        lines.append(f"用户:\n{user_text or '(无文本/仅媒体)'}")
        if bot_text:
            lines.append(f"你(AI):\n{bot_text}")
        elif run.status != "ok":
            lines.append(f"你(AI): ({run.status})")
        lines.append("")
    return "\n".join(lines).rstrip()


async def _read_session(
    ctx: RunContext[datatype.ContextDeps],
    rest: str,
    start_line: int = 1,
    max_lines: int = 200,
    *,
    raw: bool = False,
) -> str:
    """Read one past conversation session (`session://<id>`, `session://latest`, or `session://run/<id>`)."""
    parsed = urlsplit(rest)
    path_clean = parsed.path.strip("/")
    user_id = ctx.deps.user_id

    if not path_clean:
        return await _list_sessions(ctx, rest)

    if path_clean.startswith("run/"):
        run_id_str = path_clean.removeprefix("run/")
        if not run_id_str.isdigit():
            raise ValueError(f"Invalid session run id: {path_clean!r}")
        item = await database.get_user_run_with_events(user_id, int(run_id_str))
        if item is None:
            raise ValueError(f"Session run not found: session://{path_clean}")
        run, events = item
        labels = await _resolve_chat_labels([run.chat_id], user_id)
        chat_label = labels.get(run.chat_id, "未知") if run.chat_id is not None else "未知"
        transcript = _render_session_transcript(
            run.session_id or f"run/{run.id}",
            chat_label,
            [(run, events)],
            clip_turns=False,
        )
        if raw:
            return transcript
        return _numbered_lines(f"session://{path_clean}", transcript, start_line, max_lines)

    session_id = path_clean
    if session_id == "latest":
        current_sid = await common.memstore.get(
            state.session_key(ctx.deps.chat_id, user_id)
        )
        latest = await database.get_latest_user_session_id(
            user_id,
            exclude_session_id=current_sid if isinstance(current_sid, str) else None,
        )
        if latest is None and isinstance(current_sid, str):
            latest = await database.get_latest_user_session_id(user_id)
        if latest is None:
            raise ValueError("No past conversation sessions found.")
        session_id = latest

    runs_with_events = await database.list_user_session_runs_with_events(
        user_id, session_id
    )
    if not runs_with_events:
        raise ValueError(f"Session not found: session://{session_id}")

    first_chat_id = runs_with_events[0][0].chat_id
    labels = await _resolve_chat_labels([first_chat_id], user_id)
    chat_label = (
        labels.get(first_chat_id, "未知") if first_chat_id is not None else "未知"
    )
    transcript = _render_session_transcript(session_id, chat_label, runs_with_events)
    if raw:
        return transcript
    return _numbered_lines(f"session://{session_id}", transcript, start_line, max_lines)


def _match_snippet(
    text: str,
    query: str,
    *,
    pattern: re.Pattern[str] | None,
    case_sensitive: bool,
) -> str | None:
    if not text:
        return None
    if pattern is not None:
        m = pattern.search(text)
        if m is None:
            return None
        start, end = m.start(), m.end()
    else:
        haystack = text if case_sensitive else text.casefold()
        needle = query if case_sensitive else query.casefold()
        pos = haystack.find(needle)
        if pos == -1:
            return None
        start, end = pos, pos + len(needle)

    left = max(0, start - _SNIPPET_RADIUS)
    right = min(len(text), end + _SNIPPET_RADIUS)
    snippet = " ".join(text[left:right].split())
    if left > 0:
        snippet = "…" + snippet
    if right < len(text):
        snippet = snippet + "…"
    return snippet


async def _search_sessions(
    ctx: RunContext[datatype.ContextDeps],
    query: str,
    *,
    max_results: int = 20,
    use_regex: bool = False,
    case_sensitive: bool = True,
) -> str:
    """Search the current user's past conversation turns across all chats."""
    pattern: re.Pattern[str] | None = None
    if use_regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            pattern = re.compile(query, flags)
        except re.error as e:
            return f"Error: Invalid regular expression: {e}"

    user_id = ctx.deps.user_id
    runs_with_events = await database.list_recent_user_conversation_runs_with_events(
        user_id, limit=_SEARCH_SCAN_LIMIT
    )
    if not runs_with_events:
        return f"No past sessions matched '{query}'."

    labels = await _resolve_chat_labels(
        (run.chat_id for run, _ in runs_with_events), user_id
    )
    hits: list[str] = []
    for run, events in runs_with_events:
        if len(hits) >= max_results:
            break
        user_text = _extract_user_text(run, events)
        bot_text = _extract_assistant_text(run, events)
        chat_label = (
            labels.get(run.chat_id, "未知") if run.chat_id is not None else "未知"
        )
        sid = run.session_id or f"run/{run.id}"
        ts = _fmt_time(run.started_at)

        user_snip = _match_snippet(
            user_text, query, pattern=pattern, case_sensitive=case_sensitive
        )
        if user_snip is not None:
            hits.append(
                f"{len(hits) + 1}. [session://{sid}] ({ts} UTC | {chat_label}) 用户: {user_snip}"
            )
            if len(hits) >= max_results:
                break

        bot_snip = _match_snippet(
            bot_text, query, pattern=pattern, case_sensitive=case_sensitive
        )
        if bot_snip is not None:
            hits.append(
                f"{len(hits) + 1}. [session://{sid}] ({ts} UTC | {chat_label}) 你(AI): {bot_snip}"
            )

    if not hits:
        return f"No past sessions matched '{query}'."
    return (
        f"Past session matches for '{query}' ({len(hits)} hits; "
        "use read('session://<session_id>') for full transcript):\n"
        + "\n".join(hits)
    )


__all__ = [
    "_list_sessions",
    "_read_session",
    "_search_sessions",
]
