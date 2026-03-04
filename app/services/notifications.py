"""Outbound bot notifications, driven by admin-editable templates.

Every send goes through `send()` which checks: the global `notifications`
feature flag, the template's own enabled switch, and the user's personal
preference stored in Profile.settings["notifications"][kind].
"""

import logging

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings
from app.db.models import NotificationTemplate, Profile, User

log = logging.getLogger(__name__)

# Kinds that users may individually opt out of in the Mini App.
USER_TOGGLABLE = {
    "daily_reminder",
    "weekly_summary",
    "queue_update",
    "badge_awarded",
    "premium_expiry",
    "human_waiting",
    "favourite_searching",
    "event_reminder",
}


async def render(session: AsyncSession, key: str, **params: object) -> str | None:
    template = await session.get(NotificationTemplate, key)
    if template is None or not template.enabled:
        return None
    try:
        return template.text.format(**params)
    except (KeyError, IndexError):
        log.warning("template %s missing params %s", key, params)
        return template.text


async def send(
    bot: Bot,
    session: AsyncSession,
    user: User,
    key: str,
    *,
    reply_markup: object | None = None,
    **params: object,
) -> bool:
    if not await runtime_settings.flag_enabled(session, "notifications") and key not in (
        "partner_found", "conversation_ended", "warning_issued", "suspension_issued",
    ):
        return False  # core chat/safety messages always go out

    if key in USER_TOGGLABLE:
        profile = await session.get(Profile, user.id)
        prefs = ((profile.settings or {}).get("notifications") or {}) if profile else {}
        if prefs.get(key) is False:
            return False

    text = await render(session, key, **params)
    if text is None:
        return False
    try:
        await bot.send_message(user.tg_id, text, reply_markup=reply_markup)
        return True
    except Exception:
        log.info("could not notify user %s (%s)", user.id, key)
        return False
