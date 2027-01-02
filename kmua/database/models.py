import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)

from kmua.consts import token_units_to_credits


class Base(DeclarativeBase):
    pass


@dataclass
class UserConfig:
    lang: str = "zh-CN"
    affection: int = 0
    coins: int = 144 * 16
    checkin_last_day: str | None = None
    checkin_streak: int = 0
    claimed_milestones: list[str] = field(default_factory=list)
    unlocked_milestones: list[str] = field(default_factory=list)
    daily_quests: dict[str, Any] = field(default_factory=dict)
    herbarium_unlocked: dict[str, int] = field(default_factory=dict)
    # One-shot operator-configured system reminder injected on the user's next
    # agent turn (e.g. sponsor thank-you feedback) and cleared once delivered.
    agent_system_reminder: str | None = None

    @classmethod
    def from_dict(cls, data: dict | None) -> "UserConfig":
        if data is None:
            return cls()
        raw_claimed = data.get("claimed_milestones")
        claimed = (
            [str(x) for x in raw_claimed if isinstance(x, str)]
            if isinstance(raw_claimed, list)
            else []
        )
        raw_unlocked = data.get("unlocked_milestones")
        unlocked = (
            [str(x) for x in raw_unlocked if isinstance(x, str)]
            if isinstance(raw_unlocked, list)
            else []
        )
        raw_quests = data.get("daily_quests")
        quests = dict(raw_quests) if isinstance(raw_quests, dict) else {}
        raw_herb = data.get("herbarium_unlocked")
        herb_unlocked: dict[str, int] = {}
        if isinstance(raw_herb, dict):
            for k, v in raw_herb.items():
                try:
                    r = int(v)
                except (TypeError, ValueError):
                    continue
                if r > 0:
                    herb_unlocked[str(k)] = r
        raw_last_day = data.get("checkin_last_day")
        last_day = str(raw_last_day) if isinstance(raw_last_day, str) and raw_last_day else None
        raw_reminder = data.get("agent_system_reminder")
        reminder = (
            raw_reminder.strip()
            if isinstance(raw_reminder, str) and raw_reminder.strip()
            else None
        )
        try:
            streak = max(0, int(data.get("checkin_streak", 0) or 0))
        except (TypeError, ValueError):
            streak = 0
        return cls(
            lang=data.get("lang", "zh-CN"),
            coins=data.get("coins", 144 * 16),
            affection=data.get("affection", 0),
            checkin_last_day=last_day,
            checkin_streak=streak,
            claimed_milestones=claimed,
            unlocked_milestones=unlocked,
            daily_quests=quests,
            herbarium_unlocked=herb_unlocked,
            agent_system_reminder=reminder,
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ChatConfig:
    waifu_enabled: bool = True
    delete_events_enabled: bool = False
    unpin_channel_pin_enabled: bool = False
    quote_probability: float = 0.001
    quote_pin_message: bool = True
    title_permissions: dict | None = None
    greeting: str | None = None
    ai_reply: bool = True
    ai_reply_other_bots_enabled: bool = False
    ai_comment: bool = False
    setu_enabled: bool = True
    convert_b23_enabled: bool = True
    parse_links_enabled: bool = True
    parse_artwork_enabled: bool = True
    parse_sites_enabled: dict[str, bool] = field(default_factory=dict)
    pick_bottle_enabled: bool = True
    group_memory_enabled: bool = True
    sticker_memory_enabled: bool = True
    parse_wechat_enabled: bool = True
    rss_agent_summary: bool = False
    rss_agent_broadcast: bool = False
    verify_enabled: bool = False
    verify_strategy: str = "all"
    verify_method: str = "math_easy"
    verify_max_attempts: int = 3
    verify_timeout_seconds: int = 120
    verify_fail_action: str = "kick"
    verify_questions: list[dict] = field(
        default_factory=list
    )  # [{"question": str, "options": [str], "answers": [str]}]
    lang: str = "zh-CN"

    @classmethod
    def from_dict(cls, data: dict | None) -> "ChatConfig":
        if data is None:
            return cls()
        raw_perms = data.get("title_permissions", {})
        if isinstance(raw_perms, str):
            try:
                parsed = json.loads(raw_perms)
                raw_perms = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                raw_perms = {}
        elif raw_perms is not None and not isinstance(raw_perms, dict):
            raw_perms = {}
        raw_sites = data.get("parse_sites_enabled")
        parse_sites = raw_sites if isinstance(raw_sites, dict) else {}
        raw_questions = data.get("verify_questions")
        verify_questions = raw_questions if isinstance(raw_questions, list) else []
        return cls(
            waifu_enabled=data.get("waifu_enabled", True),
            delete_events_enabled=data.get("delete_events_enabled", False),
            unpin_channel_pin_enabled=data.get("unpin_channel_pin_enabled", False),
            quote_probability=data.get("quote_probability", 0.001),
            quote_pin_message=data.get("quote_pin_message", False),
            title_permissions=raw_perms,
            greeting=data.get("greeting", None),
            ai_reply=data.get("ai_reply", True),
            ai_reply_other_bots_enabled=data.get("ai_reply_other_bots_enabled", False),
            setu_enabled=data.get("setu_enabled", True),
            convert_b23_enabled=data.get("convert_b23_enabled", False),
            parse_links_enabled=data.get("parse_links_enabled", True),
            parse_artwork_enabled=data.get("parse_artwork_enabled", True),
            parse_sites_enabled=parse_sites,
            pick_bottle_enabled=data.get("pick_bottle_enabled", True),
            ai_comment=data.get("ai_comment", False),
            group_memory_enabled=data.get("group_memory_enabled", True),
            sticker_memory_enabled=data.get("sticker_memory_enabled", True),
            parse_wechat_enabled=data.get("parse_wechat_enabled", True),
            rss_agent_summary=data.get("rss_agent_summary", False),
            rss_agent_broadcast=data.get("rss_agent_broadcast", False),
            verify_enabled=data.get("verify_enabled", False),
            verify_strategy=data.get("verify_strategy", "all"),
            verify_method=data.get("verify_method", "math_easy"),
            verify_max_attempts=data.get("verify_max_attempts", 3),
            verify_timeout_seconds=data.get("verify_timeout_seconds", 120),
            verify_fail_action=data.get("verify_fail_action", "kick"),
            verify_questions=verify_questions,
            lang=data.get("lang", "zh-CN"),
        )

    def to_dict(self) -> dict:
        return asdict(self)


class UserChatAssociation(Base):
    __tablename__ = "user_chat_association"
    __table_args__ = (
        sa.Index(
            "ix_uca_chat_waifu_partial",
            "chat_id",
            "waifu_id",
            postgresql_where=sa.text("waifu_id IS NOT NULL"),
            sqlite_where=sa.text("waifu_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_uca_chat_bot_admin_partial",
            "chat_id",
            "user_id",
            postgresql_where=sa.text("is_bot_admin IS TRUE"),
            sqlite_where=sa.text("is_bot_admin = 1"),
        ),
    )

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="CASCADE"),
        primary_key=True,
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("chat_data.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )

    waifu_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_bot_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    promoted_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Read by the panel's "recent activity" counters, which filter a date window
    # over the whole table.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class UserData(Base):
    __tablename__ = "user_data"
    __table_args__ = (
        sa.Index(
            "ix_user_data_married_waifu_partial",
            "married_waifu_id",
            postgresql_where=sa.text("married_waifu_id IS NOT NULL"),
            sqlite_where=sa.text("married_waifu_id IS NOT NULL"),
        ),
        sa.Index(
            "ix_user_data_is_bot_partial",
            "id",
            postgresql_where=sa.text("is_bot IS TRUE"),
            sqlite_where=sa.text("is_bot = 1"),
        ),
        sa.Index(
            "ix_user_data_is_married_partial",
            "id",
            postgresql_where=sa.text("is_married IS TRUE"),
            sqlite_where=sa.text("is_married = 1"),
        ),
        sa.Index(
            "ix_user_data_is_global_admin_partial",
            "id",
            postgresql_where=sa.text("is_bot_global_admin IS TRUE"),
            sqlite_where=sa.text("is_bot_global_admin = 1"),
        ),
        sa.Index(
            "ix_user_data_not_real_user_partial",
            "id",
            postgresql_where=sa.text("is_real_user IS FALSE"),
            sqlite_where=sa.text("is_real_user = 0"),
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=False,
    )

    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(256), nullable=False)

    avatar_big_id: Mapped[str | None] = mapped_column(
        String(256),
        nullable=True,
    )

    config: Mapped[dict] = mapped_column(
        JSON,
        default=lambda: asdict(UserConfig()),
    )
    is_married: Mapped[bool] = mapped_column(Boolean, default=False)
    married_waifu_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="SET NULL"),
        nullable=True,
    )
    waifu_mention: Mapped[bool] = mapped_column(Boolean, default=False)

    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    is_real_user: Mapped[bool] = mapped_column(Boolean, default=True)
    is_bot_global_admin: Mapped[bool] = mapped_column(Boolean, default=False)

    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    update_avatar_at: Mapped[datetime | None] = mapped_column(
        DateTime(),
        nullable=True,
        default=None,
    )

    chats: Mapped[list["ChatData"]] = relationship(
        "ChatData",
        secondary="user_chat_association",
        back_populates="members",
        primaryjoin="UserData.id == UserChatAssociation.user_id",
        secondaryjoin="ChatData.id == UserChatAssociation.chat_id",
        lazy="noload",
    )

    quotes: Mapped[list["Quote"]] = relationship(
        "Quote",
        back_populates="user",
        cascade="all, delete-orphan",
        lazy="noload",
    )

    married_waifu: Mapped["UserData | None"] = relationship(
        "UserData",
        remote_side=[id],
        post_update=True,
    )

    @property
    def user_config(self) -> UserConfig:
        return UserConfig.from_dict(self.config)

    @user_config.setter
    def user_config(self, config: UserConfig) -> None:
        self.config = config.to_dict()

    def __repr__(self) -> str:
        return f"<UserData(id={self.id}, username='{self.username}', full_name='{self.full_name}')>"


class ChatData(Base):
    __tablename__ = "chat_data"

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=False,
    )

    title: Mapped[str] = mapped_column(String(256), nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)

    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)

    config: Mapped[dict] = mapped_column(
        JSON,
        default=lambda: asdict(ChatConfig()),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    members: Mapped[list["UserData"]] = relationship(
        "UserData",
        secondary="user_chat_association",
        back_populates="chats",
        primaryjoin="ChatData.id == UserChatAssociation.chat_id",
        secondaryjoin="UserData.id == UserChatAssociation.user_id",
        lazy="noload",
    )

    quotes: Mapped[list["Quote"]] = relationship(
        "Quote",
        back_populates="chat",
        cascade="all, delete-orphan",
        lazy="noload",
    )

    @property
    def chat_config(self) -> ChatConfig:
        return ChatConfig.from_dict(self.config)

    @chat_config.setter
    def chat_config(self, config: ChatConfig) -> None:
        self.config = config.to_dict()

    def __repr__(self) -> str:
        return f"<ChatData(id={self.id}, title='{self.title}', username='{self.username}')>"


class Quote(Base):
    __tablename__ = "quotes"
    __table_args__ = (
        sa.Index("ix_quotes_chat_created", "chat_id", "created_at"),
        sa.Index("ix_quotes_user_created", "user_id", "created_at"),
    )

    link: Mapped[str] = mapped_column(String(256), primary_key=True)

    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("chat_data.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    qer_id: Mapped[int] = mapped_column(
        BigInteger,
        index=True,
    )

    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    text: Mapped[str | None] = mapped_column(String(4096), nullable=True)
    img: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Read by the panel's "recent activity" counters, which filter a date window
    # over the whole table.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["UserData"] = relationship(
        foreign_keys=[user_id],
        back_populates="quotes",
        lazy="noload",
    )
    chat: Mapped["ChatData"] = relationship(
        "ChatData",
        back_populates="quotes",
        lazy="noload",
    )

    def __repr__(self) -> str:
        return f"<Quote(link='{self.link}', chat_id={self.chat_id}, user_id={self.user_id})>"


class Bottle(Base):
    __tablename__ = "bottles"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    sender_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    text: Mapped[str] = mapped_column(String(4096), nullable=True)
    picks: Mapped[int] = mapped_column(BigInteger, default=0)
    reports: Mapped[int] = mapped_column(BigInteger, default=0)
    file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """
    meida_type can be one of the following:
    - image
    - video
    - audio
    - document
    - voice
    - None (for text-only bottles)
    """
    # Read by the panel's "recent activity" counters, which filter a date window
    # over the whole table.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )
    last_picked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )

    def __repr__(self) -> str:
        return f"<Bottle(id={self.id}, sender_id={self.sender_id})>"


class BottleReply(Base):
    __tablename__ = "bottle_replies"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    bottle_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("bottles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    replier_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    text: Mapped[str] = mapped_column(String(4096), nullable=False)
    is_anonymous: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.text("false")
    )
    file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Read by the panel's "recent activity" counters, which filter a date window
    # over the whole table.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )

    def __repr__(self) -> str:
        return f"<BottleReply(id={self.id}, bottle_id={self.bottle_id}, replier_id={self.replier_id})>"


@dataclass
class ChatPolicy:
    """Per-chat settings the operator controls, as opposed to the group's admins.

    Deliberately separate from `ChatConfig`, which is what `/config` and the group
    settings page write: that document is saved wholesale by anyone who can manage
    the bot in the chat, so an operator-only field living there would be clobbered
    by the next group-admin save.

    Adding a field here needs no migration - the column is JSON and `from_dict`
    supplies the default for rows written before the field existed. That is the
    point of the shape: the next "which groups may do X" question is a field, not
    a table.
    """

    # Whether the AI agent may act here, when agent_whitelist_mode is on.
    agent_allowed: bool = False
    # Whether RSS subscriptions may be created here, when rss_whitelist_mode is on.
    rss_allowed: bool = False
    # 该群的每日共享额度池(群账户的免费额度), 单位 credits; 0 = 未分配。
    # 群账户在个人免费额度用尽后兜底, 也让没有个人账户的匿名管理/频道身份有额度可用。
    agent_quota_daily_credits: int = 0
    # 该群是否完全不计费(不计数、不限额)。
    agent_quota_exempt: bool = False

    @classmethod
    def from_dict(cls, data: dict | None) -> "ChatPolicy":
        if data is None:
            return cls()
        daily_credits = data.get("agent_quota_daily_credits")
        if daily_credits is None:
            daily_credits = token_units_to_credits(
                int(data.get("agent_quota_daily_tokens", 0) or 0)
            )
        return cls(
            agent_allowed=data.get("agent_allowed", False),
            rss_allowed=data.get("rss_allowed", False),
            agent_quota_daily_credits=int(daily_credits or 0),
            agent_quota_exempt=data.get("agent_quota_exempt", False),
        )

    def to_dict(self) -> dict:
        return asdict(self)


class ChatPolicyData(Base):
    """Operator-controlled policy for one chat.

    A row exists only for chats an operator has actually made a decision about, so
    the table stays small and its absence is meaningful: no row means every policy
    is at its default.

    There is no FK to `chat_data`. An operator can grant a group access before the
    bot has ever seen a message in it, and a chat being purged from `chat_data`
    should not silently revoke a decision that was made deliberately. `chat_title`
    is a denormalised copy, kept only so the panel can label a row for a chat that
    is not in `chat_data` yet.
    """

    __tablename__ = "chat_policy"

    chat_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=False,
    )
    # Nullable: a row added by id alone has no title until the bot sees the chat.
    chat_title: Mapped[str | None] = mapped_column(String(256), nullable=True)

    policy: Mapped[dict] = mapped_column(
        JSON,
        default=lambda: asdict(ChatPolicy()),
    )

    # Who last changed it, for the audit trail. Not an FK, as above.
    updated_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    @property
    def chat_policy(self) -> ChatPolicy:
        return ChatPolicy.from_dict(self.policy)

    @chat_policy.setter
    def chat_policy(self, policy: ChatPolicy) -> None:
        self.policy = policy.to_dict()

    def __repr__(self) -> str:
        return f"<ChatPolicyData(chat_id={self.chat_id}, policy={self.policy})>"


class VerificationSession(Base):
    """一条进行中的新成员验证会话。"""

    __tablename__ = "verification_sessions"
    __table_args__ = (
        UniqueConstraint(
            "chat_id", "user_id", name="uq_verification_sessions_chat_user"
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    method: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON)
    challenge_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    attempts_left: Mapped[int] = mapped_column(Integer, default=3)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<VerificationSession(id={self.id}, chat_id={self.chat_id}, user_id={self.user_id})>"


class VerificationMember(Base):
    """在该群已通过验证的用户(first_message 策略跳过重复验证)。"""

    __tablename__ = "verification_members"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<VerificationMember(chat_id={self.chat_id}, user_id={self.user_id})>"


class Gift(Base):
    __tablename__ = "gifts"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    owner_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rarity: Mapped[int] = mapped_column(Integer, nullable=False)
    sent_to_bot: Mapped[bool] = mapped_column(Boolean, default=False)

    gift_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="shop",
        server_default=sa.text("'shop'"),
    )
    from_user_id: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        index=True,
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return (
            f"<Gift(id={self.id}, owner_id={self.owner_id}, gift_id='{self.gift_id}')>"
        )


class RssFeed(Base):
    """One remote feed, fetched once however many chats subscribe to it.

    Deduplicated by URL: polling the same feed once per subscriber would multiply
    outbound requests by the subscriber count for identical bytes.

    `seen_entry_ids` is the newest-N entry ids from the last successful fetch, and it
    is how "new" is decided. Timestamps are not usable for this: `published_parsed`
    is missing or wrong on a large share of real feeds, and a feed that republishes
    with a bumped date would re-push every entry. An id set has no such failure mode.
    """

    __tablename__ = "rss_feeds"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    # Feed's self-reported title, shown in listings. None until the first fetch.
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # Conditional-GET state, replayed as request headers on the next poll.
    etag: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(256), nullable=True)

    # Entry ids already delivered; see the class docstring.
    seen_entry_ids: Mapped[list] = mapped_column(JSON, default=list)

    last_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Last failure text, cleared on success. Surfaced in /rss list and the panel so a
    # dead feed is visible instead of silently never pushing.
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Consecutive failures. At >= MAX_FAILURES the feed is skipped by the poll job.
    failure_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<RssFeed(id={self.id}, url='{self.url}')>"


class RssSubscription(Base):
    """One chat's subscription to one feed.

    No FK to `chat_data`: like `chat_policy`, a subscription may be created for a chat
    before the bot has any row for it, and purging a chat should not silently drop a
    deliberate subscription. The push job resolves the chat id against Telegram anyway.
    """

    __tablename__ = "rss_subscriptions"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    feed_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("rss_feeds.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    # Who created it, for the audit trail. Not an FK, as above.
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    paused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # Per-subscription poll interval in minutes; None means "follow the global
    # rss_interval". The feed's effective interval is the minimum across its
    # unpaused subscriptions.
    interval_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    feed: Mapped[RssFeed] = relationship(lazy="joined")

    __table_args__ = (
        sa.UniqueConstraint("chat_id", "feed_id", name="uq_rss_subscription_chat_feed"),
        sa.Index("ix_rss_subscriptions_paused_feed", "paused", "feed_id"),
    )

    def __repr__(self) -> str:
        return f"<RssSubscription(chat_id={self.chat_id}, feed_id={self.feed_id})>"


class AgentPersistentFile(Base):
    """One file the agent chose to persist for a chat.

    The payload lives in Telegram chat history (a document message sent by
    the bot); this row records where, so the agent can list, re-fetch and
    overwrite files by name. Deleting the row never deletes the message: the
    file stays in chat history, it just leaves the agent's managed set.
    """

    __tablename__ = "agent_persistent_files"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    # Scope: group chats share their files, private chats are user-scoped.
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # The document message sent to the chat and the download credential.
    tg_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    file_id: Mapped[str] = mapped_column(String(512), nullable=False)
    file_unique_id: Mapped[str] = mapped_column(String(512), nullable=False)
    file_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(256), nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        sa.UniqueConstraint("chat_id", "name", name="uq_agent_persistent_chat_name"),
    )

    def __repr__(self) -> str:
        return f"<AgentPersistentFile(chat_id={self.chat_id}, name={self.name!r})>"


class AgentUsageDaily(Base):
    """一个额度账户在某一天(UTC)的 token 用量与 credits 消耗。

    `input_tokens` / `output_tokens` / cache counters 是当天真实的模型消耗;
    `billed_credits` 是这些调用按计价规则归属到该账户的折算额度消耗(豁免也照记);
    `free_used_credits` 是其中由该账户免费额度付掉的部分。三者分开, 因为被群池或余额
    付款的调用也算那个人的 token 用量, 而面板要能同时回答"这个人用了多少模型 token"
    和"他的额度还剩多少"。
    """

    __tablename__ = "agent_usage_daily"

    # "user" = 发言者账户, "chat" = 会话/群账户。
    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    scope_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    # server_default 与迁移保持一致, 否则 create_all 建的表和迁移建的表 DDL 不同。
    requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    free_used_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    billed_credits: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    input_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    cache_read_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (sa.Index("ix_agent_usage_daily_day", "day"),)

    def __repr__(self) -> str:
        return (
            f"<AgentUsageDaily({self.scope}:{self.scope_id}, day={self.day}, "
            f"requests={self.requests}, billed_credits={self.billed_credits}, "
            f"free_used_credits={self.free_used_credits})>"
        )


class AgentCredit(Base):
    """一个额度账户的余额, 单位是 credits。没有行就是 0, 只在第一次发放时创建。

    余额可以扣成负数: 单次 run 的用量只有跑完才知道, 用超的部分如实入账成为欠费,
    下一次调用的预检就会拒绝, 直到运维补发。所以这里没有非负约束。
    """

    __tablename__ = "agent_credits"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    scope_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    balance: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<AgentCredit({self.scope}:{self.scope_id}, balance={self.balance})>"


class AgentCreditLedger(Base):
    """额度余额的 append-only 流水, 单位是 credits。

    只有余额回答不了"这笔钱从哪来"。所有余额变更(发放/扣费)都在同一事务里追加一行;
    将来接入支付时用 `ref` 存外部单号并对同一账户去重, 回调重放不会重复入账。
    `reason` 取值为 "admin"(面板发放/调整)、"usage"(按用量扣费)。
    """

    __tablename__ = "agent_credit_ledger"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 负数是扣费, 正数是发放; 余额本就允许为负, 所以这就是实际生效量。
    delta: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint(
            "scope", "scope_id", "ref", name="uq_agent_credit_ledger_scope_ref"
        ),
        sa.Index("ix_agent_credit_ledger_account", "scope", "scope_id"),
        sa.Index(
            "ix_agent_credit_ledger_usage_day",
            "scope",
            "scope_id",
            "reason",
            "created_at",
        ),
    )


class AgentRun(Base):
    """One agent run: one conversation turn or one bot-initiated auxiliary call.

    Written once when the run ends - there is no "running" row - so a crash leaves
    no trace. Run-level counters come from the run's own usage, while
    `parent_run_id` links a nested run (compaction, transcription) to the turn that
    spawned it. No foreign key: the id is a plain column, like the quota tables.
    """

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    # One of kmua.database.agent_trace.RUN_KINDS.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # One of RUN_STATUSES.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # Only set when status is "rejected": one of REJECT_REASONS.
    reject_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # This conversation's instance id: one random value per (chat, user) thread,
    # replaced when that thread starts over (/forget) or the process restarts. Runs
    # with no conversation of their own (RSS work, sticker descriptions) leave it
    # null; nested runs (compaction, transcription) inherit their parent's.
    # Indexed via ix_agent_runs_session_started: cleanup groups by it and capture looks it up.
    session_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    parent_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # One of "main" / "multimodal" / "small" / "struct" / "transcribe".
    model_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    streaming: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    duration_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    tool_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    input_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    cache_read_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    # One of "str" / "end_turn" / "ask_user" / "none".
    output_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    output_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Length of the untruncated output, so a shortened row is still measurable.
    output_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    events_dropped: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        sa.Index("ix_agent_runs_started_at", "started_at"),
        sa.Index("ix_agent_runs_session_started", "session_id", "started_at"),
        sa.Index("ix_agent_runs_chat_started", "chat_id", "started_at"),
        sa.Index("ix_agent_runs_user_started", "user_id", "started_at"),
        sa.Index("ix_agent_runs_status_started", "status", "started_at"),
        sa.Index("ix_agent_runs_kind_started", "kind", "started_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentRun(id={self.id}, kind={self.kind!r}, status={self.status!r}, "
            f"chat_id={self.chat_id}, user_id={self.user_id})>"
        )


class AgentRunEvent(Base):
    """One step of a run: a model request/response, a tool call/result, and so on.

    `payload` holds the step's own data. For `model_request` it is an increment:
    only the messages past the longest common prefix with the previous request of
    the same conversation are stored, and the instructions only when they changed,
    which is what keeps a conversation at roughly one copy of its history instead of
    one per request. Over-long strings are cut to `agent_trace_max_field_chars`
    before storage.
    """

    __tablename__ = "agent_run_events"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )
    run_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # 1-based, monotonic within the run; a call and its return take one seq each.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # One of EVENT_KINDS.
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ok", server_default=sa.text("'ok'")
    )
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Character count of the payload before truncation.
    payload_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        sa.UniqueConstraint("run_id", "seq", name="uq_agent_run_events_run_seq"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentRunEvent(run_id={self.run_id}, seq={self.seq}, "
            f"kind={self.kind!r}, name={self.name!r})>"
        )


class _PgVectorType(sa.types.UserDefinedType):
    cache_ok = True

    def __init__(self, dims: int | None = None) -> None:
        self.dims = dims

    def get_col_spec(self, **kw: object) -> str:
        from kmua.config import app_config

        dims = (
            self.dims
            if self.dims is not None
            else max(
                1,
                int(getattr(app_config, "agent_group_memory_embed_dimensions", 1024) or 1024),
            )
        )
        return f"vector({dims})"


class GroupMemory(Base):
    """One long-term factual memory belonging to a Telegram group chat.

    Stored directly in kmua's main database with native ``chat_id`` indexing,
    pgvector cosine similarity on PostgreSQL (float16 BLOB + numpy on SQLite),
    and Ebbinghaus forgetting-curve lifecycle columns.
    """

    __tablename__ = "group_memories"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    embedding: Mapped[bytes | str] = mapped_column(
        LargeBinary().with_variant(_PgVectorType(), "postgresql"),
        nullable=False,
    )
    memory_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="short_term",
        server_default=sa.text("'short_term'"),
    )
    importance_score: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.5, server_default=sa.text("0.5")
    )
    decay_rate: Mapped[float] = mapped_column(
        Float, nullable=False, default=10.5, server_default=sa.text("10.5")
    )
    access_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    review_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    last_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_review_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    should_forget: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    extra_meta: Mapped[dict | None] = mapped_column("metadata", JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        sa.Index(
            "ix_group_memories_chat_active",
            "chat_id",
            postgresql_where=sa.text("should_forget IS FALSE"),
            sqlite_where=sa.text("should_forget = 0"),
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<GroupMemory(id={self.id}, chat_id={self.chat_id}, "
            f"type={self.memory_type!r})>"
        )


class UserMemory(Base):
    """Persistent structured user persona portrait injected at conversation start."""

    __tablename__ = "user_memories"

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    profile: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    turn_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:
        return f"<UserMemory(user_id={self.user_id}, turns={self.turn_count})>"


class UserMemoryItem(Base):
    """One long-term episodic, factual, preference, or project memory for a user.

    Complements the compact ``UserMemory`` core card with unbounded searchable
    long-term recall, ``private`` / ``shared`` visibility isolation, temporal
    superseding (``superseded_by``), and Ebbinghaus forgetting-curve decay.
    """

    __tablename__ = "user_memory_items"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # One of "episode" | "fact" | "preference" | "project".
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="episode",
        server_default=sa.text("'episode'"),
    )
    # "private" (DM only) or "shared" (safe in both DMs and group chats).
    visibility: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="private",
        server_default=sa.text("'private'"),
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    embedding: Mapped[bytes | str] = mapped_column(
        LargeBinary().with_variant(_PgVectorType(), "postgresql"),
        nullable=False,
    )
    happened_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    superseded_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    memory_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="short_term",
        server_default=sa.text("'short_term'"),
    )
    importance_score: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.5, server_default=sa.text("0.5")
    )
    decay_rate: Mapped[float] = mapped_column(
        Float, nullable=False, default=10.5, server_default=sa.text("10.5")
    )
    access_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    review_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    last_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_review_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    should_forget: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    extra_meta: Mapped[dict | None] = mapped_column("metadata", JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        sa.Index(
            "ix_user_memory_items_user_active",
            "user_id",
            "visibility",
            "kind",
            postgresql_where=sa.text(
                "should_forget IS FALSE AND superseded_by IS NULL"
            ),
            sqlite_where=sa.text("should_forget = 0 AND superseded_by IS NULL"),
        ),
        sa.Index("ix_user_memory_items_user_id", "user_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<UserMemoryItem(id={self.id}, user_id={self.user_id}, "
            f"kind={self.kind!r}, vis={self.visibility!r})>"
        )


class AgentCompanionState(Base):
    """Per-user preferences and adaptive pacing state for proactive companion DMs.

    Combines user/agent-controlled preferences (`enabled`, `group_observe_enabled`,
    `muted_until`, `max_per_day`, `min_interval_hours`, `style_note`) with
    runtime anti-spam backoff and reply-rate telemetry in one row per user.
    """

    __tablename__ = "agent_companion_states"

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("user_data.id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    group_observe_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    muted_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    max_per_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_interval_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    style_note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    consecutive_ignored: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    dormant: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    unreachable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    daily_bucket: Mapped[str | None] = mapped_column(String(16), nullable=True)
    daily_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    last_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sent_track: Mapped[str | None] = mapped_column(String(24), nullable=True)
    last_sent_hook: Mapped[str | None] = mapped_column(String(300), nullable=True)
    pending_reply_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recent_hooks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    total_sent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    total_replied: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        sa.Index("ix_agent_companion_states_daily_bucket", "daily_bucket"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentCompanionState(user_id={self.user_id}, enabled={self.enabled}, "
            f"dormant={self.dormant}, ignored={self.consecutive_ignored})>"
        )
