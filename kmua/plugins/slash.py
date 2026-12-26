import html
import random
import re

from pyrogram import filters
from pyrogram.client import Client
from pyrogram.enums import MessageEntityType, ParseMode
from pyrogram.types import LinkPreviewOptions, Message, User

from kmua import common
from kmua.common import coin_guard
from kmua.common.utils import GROUP_CHAT_TYPES, is_explicit_reply
from kmua.config import app_config

_SLASH_USER_CD_PREFIX = "slash_coin:user:"
_SLASH_TARGET_CD_PREFIX = "slash_coin:target:"
_SLASH_PAIR_CD_PREFIX = "slash_coin:pair:"
_SLASH_DAILY_USER_FMT = "user:{user_id}:slash_coins:{day}"
_SLASH_DAILY_TARGET_FMT = "user:{user_id}:be_slash_coins:{day}"


def _is_eligible_slash_user(user: object) -> bool:
    return bool(
        isinstance(user, User)
        and not user.is_bot
        and user.id is not None
        and user.id > 0
    )


async def _maybe_reward_slash_coins(
    this_user: object,
    replied_user: object,
    chat_id: int | None,
) -> tuple[bool, bool]:
    """Grant /slash interaction coins subject to anti-farming guards.

    Solo self-slashes never mint coins; requires replying to another real human
    user in an eligible group, with per-user/target/pair cooldowns and daily caps.
    """
    if not _is_eligible_slash_user(this_user) or not _is_eligible_slash_user(
        replied_user
    ):
        return False, False
    assert isinstance(this_user, User) and isinstance(replied_user, User)
    assert this_user.id is not None and replied_user.id is not None
    if this_user.id == replied_user.id:
        return False, False
    if not await coin_guard.is_group_eligible_for_coins(chat_id):
        return False, False

    pair_cd = app_config.coin_slash_pair_cooldown
    pair_low, pair_high = sorted((this_user.id, replied_user.id))
    pair_key = f"{_SLASH_PAIR_CD_PREFIX}{pair_low}:{pair_high}"
    user_cd = app_config.coin_slash_user_cooldown
    target_cd = app_config.coin_slash_target_cooldown
    user_cd_key = f"{_SLASH_USER_CD_PREFIX}{this_user.id}"
    target_cd_key = f"{_SLASH_TARGET_CD_PREFIX}{replied_user.id}"
    daily_limit = app_config.coin_slash_daily_limit
    day = coin_guard.utc_day_str()
    user_daily_key = _SLASH_DAILY_USER_FMT.format(user_id=this_user.id, day=day)
    target_daily_key = _SLASH_DAILY_TARGET_FMT.format(user_id=replied_user.id, day=day)

    async with coin_guard._guard_lock():
        if pair_cd > 0 and await common.memttlcache.get(pair_key):
            return False, False

        sender_ok = True
        if user_cd > 0 and await common.memttlcache.get(user_cd_key):
            sender_ok = False
        elif daily_limit > 0:
            if int(await common.memttlcache.get(user_daily_key) or 0) >= daily_limit:
                sender_ok = False

        target_ok = True
        if target_cd > 0 and await common.memttlcache.get(target_cd_key):
            target_ok = False
        elif daily_limit > 0:
            if int(await common.memttlcache.get(target_daily_key) or 0) >= daily_limit:
                target_ok = False

        if not sender_ok and not target_ok:
            return False, False

        # Reserve cooldowns before RNG so spammers cannot burst-retry missed rolls.
        if pair_cd > 0:
            await common.memttlcache.set(pair_key, True, ttl=pair_cd)
        if sender_ok and user_cd > 0:
            await common.memttlcache.set(user_cd_key, True, ttl=user_cd)
        if target_ok and target_cd > 0:
            await common.memttlcache.set(target_cd_key, True, ttl=target_cd)

    rewarded_sender = False
    if sender_ok and random.uniform(0, 1) < app_config.coin_add_chance_on_slash:
        if await coin_guard.reserve_daily_quota(
            daily_key=user_daily_key, daily_limit=daily_limit
        ):
            coins = 16 * random.randint(1, 4)
            granted = await coin_guard.grant_activity_coins(
                this_user.id, coins, soft_cap=app_config.coin_passive_soft_cap
            )
            rewarded_sender = granted > 0

    rewarded_target = False
    if target_ok and random.uniform(0, 1) < app_config.coin_add_chance_on_be_slash:
        if await coin_guard.reserve_daily_quota(
            daily_key=target_daily_key, daily_limit=daily_limit
        ):
            coins = 16 * random.randint(1, 4)
            granted = await coin_guard.grant_activity_coins(
                replied_user.id, coins, soft_cap=app_config.coin_passive_soft_cap
            )
            rewarded_target = granted > 0

    return rewarded_sender, rewarded_target


def _strip_trigger_prefix(text: str) -> str:
    return text.lstrip("$/\\")


async def slash_fliter_func(_, __, message: Message) -> bool:
    if not message.text:
        return False
    if len(message.text) <= 1:
        return False
    if (
        message.entities is not None
        and message.entities[0].type == MessageEntityType.BOT_COMMAND
    ):
        return False
    if message.text.startswith("/") or message.text.startswith("\\"):
        return True
    return False


slash_fliter = filters.create(slash_fliter_func)


@Client.on_message(slash_fliter, group=0)
async def slash(client: Client, message: Message):
    if not message.text:
        return
    if message.text.startswith("/"):
        if not message.text.startswith("//"):
            if re.match(r"^/[a-zA-Z0-9]+", message.text):
                return
    cmd1 = ""
    cmd2 = ""
    text = ""
    this_user = message.sender_chat or message.from_user
    if not this_user or not this_user.id:
        return
    this_mention = await common.mention_html(this_user)
    replied_user = None
    replied_mention = ""
    if is_explicit_reply(message) and message.reply_to_message:
        reply_to_message = message.reply_to_message
        replied_user = reply_to_message.sender_chat or reply_to_message.from_user
        if replied_user:
            replied_mention = await common.mention_html(replied_user)
    is_reverse = (
        False
        if message.text.startswith("/")
        else True
        if message.text.startswith("\\")
        else False
    )
    is_one_cmd = len(message.text.split(" ")) == 1
    cmd1 = html.escape(_strip_trigger_prefix(message.text.split(" ")[0][1:]))
    if not cmd1:
        return
    if not is_one_cmd:
        # TODO: i18n
        cmd2 = html.escape(" ".join(message.text.split(" ")[1:]))
        text = (
            (
                f"{replied_mention} {cmd1} {this_mention} {cmd2} !"
                if replied_user
                else f"{this_mention} {cmd1}自己{cmd2} !"
            )
            if is_reverse
            else (
                f"{this_mention} {cmd1} {replied_mention} {cmd2} !"
                if replied_user
                else f"{this_mention} {cmd1}自己{cmd2} !"
            )
        )
    else:
        text = (
            (
                f"{this_mention} 被 {replied_mention} {cmd1}了 !"
                if replied_user
                else f"{this_mention} 被自己{cmd1}了 !"
            )
            if is_reverse
            else (
                f"{this_mention} {cmd1}了 {replied_mention} !"
                if replied_user
                else f"{this_mention} {cmd1}了自己 !"
            )
        )
    # 在中英文之间加空格
    text = re.sub(r"([a-zA-Z0-9])([\u4e00-\u9fa5])", r"\1 \2", text)
    text = re.sub(r"([\u4e00-\u9fa5])([a-zA-Z0-9])", r"\1 \2", text)
    await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if message.chat and message.chat.type in GROUP_CHAT_TYPES:
        await _maybe_reward_slash_coins(this_user, replied_user, message.chat.id)
