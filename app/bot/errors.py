"""Last-resort handler for anything a bot handler raises.

Without this, aiogram logs the traceback and returns — which means the *user*
sees nothing at all. A tapped button spins forever, a typed command vanishes,
and the person concludes the product is broken rather than that one request
failed. At scale that silence is the single most expensive failure mode we
have, so every unhandled exception ends here and every user gets an answer.

Nothing in this module may raise. It is the bottom of the stack; an exception
escaping it in polling mode propagates into aiogram's update loop.
"""

import logging

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import ErrorEvent

from app.core import rate_limit

log = logging.getLogger(__name__)

APOLOGY = "⚠️ Something went wrong on our side. Please try that again."

# Apologies per user per minute. A handler that fails deterministically would
# otherwise answer every retry, turning our bug into a flood the user has to
# mute. They still get told the first few times — after that we stay quiet and
# the logs carry it.
APOLOGY_LIMIT = 3
APOLOGY_WINDOW = 60

# Telegram rejections that are already the expected outcome of a race, not a
# defect: the user tapped a button on a message we had just edited away, or
# they blocked the bot mid-flight. Logged at debug, never apologised for.
BENIGN_FRAGMENTS = (
    "query is too old",
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
    "bot was blocked by the user",
    "user is deactivated",
    "chat not found",
)


def _is_benign(exc: BaseException) -> bool:
    if isinstance(exc, TelegramForbiddenError):
        return True
    return isinstance(exc, TelegramAPIError) and any(
        fragment in str(exc).lower() for fragment in BENIGN_FRAGMENTS
    )


def _describe(event: ErrorEvent) -> tuple[int | None, int | None, str]:
    """(user tg_id, chat id, short label) — best effort, never raises."""
    update = event.update
    if getattr(update, "callback_query", None) is not None:
        call = update.callback_query
        chat = call.message.chat.id if call.message else None
        return call.from_user.id, chat, f"callback {call.data!r}"
    if getattr(update, "message", None) is not None:
        msg = update.message
        user = msg.from_user.id if msg.from_user else None
        return user, msg.chat.id, f"message {(msg.text or '')[:32]!r}"
    return None, None, f"update {getattr(update, 'update_id', '?')}"


async def _apologise(bot: Bot, event: ErrorEvent, chat_id: int, user_id: int | None) -> None:
    """Tell the user their request failed. Best effort — silence beats a loop."""
    # Answer the callback first: an unanswered callback query leaves the button
    # spinning for a full minute, which reads as a hang rather than an error.
    call = getattr(event.update, "callback_query", None)
    try:
        if call is not None:
            await call.answer(APOLOGY, show_alert=True)
            return
        await bot.send_message(chat_id, APOLOGY)
    except Exception:
        log.debug("could not deliver the apology to %s", user_id, exc_info=True)


async def on_error(event: ErrorEvent, bot: Bot) -> bool:
    """Log the failure, tell the user, and swallow it. Always returns True."""
    try:
        exc = event.exception
        user_id, chat_id, label = _describe(event)

        if _is_benign(exc):
            log.debug("benign telegram error on %s: %r", label, exc)
            return True

        log.exception(
            "unhandled error on %s (user=%s chat=%s)", label, user_id, chat_id,
            exc_info=exc,
        )
        if chat_id is None:
            return True
        if user_id is not None and not await rate_limit.allow(
            f"err:{user_id}", APOLOGY_LIMIT, APOLOGY_WINDOW
        ):
            return True
        await _apologise(bot, event, chat_id, user_id)
    except Exception:  # pragma: no cover — the handler of last resort
        log.critical("the error handler itself failed", exc_info=True)
    return True


def register(dp: Dispatcher) -> None:
    dp.errors.register(on_error)
