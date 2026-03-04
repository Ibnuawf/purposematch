"""Per-update middleware: DB session, user upsert, status gate."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.db.models import UserStatus
from app.db.session import db_session
from app.services import users as user_service

log = logging.getLogger(__name__)


class UserContextMiddleware(BaseMiddleware):
    """Opens a DB session per update, upserts the user, blocks banned accounts.

    Injects into handler kwargs:
      session  — AsyncSession (committed automatically on success)
      user     — app.db.models.User
      profile  — app.db.models.Profile
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = None
        if isinstance(event, Message | CallbackQuery):
            tg_user = event.from_user
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)

        async with db_session() as session:
            user, _created = await user_service.get_or_create(
                session,
                tg_id=tg_user.id,
                tg_username=tg_user.username,
                language_code=tg_user.language_code,
            )
            if user.status == UserStatus.BANNED:
                if isinstance(event, Message):
                    await event.answer(
                        "⛔ Your account is banned. You can appeal from the Mini App."
                    )
                elif isinstance(event, CallbackQuery):
                    await event.answer("Account banned.", show_alert=True)
                return None
            if user.status == UserStatus.SUSPENDED and isinstance(event, Message):
                text = (event.text or "").lower()
                # Suspended users may still read help / appeal, nothing else.
                if not text.startswith(("/start", "/help", "/appeal")):
                    await event.answer(
                        "⏸️ Your account is temporarily suspended. "
                        "Use /help for details or appeal from the Mini App."
                    )
                    return None

            data["session"] = session
            data["user"] = user
            data["profile"] = await user_service.get_profile(session, user.id)
            return await handler(event, data)
