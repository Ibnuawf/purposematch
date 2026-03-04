"""Retiring inline keyboards when the state they describe changes.

A Telegram inline keyboard lives forever on the message that carried it. Once a
search has matched or a conversation has ended, its buttons are worse than
useless — "❌ Cancel search" on a matched user silently does nothing, and
"🚪 End chat" on a dead conversation is a lie. Editing them away needs the
message id, which is thrown away at send time everywhere else in this codebase.

So: remember the id when the message goes out, retire it when the state moves.

The stored value carries the chat id too (`"{tg_id}:{message_id}"`) — that is
what lets `retire` work with no database lookup and no live `chat:active:`
state, which matters because `end_conversation` clears that state before
anything downstream could read it.

Redis keys (all expiring):
  kb:q:{user_id}              queue message — the "you're in the queue" card
  kb:c:{conv_id}:{user_id}    chat message  — the match announcement card
"""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardMarkup

from app.core.cache import get_redis

log = logging.getLogger(__name__)

KB_KEY = "kb:"
QUEUE_TTL = 3600            # a queue message still live after an hour is dead anyway
CHAT_TTL = 48 * 3600        # exactly Telegram's edit window — past it, editing 400s


def queue_scope(user_id: int) -> str:
    return f"q:{user_id}"


def chat_scope(conversation_id: int, user_id: int) -> str:
    return f"c:{conversation_id}:{user_id}"


async def remember(scope: str, tg_id: int, message_id: int, ttl: int) -> None:
    """Record a message whose keyboard we may need to take back later."""
    try:
        await get_redis().set(f"{KB_KEY}{scope}", f"{tg_id}:{message_id}", ex=ttl)
    except Exception:
        # Never let bookkeeping break the message that was just sent.
        log.debug("could not remember keyboard %s", scope, exc_info=True)


async def retire(
    bot: Bot,
    scope: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    text: str | None = None,
) -> bool:
    """Take back a keyboard: remove it, or replace it with `reply_markup`.

    Pass `text` as well to rewrite the message body — for when the old wording
    has become false, not just the buttons.

    Returns True if we had a message to act on. Safe to call twice, safe to call
    for a scope that was never remembered.
    """
    r = get_redis()
    key = f"{KB_KEY}{scope}"
    raw = await r.get(key)
    if not raw:
        return False
    # Delete first: that, not the edit, is what makes a concurrent second call a
    # no-op instead of a duplicate API request.
    await r.delete(key)

    tg_id, _, message_id = str(raw).partition(":")
    if not message_id:
        return False
    try:
        if text is not None:
            await bot.edit_message_text(
                text, chat_id=int(tg_id), message_id=int(message_id),
                reply_markup=reply_markup,
            )
        else:
            await bot.edit_message_reply_markup(
                chat_id=int(tg_id), message_id=int(message_id), reply_markup=reply_markup,
            )
    except TelegramAPIError:
        # Expected and harmless: message deleted, unchanged, too old to edit, or
        # the user blocked the bot. None of these should disturb the caller.
        log.debug("could not retire keyboard %s", scope, exc_info=True)
    return True


async def retire_many(
    bot: Bot,
    *scopes: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    text: str | None = None,
) -> None:
    for scope in scopes:
        try:
            await retire(bot, scope, reply_markup=reply_markup, text=text)
        except Exception:
            log.debug("retire_many failed on %s", scope, exc_info=True)
