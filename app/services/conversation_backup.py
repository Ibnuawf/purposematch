"""Reconcile open conversations after a restart.

The sibling of `queue_backup`, for the same reason and the same deployment
quirk. A conversation is described in two places: a durable `conversations` row,
and the Redis keys (`chat:active:*`, `chat:watch`) that actually make it work.
Here Redis is in-process fakeredis and the host stops the app after 30 minutes
idle, so a restart destroys the second half and keeps the first.

What that costs, in order of severity:

1. **Both people are locked out of matching.** `begin_search` refuses anyone with
   an open conversation, and the row says they have one. They cannot queue again
   — not for two hours, but *forever*, because no timer survived either.
2. The idle and ghost sweeps never look at it again; `chat:watch` is gone, so the
   row stays open with no `end_reason` for as long as the database lives.
3. Whoever tries again gets matched with the same partner a second time, leaving
   the first conversation orphaned. That is how conversations 9 and 10 happened.

`reconcile` runs once at startup, before the workers, and closes any conversation
whose live state did not survive. It checks Redis rather than assuming it is
empty, so a deployment with real Redis — where the state *does* survive — is left
completely alone.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core import runtime_settings
from app.db.models import Category, Conversation, User
from app.services import chat as chat_service

log = logging.getLogger(__name__)

END_REASON = "restart"


async def _state_is_live(conversation_id: int, user_id: int | None) -> bool:
    """Does Redis still describe this exact conversation for this user?

    A user pointing at some *other* conversation does not count: that is the
    stale row we are here to close, not evidence that it survived.
    """
    if not user_id:
        return False
    state = await chat_service.get_active(user_id)
    return bool(state) and state.get("conversation_id") == conversation_id


async def reconcile(session, bot=None) -> dict[str, int]:
    """Close conversations orphaned by a restart. Returns a small tally."""
    tally = {"checked": 0, "live": 0, "closed": 0, "notified": 0}

    conversations = (
        await session.execute(
            select(Conversation).where(Conversation.ended_at.is_(None))
        )
    ).scalars().all()
    if not conversations:
        return tally

    # Only bother telling someone about a chat they might plausibly remember.
    # Anything older is archaeology — closing it silently is the kind thing.
    idle_minutes = int(
        await runtime_settings.get_setting(session, "conversation.idle_timeout_minutes", 120)
    )
    recent_cutoff = datetime.now(UTC) - timedelta(minutes=max(idle_minutes, 1))

    for conv in conversations:
        tally["checked"] += 1
        if await _state_is_live(conv.id, conv.user_a_id) or await _state_is_live(
            conv.id, conv.user_b_id
        ):
            tally["live"] += 1
            continue

        started = conv.started_at
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        recent = started is not None and started >= recent_cutoff

        # Route through end_conversation so every other teardown — scratch keys,
        # the ghost watch, the match card's buttons — happens exactly as it
        # would have. It is idempotent, so a concurrent close is harmless.
        await chat_service.end_conversation(session, conv.id, END_REASON, bot=bot)
        tally["closed"] += 1

        if bot is None or not recent:
            continue
        if await _notify(session, bot, conv):
            tally["notified"] += 1

    log.info(
        "conversation reconcile: %s checked, %s live, %s closed, %s notified",
        tally["checked"], tally["live"], tally["closed"], tally["notified"],
    )
    return tally


async def _notify(session, bot, conv: Conversation) -> bool:
    """Tell both sides their chat did not survive, and hand them the way back."""
    from app.bot import keyboards

    slug = None
    if conv.category_id is not None:
        slug = (
            await session.execute(
                select(Category.slug).where(Category.id == conv.category_id)
            )
        ).scalar_one_or_none()
    markup = (
        keyboards.jump_to_category(slug, "🔍 Find a new partner")
        if slug
        else keyboards.find_partner_keyboard()
    )
    text = (
        "🔄 That conversation ended when the bot restarted — sorry about that. "
        "You're free to find someone new whenever you're ready."
    )

    sent = 0
    for user_id in (conv.user_a_id, conv.user_b_id):
        if not user_id:
            continue
        user = await session.get(User, user_id)
        if user is None:
            continue
        try:
            await bot.send_message(user.tg_id, text, reply_markup=markup)
            sent += 1
        except Exception:
            # Blocked the bot, deleted the account, chat not found — all
            # expected, and none of them a reason to stop reconciling.
            log.debug("could not tell user %s about the restart", user_id, exc_info=True)
    return sent > 0
