from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_ai import ModelMessage
from pyrogram.client import Client as PyrogramClient
from pyrogram.enums import ChatType
from pyrogram.types import Message

from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config

if TYPE_CHECKING:
    from .group_memory import GroupMemoryService
    from .personal_memory import PersonalMemoryService

# Field limits for the prompt-injected user portrait.
MEMORY_SCALAR_FIELDS = ("identity", "personality", "relationship")
MEMORY_LIST_FIELDS = ("interests", "current_focus", "preferences", "open_loops", "notes")
MEMORY_PUBLIC_FIELDS = ("personality", "interests", "relationship", "preferences")
MEMORY_ALL_FIELDS = (
    "identity",
    "personality",
    "interests",
    "current_focus",
    "preferences",
    "open_loops",
    "relationship",
    "notes",
)
_SCALAR_MAX_CHARS: dict[str, int] = {
    "identity": 320,
    "personality": 320,
    "relationship": 400,
}
_LIST_MAX_ITEMS: dict[str, int] = {
    "interests": 6,
    "current_focus": 4,
    "preferences": 6,
    "open_loops": 5,
    "notes": 6,
}
_LIST_ITEM_MAX_CHARS = 180
_BOUNDARY_CHARS = ("。", "！", "？", "；", ";", "，", ",", "、", " ", "\n")

# Maps pre-refactor legacy field names and friendly aliases to canonical UserMemoryProfile fields.
LEGACY_MEMORY_FIELD_MAP: dict[str, str] = {
    "disposition": "personality",
    "interests": "interests",
    "skills": "interests",
    "works": "identity",
    "doings": "current_focus",
    "wishes": "current_focus",
    "worries": "current_focus",
    "attitudes_to_you": "relationship",
    "experiences_with_you": "relationship",
    "extra_info": "notes",
    "rules": "preferences",
    "pref": "preferences",
    "loops": "open_loops",
    "todos": "open_loops",
}


def resolve_memory_field(field_name: str) -> str:
    """Resolve a portrait field name (accepting legacy aliases) or raise ValueError."""
    normalized = field_name.strip().lower()
    if normalized in MEMORY_ALL_FIELDS:
        return normalized
    if normalized in LEGACY_MEMORY_FIELD_MAP:
        return LEGACY_MEMORY_FIELD_MAP[normalized]
    raise ValueError(
        f"Unknown memory field {field_name!r}; supported: {', '.join(MEMORY_ALL_FIELDS)}."
    )


def _smart_truncate(text: str, max_chars: int) -> str:
    """Truncate cleanly at a sentence/clause boundary instead of slicing mid-word."""
    if len(text) <= max_chars:
        return text
    min_cut = int(max_chars * 0.6)
    window = text[:max_chars]
    best = -1
    for sep in _BOUNDARY_CHARS:
        pos = window.rfind(sep)
        if pos >= min_cut and pos > best:
            best = pos
    if best >= min_cut:
        cut = window[: best + (0 if window[best] in (" ", "\n", "，", ",", "、", "；", ";") else 1)].rstrip()
        if cut and cut[-1] not in ("。", "！", "？"):
            return cut + "…"
        return cut or (text[: max_chars - 1].rstrip() + "…")
    return text[: max_chars - 1].rstrip() + "…"


_NULL_PLACEHOLDER_STRINGS = frozenset(
    {"null", "none", "nil", "n/a", "na", "undefined"}
)


def _is_null_placeholder(text: str) -> bool:
    return text.strip().strip("\"'`").strip().casefold() in _NULL_PLACEHOLDER_STRINGS


def _clean_scalar(value: Any, max_chars: int) -> str | None:
    if value is None:
        return None
    if isinstance(value, list):
        parts = [
            str(item).strip()
            for item in value
            if item
            and str(item).strip()
            and not _is_null_placeholder(str(item))
        ]
        text = "；".join(dict.fromkeys(parts))
    else:
        text = str(value).strip()
    if not text or _is_null_placeholder(text):
        return None
    return _smart_truncate(text, max_chars).strip() or None


def _clean_list(value: Any, max_items: int) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str) and _is_null_placeholder(value):
        return []
    raw_items = [value] if isinstance(value, str) else list(value)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item).strip() if item is not None else ""
        if not text or _is_null_placeholder(text):
            continue
        text = _smart_truncate(text, _LIST_ITEM_MAX_CHARS).strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned[-max_items:]


class UserMemoryProfile(BaseModel):
    """Compact, persistent user persona portrait injected at conversation start.

    Public fields (`personality`, `interests`, `preferences`, `relationship`)
    are safe to surface in group chats; private fields (`identity`,
    `current_focus`, `open_loops`, `notes`) are restricted to private chats
    with the user themselves.
    """

    identity: str | None = Field(
        default=None,
        description="称呼/身份背景（如偏好的昵称、职业/专业、生活状态等）",
    )
    personality: str | None = Field(
        default=None,
        description="性格特点与沟通风格（如直爽/内向、喜欢简短或详细回复等）",
    )
    interests: list[str] = Field(
        default_factory=list,
        description="兴趣爱好、擅长技能与日常习惯（短条目列表，最多 6 条）",
    )
    current_focus: list[str] = Field(
        default_factory=list,
        description="近期正在做的事、目标或烦恼（随时间更新，最多 4 条）",
    )
    preferences: list[str] = Field(
        default_factory=list,
        description="用户明确表达的长期交互规则、回复格式/风格偏好与禁忌（最多 6 条）",
    )
    open_loops: list[str] = Field(
        default_factory=list,
        description="尚未闭环的待跟进事项、计划或约定，尽量带日期前缀（如 [2026-12-31] ...，最多 5 条）",
    )
    relationship: str | None = Field(
        default=None,
        description="对 AI 助手的态度、共同经历或相处的默契/梗",
    )
    notes: list[str] = Field(
        default_factory=list,
        description="用户明确要求记住的事实、边界或特殊偏好（最多 6 条）",
    )

    @field_validator("identity", "personality", "relationship", mode="before")
    @classmethod
    def _normalize_scalar(cls, v: Any, info: Any) -> str | None:
        max_chars = _SCALAR_MAX_CHARS.get(info.field_name, 220)
        return _clean_scalar(v, max_chars)

    @field_validator(
        "interests", "current_focus", "preferences", "open_loops", "notes", mode="before"
    )
    @classmethod
    def _normalize_list(cls, v: Any, info: Any) -> list[str]:
        max_items = _LIST_MAX_ITEMS.get(info.field_name, 6)
        return _clean_list(v, max_items)

    def is_empty(self) -> bool:
        return not any(
            (
                self.identity,
                self.personality,
                self.interests,
                self.current_focus,
                self.preferences,
                self.open_loops,
                self.relationship,
                self.notes,
            )
        )

    def to_dict(self, *, is_group_chat: bool = False) -> dict[str, Any]:
        """Serialize non-empty fields, filtering private fields in group chats."""
        allowed = MEMORY_PUBLIC_FIELDS if is_group_chat else MEMORY_ALL_FIELDS
        data: dict[str, Any] = {}
        for name in allowed:
            val = getattr(self, name)
            if val:
                data[name] = list(val) if isinstance(val, list) else val
        return data

    def to_text(self, is_group_chat: bool = False) -> str:
        """Render a concise portrait block for prompt injection or user display."""
        rel_label = f"与{app_config.nickname}的关系"
        labels: tuple[tuple[str, str], ...] = (
            (
                ("personality", "性格与风格"),
                ("interests", "兴趣习惯"),
                ("preferences", "交互偏好"),
                ("relationship", rel_label),
            )
            if is_group_chat
            else (
                ("identity", "身份称呼"),
                ("personality", "性格与风格"),
                ("interests", "兴趣习惯"),
                ("preferences", "交互规则与偏好"),
                ("current_focus", "近期动态"),
                ("open_loops", "待跟进事项"),
                ("relationship", rel_label),
                ("notes", "重要备忘"),
            )
        )
        parts: list[str] = []
        for field_name, label in labels:
            val = getattr(self, field_name)
            if not val:
                continue
            text = "；".join(val) if isinstance(val, list) else val
            parts.append(f"{label}: {text}")
        return "\n".join(parts)

    @classmethod
    def from_any(cls, raw: Any) -> "UserMemoryProfile":
        """Build a profile from either new JSON dicts or legacy pickled ChatMemoryy objects."""
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            raw_dict = dict(raw.__dict__)
            # Legacy Redis pickles unpickle under the ChatMemoryy alias with old keys.
            if any(k in raw_dict for k in LEGACY_MEMORY_FIELD_MAP if k not in MEMORY_ALL_FIELDS):
                return cls.from_legacy_dict(raw_dict)
            return cls.model_validate(raw.model_dump())
        if isinstance(raw, dict):
            if any(k in raw for k in LEGACY_MEMORY_FIELD_MAP if k not in MEMORY_ALL_FIELDS):
                return cls.from_legacy_dict(raw)
            return cls.model_validate(raw)
        if hasattr(raw, "__dict__"):
            return cls.from_legacy_dict(dict(raw.__dict__))
        return cls()

    @classmethod
    def from_legacy_dict(cls, data: dict[str, Any]) -> "UserMemoryProfile":
        """Losslessly convert a legacy 10-field ChatMemoryy payload."""

        def _items(key: str, *, split_clauses: bool = False) -> list[str]:
            val = data.get(key)
            if val is None:
                return []
            raw = [val] if isinstance(val, str) else list(val) if isinstance(val, list) else []
            out: list[str] = []
            for entry in raw:
                if not entry:
                    continue
                s = str(entry).strip()
                if not s:
                    continue
                if split_clauses:
                    for part in s.replace("；", ";").split(";"):
                        p = part.strip()
                        if p:
                            out.append(p)
                else:
                    out.append(s)
            return out

        identity = _clean_scalar(
            _items("identity") or _items("works"), _SCALAR_MAX_CHARS["identity"]
        )
        personality = _clean_scalar(
            _items("personality") or _items("disposition"),
            _SCALAR_MAX_CHARS["personality"],
        )
        relationship = _clean_scalar(
            _items("relationship")
            or (_items("attitudes_to_you") + _items("experiences_with_you")),
            _SCALAR_MAX_CHARS["relationship"],
        )
        interests = _clean_list(
            _items("interests", split_clauses=True) + _items("skills", split_clauses=True),
            _LIST_MAX_ITEMS["interests"],
        )
        current_focus = _clean_list(
            _items("current_focus", split_clauses=True)
            + _items("doings", split_clauses=True)
            + _items("wishes", split_clauses=True)
            + _items("worries", split_clauses=True),
            _LIST_MAX_ITEMS["current_focus"],
        )
        preferences = _clean_list(
            _items("preferences", split_clauses=True)
            + _items("rules", split_clauses=True)
            + _items("pref", split_clauses=True),
            _LIST_MAX_ITEMS["preferences"],
        )
        open_loops = _clean_list(
            _items("open_loops", split_clauses=True)
            + _items("loops", split_clauses=True)
            + _items("todos", split_clauses=True),
            _LIST_MAX_ITEMS["open_loops"],
        )
        notes = _clean_list(
            _items("notes", split_clauses=True) + _items("extra_info", split_clauses=True),
            _LIST_MAX_ITEMS["notes"],
        )
        return cls(
            identity=identity,
            personality=personality,
            interests=interests,
            current_focus=current_focus,
            preferences=preferences,
            open_loops=open_loops,
            relationship=relationship,
            notes=notes,
        )


# Backwards-compatible alias so legacy Redis pickles can still unpickle cleanly.
ChatMemoryy = UserMemoryProfile


class AffectionOption(StrEnum):
    INCREASE = "increase"
    DECREASE = "decrease"
    NO_CHANGE = "no_change"


class AffectionChangeAmplitude(StrEnum):
    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


# nested models fail ollama validation: https://github.com/pydantic/pydantic-ai/issues/607


class UserMemoryResult(BaseModel):
    """Consolidated user portrait update and affection delta from memory_agent.

    Semantics for portrait fields:
    - `None`: keep existing field unchanged.
    - Non-None value: replace that field with the newly consolidated,
      deduplicated portrait content (superseding outdated facts).
    - `clear_fields`: explicitly clear fields whose prior content is no longer valid.
    """

    profile_changed: bool = Field(
        default=True,
        description="本次对话是否包含值得更新画像的新信息；纯闲聊寒暄填 false",
    )
    identity: str | None = Field(
        default=None,
        description="更新后的身份与称呼印象（直接省略主语或用昵称，勿用「用户」）；无变化填 null",
    )
    personality: str | None = Field(
        default=None,
        description="更新后的性格与说话风格印象（简洁自然，勿用「用户」）；无变化填 null",
    )
    interests: list[str] | None = Field(
        default=None,
        description="更新后的完整兴趣/技能/习惯列表（最多 6 条，合并去重）；无变化填 null",
    )
    current_focus: list[str] | None = Field(
        default=None,
        description="更新后的近期动态/目标/烦恼列表（最多 4 条，替换过时项）；无变化填 null",
    )
    preferences: list[str] | None = Field(
        default=None,
        description="更新后的长期交互规则与回复偏好列表（如风格、格式、称呼禁忌、常用工具，最多 6 条）；无变化填 null",
    )
    open_loops: list[str] | None = Field(
        default=None,
        description="更新后的未闭环待跟进事项/计划/约定列表（尽量带 [YYYY-MM-DD] 前缀，已完成项务必移除，最多 5 条）；无变化填 null",
    )
    relationship: str | None = Field(
        default=None,
        description="更新后的与kmua的关系与互动印象（自然备忘口吻，提及自己用kmua或「我」，严禁出现「用户」「AI」「助手」）；无变化填 null",
    )
    notes: list[str] | None = Field(
        default=None,
        description="更新后的重要备忘与偏好列表（最多 6 条，保留有效旧项）；无变化填 null",
    )
    clear_fields: list[str] = Field(
        default_factory=list,
        description="需要清空的过时或错误字段名列表（通常为空）",
    )
    affection_option: AffectionOption = Field(
        description="好感度变化选项，枚举值 increase / decrease / no_change",
    )
    affection_change_amplitude: AffectionChangeAmplitude | None = Field(
        default=None,
        description="好感度变化幅度，枚举值 small / medium / large；no_change 时可填 null",
    )

    @field_validator("identity", "personality", "relationship", mode="before")
    @classmethod
    def _coerce_optional_scalar(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped or _is_null_placeholder(stripped):
                return None
            return stripped
        return v

    @field_validator(
        "interests", "current_focus", "preferences", "open_loops", "notes", mode="before"
    )
    @classmethod
    def _coerce_optional_list(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped or _is_null_placeholder(stripped):
                return None
            return [stripped]
        if isinstance(v, list):
            return [
                str(item).strip()
                for item in v
                if item is not None
                and str(item).strip()
                and not _is_null_placeholder(str(item))
            ]
        return v

    @field_validator("affection_option", mode="before")
    @classmethod
    def _coerce_option(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("affection_change_amplitude", mode="before")
    @classmethod
    def _coerce_amplitude(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip().lower()
            if not stripped or _is_null_placeholder(stripped):
                return None
            return stripped
        return v

    @model_validator(mode="after")
    def _check_amplitude_for_change(self) -> "UserMemoryResult":
        if (
            self.affection_option != AffectionOption.NO_CHANGE
            and self.affection_change_amplitude is None
        ):
            raise ValueError(
                "affection_change_amplitude ('small', 'medium', or 'large') is required "
                "when affection_option is 'increase' or 'decrease'."
            )
        return self

    def apply_to(self, existing: UserMemoryProfile | None) -> UserMemoryProfile:
        """Consolidate this delta onto `existing` without duplicating stale entries."""
        base = existing.model_copy(deep=True) if existing is not None else UserMemoryProfile()
        if not self.profile_changed:
            return base

        data = base.model_dump()
        for raw_field in self.clear_fields:
            try:
                canonical = resolve_memory_field(raw_field)
            except ValueError:
                continue
            data[canonical] = [] if canonical in MEMORY_LIST_FIELDS else None

        for field_name in MEMORY_ALL_FIELDS:
            incoming = getattr(self, field_name)
            if incoming is None:
                continue
            data[field_name] = incoming

        return UserMemoryProfile.model_validate(data)

    def get_affection_change(self) -> int:
        match self.affection_option:
            case AffectionOption.INCREASE:
                match self.affection_change_amplitude:
                    case AffectionChangeAmplitude.SMALL:
                        return 8
                    case AffectionChangeAmplitude.MEDIUM:
                        return 16
                    case AffectionChangeAmplitude.LARGE:
                        return 28
            case AffectionOption.DECREASE:
                match self.affection_change_amplitude:
                    case AffectionChangeAmplitude.SMALL:
                        return -8
                    case AffectionChangeAmplitude.MEDIUM:
                        return -16
                    case AffectionChangeAmplitude.LARGE:
                        return -28
        return 0


class EndTurn(BaseModel):
    reason: str | None


@dataclass
class AskUserOutput:
    """Returned when ask_user output function fires — signals runner to stop silently."""

    question: str


@dataclass
class ContextDeps:
    client: PyrogramClient
    user_id: int
    chat_id: int
    message: Message
    instructions: str = ""
    powermemory: "GroupMemoryService | None" = None
    personal_memory: "PersonalMemoryService | None" = None
    multimodal_model: Any | None = None
    history: list[ModelMessage] = field(default_factory=list)
    tools_called_this_turn: set[str] = field(default_factory=set)
    is_scheduled_run: bool = False
    is_proactive_run: bool = False
    is_companion_run: bool = False

    @property
    def is_private(self) -> bool:
        """The message's chat type, not id equality: an anonymous admin's
        sender id equals the group id, but the chat is still a group."""
        chat = self.message.chat if self.message is not None else None
        return chat is not None and chat.type == ChatType.PRIVATE

    @property
    def is_group_chat(self) -> bool:
        chat = self.message.chat if self.message is not None else None
        return chat is not None and chat.type in GROUP_CHAT_TYPES


@dataclass
class UserData:
    user_id: int
    full_name: str
    username: str | None = None
    config: dict | None = None


@dataclass
class ContextInfo:
    user_data: UserData | None = None
    memory_about_user: UserMemoryProfile | None = None
    append_prompt: str | None = None
    gift_context: str | None = None
    is_group_chat: bool = False

    def to_text(self) -> str:
        """The per-turn instruction block for additional_instructions: user
        profile, memory about the user, affection prompt. Time/msg/chat/reply
        metadata deliberately live in the per-message prompt blocks instead."""
        parts = []
        if self.user_data is not None:
            username = (
                f"@{self.user_data.username}" if self.user_data.username else "无"
            )
            parts.append(
                f"用户信息: 姓名: {self.user_data.full_name}, 用户名: {username}"
            )
        if self.memory_about_user is not None:
            memory_text = self.memory_about_user.to_text(
                is_group_chat=self.is_group_chat
            )
            if memory_text:
                parts.append(f"<user_profile>\n{memory_text}\n</user_profile>")
        if self.gift_context:
            parts.append(f"<gift_context>\n{self.gift_context}\n</gift_context>")
        if self.append_prompt:
            parts.append(f"附加提示: {self.append_prompt}")
        return "\n".join(parts)


@dataclass
class BotLastReply:
    message_id: int
    reply_to_user_id: int
    reply_to_message_id: int
    reply_text: str
    timestamp: float
    original_user_message: str = ""
    full_output: str = ""  # 可能分割成多条消息发送
