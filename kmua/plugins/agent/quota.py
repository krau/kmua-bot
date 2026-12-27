"""每次 agent 调用的额度, 以 credits (额度代币) 计费。

扣费顺序固定: 发言者免费额度 → 群免费额度 → 发言者余额 → 群余额。

模型 token 只用于统计真实用量; 结算时先按计价规则折算成 credits:
普通输入与输出按 token 计权, 缓存读按配置比例计费, 再按 1,000 可计费 token = 1 credit
(向上取整)压缩数量级。额度上限和余额都只使用 credits。

**时机**: token 用量只有 run 跑完才知道, 所以入口只做预检 (`can_start`: 任一位付款方还有
额度就放行), 扣减发生在 run 成功后 (`settle`: 按实际用量依次扣)。一次 run 因此可能花掉超过
剩余额度的量 —— 超出部分如实记账, 余额扣成负数(欠费), 下一次调用的预检就会拒绝, 直到运维补发。
代价是"预检通过"不再保证"付得起"; 收益是原始 token 与额度两套账都能保留。

账户只有一个身份概念 —— 说话的那个人, 和所在的会话。匿名管理与频道身份两者都没有自己的
账户(`sender_chat` 是频道或者就是本群), 于是它们只能花群账户的额度 —— 群没被分配额度就拒绝,
这是可控的: 运维在面板给这个群配额度池、余额, 或直接标记豁免。

只覆盖对话 agent(用户触发的 wake / ask 回调 / follow-up); bot 自己跑起来的辅助 agent 没有
可计费的发言人, 不在额度内。
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import date

import pyrogram
import pyrogram.enums
import pyrogram.types
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.compaction._shared import estimate_context_tokens
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua import database
from kmua.common.memory_store import memttlcache
from kmua.config import app_config
from kmua.enums import ChatID
from kmua.i18n import i18n
from kmua.logger import logger
from kmua.plugins.agent import billing
from kmua.plugins.agent import state as agent_state
from kmua.plugins.agent.history import _is_only_summary

SCOPE_USER = database.SCOPE_USER
SCOPE_CHAT = database.SCOPE_CHAT

# 匿名管理/服务账号没有自己的账户(见 kmua/enums.py::ChatID), 消息只记在群账上。
PSEUDO_USER_IDS = frozenset(
    (int(ChatID.ANONYMOUS_ADMIN), int(ChatID.SERVICE_CHAT), int(ChatID.FAKE_CHANNEL))
)

# 群聊里额度用尽提示的最小间隔, 免得被刷屏; 也是"已用尽"标记的存活时间。
_NOTICE_TTL_SECONDS = 60
_ACTIVE_MEMBERS_CACHE_TTL = 3600
_CHAT_BORROW_CACHE_TTL = 90_000  # 25 hours, safely spans a UTC day
_borrow_lock = asyncio.Lock()

# 永久好感度 -> 个人每日免费额度倍率(以 agent_quota_free_daily_credits 为 1.0x 基准)。
# 只看永久 DB 好感度, 不看礼物临时好感 buff, 避免低成本临时提档。
_USER_AFFECTION_TIERS: tuple[tuple[int, float], ...] = (
    (300, 2.0),
    (100, 1.5),
    (20, 1.0),
    (-20, 0.5),
)
_USER_NEGATIVE_AFFECTION_MULTIPLIER = 0.25


def compute_user_free_daily_limit(base_affection: int) -> int | None:
    """Compute a user's daily free credit allowance from permanent affection."""
    base = app_config.agent_quota_free_daily_credits
    if base <= 0:
        return None
    if not app_config.agent_quota_dynamic_user_enabled:
        return base
    multiplier = _USER_NEGATIVE_AFFECTION_MULTIPLIER
    for threshold, tier_multiplier in _USER_AFFECTION_TIERS:
        if base_affection >= threshold:
            multiplier = tier_multiplier
            break
    return max(1, round(base * multiplier))


def compute_chat_free_daily_limit(
    policy: database.ChatPolicy, active_real_members: int
) -> int:
    """Compute a group's daily free credit pool from policy override or active size."""
    if policy.agent_quota_daily_credits > 0:
        return policy.agent_quota_daily_credits
    if app_config.agent_quota_chat_free_daily_credits <= 0:
        return 0
    if not app_config.agent_quota_dynamic_chat_enabled:
        return app_config.agent_quota_chat_free_daily_credits
    if active_real_members < app_config.agent_quota_chat_min_active_members:
        return 0
    scaled = round(
        app_config.agent_quota_chat_active_scale * math.sqrt(max(0, active_real_members))
    )
    low = app_config.agent_quota_chat_min_credits
    high = max(low, app_config.agent_quota_chat_max_credits)
    return max(low, min(high, scaled))


def chat_system_reserve(chat_free_limit: int) -> int:
    """Portion of a group's free pool reserved for group-level/anonymous tasks."""
    if chat_free_limit <= 0 or app_config.agent_quota_chat_system_reserve_ratio <= 0:
        return 0
    raw = round(chat_free_limit * app_config.agent_quota_chat_system_reserve_ratio)
    if app_config.agent_quota_chat_system_reserve_max > 0:
        raw = min(raw, app_config.agent_quota_chat_system_reserve_max)
    return min(chat_free_limit, max(0, raw))


def chat_user_borrow_cap(
    user_free_limit: int | None, chat_free_limit: int
) -> int | None:
    """Daily cap on how many credits one named member may borrow from a chat's free pool."""
    ratio = app_config.agent_quota_chat_per_user_borrow_ratio
    if chat_free_limit <= 0 or ratio <= 0:
        return None
    member_pool = max(0, chat_free_limit - chat_system_reserve(chat_free_limit))
    if member_pool <= 0:
        return 0
    cap = max(1, round(chat_free_limit * ratio))
    if user_free_limit is not None and user_free_limit > 0:
        cap = min(cap, user_free_limit)
    return min(cap, member_pool)


def _chat_active_cache_key(chat_id: int) -> str:
    return f"agent_quota_chat_active:{chat_id}"


def _chat_borrow_key(chat_id: int, user_id: int, day: date) -> str:
    return f"agent_chat_borrow:{chat_id}:{user_id}:{day.isoformat()}"


async def get_chat_active_real_members(chat_id: int) -> int:
    """Return cached count of real non-bot members active in `chat_id` recently."""
    key = _chat_active_cache_key(chat_id)
    cached = await memttlcache.get(key, None)
    if isinstance(cached, int):
        return cached
    count = await database.count_chat_active_real_members(
        chat_id, days=app_config.agent_quota_chat_active_days
    )
    await memttlcache.set(key, count, ttl=_ACTIVE_MEMBERS_CACHE_TTL)
    return count


async def user_free_daily_limit(user_id: int) -> int | None:
    """Resolve a user's current daily free credit limit (credits or None=unlimited)."""
    if app_config.agent_quota_free_daily_credits <= 0:
        return None
    if not app_config.agent_quota_dynamic_user_enabled:
        return app_config.agent_quota_free_daily_credits
    user = await database.get_user_by_id(user_id)
    base_affection = user.user_config.affection if user is not None else 0
    return compute_user_free_daily_limit(base_affection)


async def chat_free_daily_limit(
    chat_id: int, policy: database.ChatPolicy | None = None
) -> int:
    """Resolve a group's current daily free credit pool (credits)."""
    effective_policy = (
        policy if policy is not None else await database.get_chat_policy(chat_id)
    )
    if effective_policy.agent_quota_daily_credits > 0:
        return effective_policy.agent_quota_daily_credits
    if app_config.agent_quota_chat_free_daily_credits <= 0:
        return 0
    if not app_config.agent_quota_dynamic_chat_enabled:
        return app_config.agent_quota_chat_free_daily_credits
    active = await get_chat_active_real_members(chat_id)
    return compute_chat_free_daily_limit(effective_policy, active)


async def get_user_chat_borrow(chat_id: int, user_id: int, day: date) -> int:
    """Credits this user has already borrowed from `chat_id`'s free pool on `day`."""
    raw = await memttlcache.get(_chat_borrow_key(chat_id, user_id, day), 0)
    return max(0, int(raw or 0))


async def _record_user_chat_borrow(
    chat_id: int, user_id: int, day: date, delta: int
) -> None:
    if delta <= 0:
        return
    key = _chat_borrow_key(chat_id, user_id, day)
    async with _borrow_lock:
        current = max(0, int(await memttlcache.get(key, 0) or 0))
        await memttlcache.set(key, current + delta, ttl=_CHAT_BORROW_CACHE_TTL)


@dataclass(frozen=True)
class Subject:
    """一次调用的付款账户组合。

    `user_id` 为 None 表示说话的人没有自己的账户(匿名管理、频道身份、服务账号);
    `chat_id` 在私聊里就是用户本人, 所以 `accounts()` 不会为它单开一个账户。
    """

    user_id: int | None
    chat_id: int | None
    in_group: bool

    def accounts(self) -> list[tuple[str, int]]:
        """按扣费顺序排列的账户: 先发言者, 后所在群。"""
        accounts: list[tuple[str, int]] = []
        if self.user_id is not None:
            accounts.append((SCOPE_USER, self.user_id))
        if self.in_group and self.chat_id is not None:
            accounts.append((SCOPE_CHAT, self.chat_id))
        return accounts

    @property
    def cache_key(self) -> str:
        """用尽标记与提示节流用的稳定键。"""
        return f"{self.chat_id or 0}:{self.user_id or 0}"


@dataclass(frozen=True)
class AccountState:
    """一个账户的只读快照: 原始 token 与 credits 分开。"""

    scope: str
    scope_id: int
    requests_today: int
    free_used_credits: int
    free_limit_credits: int | None
    billed_credits: int
    credits: int
    input_tokens_today: int
    output_tokens_today: int
    cache_read_tokens_today: int
    cache_write_tokens_today: int

    @property
    def free_left(self) -> int | None:
        if self.free_limit_credits is None:
            return None
        return max(0, self.free_limit_credits - self.free_used_credits)

    @property
    def exhausted(self) -> bool:
        """欠费的余额(`credits <= 0`)与用完的免费额度都意味着下一次会被拒绝。"""
        return self.free_left == 0 and self.credits <= 0


@dataclass(frozen=True)
class QuotaState:
    """一次调用的额度快照; 账户顺序与 `Subject.accounts()` 一致。"""

    accounts: list[AccountState]
    exempt: bool
    chat_borrow_used: int = 0
    chat_borrow_limit: int | None = None
    chat_system_reserve: int = 0

    @property
    def user(self) -> AccountState | None:
        return next((a for a in self.accounts if a.scope == SCOPE_USER), None)

    @property
    def chat(self) -> AccountState | None:
        return next((a for a in self.accounts if a.scope == SCOPE_CHAT), None)

    def _chat_exhausted_for_subject(self, chat: AccountState) -> bool:
        if chat.credits > 0:
            return False
        if chat.free_limit_credits is None:
            return False
        if self.user is None:
            return chat.free_used_credits >= chat.free_limit_credits
        member_pool_limit = max(0, chat.free_limit_credits - self.chat_system_reserve)
        if chat.free_used_credits >= member_pool_limit:
            return True
        if (
            self.chat_borrow_limit is not None
            and self.chat_borrow_used >= self.chat_borrow_limit
        ):
            return True
        return False

    @property
    def exhausted(self) -> bool:
        if self.exempt:
            return False
        if not self.accounts:
            return True
        for account in self.accounts:
            if account.scope == SCOPE_CHAT:
                if not self._chat_exhausted_for_subject(account):
                    return False
            elif not account.exhausted:
                return False
        return True


def subject_for_chat(user_id: int | None, chat: pyrogram.types.Chat | None) -> Subject:
    """从(发言者 id, 会话)构造: 调用方已经知道发言者是谁时用这个。"""
    if chat is None or chat.id is None:
        return Subject(user_id=user_id, chat_id=None, in_group=False)
    in_group = chat.type not in (
        pyrogram.enums.ChatType.PRIVATE,
        pyrogram.enums.ChatType.BOT,
    )
    return Subject(user_id=user_id, chat_id=chat.id, in_group=in_group)


def subject_of(message: pyrogram.types.Message) -> Subject:
    """从消息推导付款账户。

    发言者口径跟 `middlewares/before.py` 一致: `sender_chat` 优先 —— 匿名管理与频道
    消息都走这里, 它们没有个人账户, 于是只记群账。
    """
    chat = message.chat
    user_id: int | None = None
    if message.sender_chat is None and message.from_user is not None:
        candidate = message.from_user.id
        if candidate not in PSEUDO_USER_IDS:
            user_id = candidate
    return subject_for_chat(user_id, chat)


@dataclass(frozen=True)
class _ResolvedPlan:
    accounts: list[database.ChargeAccount]
    exempt: bool
    chat_total_limit: int | None = None
    chat_borrow_used: int = 0
    chat_borrow_limit: int | None = None
    chat_system_reserve: int = 0


async def _plan(subject: Subject, *, day: date | None = None) -> _ResolvedPlan:
    """本次调用的付款账户(含各自免费上限与群池借用保护)与是否豁免。"""
    effective_day = day if day is not None else database.utc_day()
    exempt = False
    accounts: list[database.ChargeAccount] = []
    user_limit: int | None = None
    if subject.user_id is not None:
        user = await database.get_user_by_id(subject.user_id)
        if subject.user_id in app_config.owners:
            exempt = True
        else:
            exempt = user is not None and user.is_bot_global_admin
        base_affection = user.user_config.affection if user is not None else 0
        user_limit = compute_user_free_daily_limit(base_affection)
        accounts.append(
            database.ChargeAccount(SCOPE_USER, subject.user_id, user_limit)
        )

    chat_total_limit: int | None = None
    borrow_used = 0
    borrow_limit: int | None = None
    reserve = 0
    if subject.in_group and subject.chat_id is not None:
        policy = await database.get_chat_policy(subject.chat_id)
        exempt = exempt or policy.agent_quota_exempt
        chat_total_limit = await chat_free_daily_limit(subject.chat_id, policy)
        if subject.user_id is not None:
            reserve = chat_system_reserve(chat_total_limit)
            member_pool_limit = max(0, chat_total_limit - reserve)
            borrow_limit = chat_user_borrow_cap(user_limit, chat_total_limit)
            if borrow_limit is not None:
                borrow_used = await get_user_chat_borrow(
                    subject.chat_id, subject.user_id, effective_day
                )
                remaining_borrow: int | None = max(0, borrow_limit - borrow_used)
            else:
                remaining_borrow = None
            accounts.append(
                database.ChargeAccount(
                    SCOPE_CHAT,
                    subject.chat_id,
                    member_pool_limit,
                    remaining_borrow,
                )
            )
        else:
            accounts.append(
                database.ChargeAccount(SCOPE_CHAT, subject.chat_id, chat_total_limit)
            )
    return _ResolvedPlan(
        accounts=accounts,
        exempt=exempt,
        chat_total_limit=chat_total_limit,
        chat_borrow_used=borrow_used,
        chat_borrow_limit=borrow_limit,
        chat_system_reserve=reserve,
    )


async def get_state(subject: Subject) -> QuotaState:
    """完整只读状态(每个账户的用量/额度/余额 + 豁免), 供 /quota 与拒绝提示使用。"""
    day = database.utc_day()
    plan = await _plan(subject, day=day)
    states: list[AccountState] = []
    for account in plan.accounts:
        usage = await database.get_usage(account.scope, account.scope_id, day)
        display_limit = (
            plan.chat_total_limit
            if account.scope == SCOPE_CHAT and plan.chat_total_limit is not None
            else account.free_limit
        )
        states.append(
            AccountState(
                scope=account.scope,
                scope_id=account.scope_id,
                requests_today=usage.requests,
                free_used_credits=usage.free_used_credits,
                free_limit_credits=display_limit,
                billed_credits=usage.billed_credits,
                credits=await database.get_credit(account.scope, account.scope_id),
                input_tokens_today=usage.input_tokens,
                output_tokens_today=usage.output_tokens,
                cache_read_tokens_today=usage.cache_read_tokens,
                cache_write_tokens_today=usage.cache_write_tokens,
            )
        )
    return QuotaState(
        accounts=states,
        exempt=plan.exempt,
        chat_borrow_used=plan.chat_borrow_used,
        chat_borrow_limit=plan.chat_borrow_limit,
        chat_system_reserve=plan.chat_system_reserve,
    )


async def can_start(subject: Subject) -> bool:
    """入口预检: 任一位付款方还有免费额度或正余额就放行。

    不扣任何东西 —— 这一次会花多少要等跑完才知道。所以预检只回答"还付得起吗",
    真正的把关在下一次: 一旦这次把额度花光(甚至花成欠费), 预检就会开始拒绝。

    每次都查库而不是缓存"已用尽": 缓存的拒绝会在运维补发额度后继续挡住用户最多一个
    TTL, 而这里省下的只是每账户一次点查 —— 相对 agent 随后要做的取历史、下载媒体、
    调模型, 不值一提。刷屏防护由 `notify_exhausted` 的提示节流负责, 它不会掩盖状态。
    """
    day = database.utc_day()
    plan = await _plan(subject, day=day)
    return plan.exempt or await _has_capacity(plan.accounts, day=day)


async def _has_capacity(
    accounts: list[database.ChargeAccount], *, day: date | None = None
) -> bool:
    effective_day = day if day is not None else database.utc_day()
    for account in accounts:
        if account.free_limit is None:
            # 该账户的免费部分不限额(agent_quota_free_daily_credits = 0)
            return True
        can_use_free = (
            account.free_limit > 0
            and (account.max_free_spend is None or account.max_free_spend > 0)
        )
        if can_use_free:
            usage = await database.get_usage(
                account.scope, account.scope_id, effective_day
            )
            if usage.free_used_credits < account.free_limit:
                return True
        if await database.get_credit(account.scope, account.scope_id) > 0:
            return True
    return False


async def record_usage_only(subject: Subject, usage: RunUsage | None) -> None:
    """Record raw token & credit stats without charging or creating negative debt.

    Used for lightweight post-exhaustion background consolidation (such as user
    memory/affection updates after a user hits their daily free cap).
    """
    meter = billing.from_run_usage(usage)
    day = database.utc_day()
    await database.record_and_charge(
        subject.accounts(),
        (),
        day,
        meter.credits,
        meter.input_tokens,
        meter.output_tokens,
        meter.cache_read_tokens,
        meter.cache_write_tokens,
    )


async def settle(subject: Subject, usage: RunUsage | None) -> None:
    """按本次 run 的实际用量结算 credits, 同时保留全部原始 token 统计。

    用量记到本次调用涉及的每个账户上(含被群池或别人的余额付款的那一次), 面板因此
    能看到群的真实消耗; 扣减则由 `database.charge_credits` 按固定顺序完成, 且与记账
    同属一个事务。
    豁免只免扣费, 不免统计 —— 不记的话 /quota 与面板就看不到 owner、全局管理员和
    豁免群实际花掉的 token。
    """
    await settle_metered(subject, billing.from_run_usage(usage))


async def settle_metered(subject: Subject, meter: billing.BillingUsage) -> None:
    """结算一份已经计价的用量。

    RSS 会把一次共享调用的原始 token 和 credits 分别拆给多个群; 拆账后不能再按各自的
    token 份额重新计价, 否则每次向上取整都会让总扣费超过整次调用。
    """
    day = database.utc_day()
    plan = await _plan(subject, day=day)
    free_spent: dict[database.Account, int] = {}
    await database.record_and_charge(
        subject.accounts(),
        () if plan.exempt else plan.accounts,
        day,
        meter.credits,
        meter.input_tokens,
        meter.output_tokens,
        meter.cache_read_tokens,
        meter.cache_write_tokens,
        free_spent_out=free_spent,
    )
    if (
        not plan.exempt
        and subject.user_id is not None
        and subject.in_group
        and subject.chat_id is not None
    ):
        chat_borrowed = free_spent.get((SCOPE_CHAT, subject.chat_id), 0)
        if chat_borrowed > 0:
            await _record_user_chat_borrow(
                subject.chat_id, subject.user_id, day, chat_borrowed
            )


def _notice_key(subject: Subject) -> str:
    return agent_state.quota_notice_key(subject.cache_key)


_LONG_HISTORY_HINT_DEFAULT_TOKENS = 16_000


async def _has_long_history(subject: Subject) -> bool:
    if subject.chat_id is None or subject.user_id is None:
        return False
    raw = await memttlcache.get(
        agent_state.history_key(subject.chat_id, subject.user_id), None
    )
    if not raw or _is_only_summary(raw):
        return False
    threshold = (
        app_config.agent_cold_history_max_tokens
        if app_config.agent_cold_history_max_tokens > 0
        else _LONG_HISTORY_HINT_DEFAULT_TOKENS
    )
    return estimate_context_tokens(raw) >= threshold


async def notify_exhausted(
    message: pyrogram.types.Message, subject: Subject, state: QuotaState, lang: str
) -> None:
    """告诉用户额度用完了。群聊里同一账号 60 秒最多一条, 私聊每次都提示。"""
    if subject.in_group:
        key = _notice_key(subject)
        if await memttlcache.get(key):
            return
        await memttlcache.set(key, True, ttl=_NOTICE_TTL_SECONDS)
    text = exhausted_text(state, lang)
    buttons: list[list[InlineKeyboardButton]] = []
    if (
        subject.chat_id is not None
        and subject.user_id is not None
        and await _has_long_history(subject)
    ):
        hint = i18n.t("bot.msg.agent.quota.exhausted_long_history_hint", locale=lang)
        text = f"{text.rstrip()}\n\n{hint}"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=i18n.t("bot.button.agent.clear_history", locale=lang),
                    callback_data=f"agent_clear_history:{subject.chat_id}:{subject.user_id}",
                )
            ]
        )
    from kmua.payments import service as payment_service

    if payment_service.has_any_buy_channel():
        bot_client = getattr(message, "_client", None)
        bot_me = getattr(bot_client, "me", None) if bot_client is not None else None
        bot_username = getattr(bot_me, "username", None) if bot_me is not None else None
        if bot_username:
            start_arg = (
                f"buy_chat_{subject.chat_id}"
                if subject.in_group and subject.chat_id is not None
                else "buy"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=i18n.t("bot.button.agent.buy_credits", locale=lang),
                        url=f"https://t.me/{bot_username}?start={start_arg}",
                    )
                ]
            )
    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None
    try:
        if reply_markup is not None:
            await message.reply_text(text, reply_markup=reply_markup)
        else:
            await message.reply_text(text)
    except Exception as e:
        logger.warning(f"Failed to send quota notice: {e.__class__.__name__} - {e}")


_TOKEN_UNITS: tuple[tuple[int, str], ...] = (
    (1_000, "k"),
    (1_000_000, "M"),
    (1_000_000_000, "B"),
    (1_000_000_000_000, "T"),
)


def fmt_tokens(value: int) -> str:
    """把 token 数压成人类可读的短形式; 面板和 bot 文案共用同一套口径。

    取整到一位小数后再定单位, 所以临界值会进位到更大的单位。不到一千的数字原样
    显示, 小额额度才看得出自己到底是多少。
    """
    if abs(value) < _TOKEN_UNITS[0][0]:
        return str(value)
    scale, suffix = _TOKEN_UNITS[-1]
    for candidate, candidate_suffix in _TOKEN_UNITS:
        if abs(float(f"{value / candidate:.1f}")) < 1_000:
            scale, suffix = candidate, candidate_suffix
            break
    return f"{value / scale:.1f}{suffix}"


def exhausted_text(state: QuotaState, lang: str) -> str:
    user = state.user
    if user is None or user.free_limit_credits is None:
        return i18n.t("bot.msg.agent.quota.exhausted_group", locale=lang)
    return i18n.t("bot.msg.agent.quota.exhausted", locale=lang)


def status_text(state: QuotaState, lang: str) -> str:
    """群账户不限额也要列出: 群里的用户只能从这里看到本群还剩多少。"""
    lines: list[str] = []
    user = state.user
    if user is not None:
        used_total = user.input_tokens_today + user.output_tokens_today
        lines.append(
            i18n.t("bot.msg.agent.quota.calls_today", locale=lang).format(
                used=user.requests_today
            )
        )
        lines.append(
            i18n.t("bot.msg.agent.quota.tokens_line", locale=lang).format(
                input=fmt_tokens(user.input_tokens_today),
                output=fmt_tokens(user.output_tokens_today),
                cache_read=fmt_tokens(user.cache_read_tokens_today),
                cache_write=fmt_tokens(user.cache_write_tokens_today),
            )
        )
        lines.append(
            i18n.t("bot.msg.agent.quota.billed_line", locale=lang).format(
                credits=fmt_tokens(user.billed_credits)
            )
        )
        if user.free_limit_credits is None:
            lines.append(
                i18n.t("bot.msg.agent.quota.status_unlimited", locale=lang).format(
                    tokens=fmt_tokens(used_total)
                )
            )
        else:
            lines.append(
                i18n.t("bot.msg.agent.quota.free_line", locale=lang).format(
                    used=fmt_tokens(user.free_used_credits),
                    limit=fmt_tokens(user.free_limit_credits),
                )
            )
            lines.append(
                i18n.t("bot.msg.agent.quota.credits_line", locale=lang).format(
                    credits=fmt_tokens(user.credits)
                )
            )
    chat = state.chat
    if chat is not None and (
        chat.free_limit_credits or chat.credits or chat.billed_credits
    ):
        lines.append(
            i18n.t("bot.msg.agent.quota.chat_line", locale=lang).format(
                used=fmt_tokens(chat.free_used_credits),
                limit=fmt_tokens(chat.free_limit_credits or 0),
                credits=fmt_tokens(chat.credits),
                billed=fmt_tokens(chat.billed_credits),
            )
        )
        if (
            user is not None
            and chat.free_limit_credits
            and state.chat_borrow_limit is not None
            and state.chat_borrow_limit > 0
        ):
            lines.append(
                i18n.t("bot.msg.agent.quota.chat_borrow_line", locale=lang).format(
                    used=fmt_tokens(state.chat_borrow_used),
                    limit=fmt_tokens(state.chat_borrow_limit),
                )
            )
    if not lines:
        return i18n.t("bot.msg.agent.quota.status_none", locale=lang)
    return "\n".join(lines)


__all__ = [
    "PSEUDO_USER_IDS",
    "AccountState",
    "QuotaState",
    "Subject",
    "can_start",
    "chat_free_daily_limit",
    "chat_system_reserve",
    "chat_user_borrow_cap",
    "compute_chat_free_daily_limit",
    "compute_user_free_daily_limit",
    "exhausted_text",
    "fmt_tokens",
    "get_chat_active_real_members",
    "get_state",
    "get_user_chat_borrow",
    "notify_exhausted",
    "record_usage_only",
    "settle",
    "settle_metered",
    "status_text",
    "subject_for_chat",
    "subject_of",
    "user_free_daily_limit",
]
