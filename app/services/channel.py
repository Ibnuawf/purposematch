"""Posting to the public companion channel.

Channel posts are how the product travels: people forward a channel post into a
group chat far more readily than a bot link, and it keeps a broadcast audience
reachable for people who are not ready to chat today.

Every failure here is swallowed. A misconfigured channel (bot not an admin,
wrong id, channel deleted) must never break a user-facing flow.
"""

import logging

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings

log = logging.getLogger(__name__)


async def target(session: AsyncSession) -> str | None:
    """Configured channel id, or None when channel posting is off."""
    if not await runtime_settings.flag_enabled(session, "channel_posts"):
        return None
    chat_id = str(await runtime_settings.get_setting(session, "channel.chat_id", "") or "").strip()
    return chat_id or None


async def post(
    bot: Bot, session: AsyncSession, text: str, *, reply_markup: object | None = None
) -> bool:
    chat_id = await target(session)
    if not chat_id:
        return False
    try:
        await bot.send_message(
            chat_id, text, reply_markup=reply_markup, disable_web_page_preview=True
        )
        return True
    except Exception:
        log.warning("channel post failed (chat_id=%s)", chat_id, exc_info=True)
        return False
