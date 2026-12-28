"""Shared interpretation of Telegram chat-member snapshots and updates."""

from __future__ import annotations

from pyrogram.enums import ChatMemberStatus
from pyrogram.types import ChatMember, ChatMemberUpdated, User


def is_current_chat_member(member: ChatMember | None) -> bool:
    """Whether a ChatMember snapshot represents current chat membership."""
    if member is None:
        return False
    if member.status in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.MEMBER,
    ):
        return True
    return member.status == ChatMemberStatus.RESTRICTED and member.is_member is True


def chat_member_update_user(
    old_member: ChatMember | None, new_member: ChatMember | None
) -> User | None:
    """Extract the target user from either side of a member update."""
    for member in (new_member, old_member):
        if member is not None and member.user is not None:
            return member.user
    return None


def joined_chat_member(update: ChatMemberUpdated) -> ChatMember | None:
    """Return the new membership snapshot only for a non-member -> member join."""
    old_member = update.old_chat_member
    new_member = update.new_chat_member
    if is_current_chat_member(old_member) or not is_current_chat_member(new_member):
        return None
    return new_member


__all__ = [
    "chat_member_update_user",
    "is_current_chat_member",
    "joined_chat_member",
]
