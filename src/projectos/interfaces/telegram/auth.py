"""Telegram authorization: numeric user-id allowlist + private chats only.

Usernames and display names are never used for authorization.
"""

from __future__ import annotations

from dataclasses import dataclass

from projectos.config import TelegramSettings


@dataclass(frozen=True)
class Identity:
    user_id: int | None
    chat_id: int
    chat_type: str


def authorize(identity: Identity, settings: TelegramSettings) -> tuple[bool, str]:
    if not settings.enabled:
        return False, "telegram interface disabled"
    if identity.user_id is None:
        return False, "no sender"
    if identity.user_id not in settings.allowed_user_ids:
        return False, "user not in allowlist"
    if settings.private_chats_only and (
        identity.chat_type != "private" or identity.chat_id != identity.user_id
    ):
        return False, "only private chats are allowed"
    return True, "ok"
