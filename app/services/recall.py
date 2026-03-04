"""Missed-connection recall.

The worst outcome for a young matching platform is a silent search: someone
waits, finds nobody, leaves, and never learns that a human showed up ten minutes
later. We remember who left a category empty-handed and tell them — once — when
somebody new starts searching there.

Redis keys (all expiring):
  recall:cat:{slug}          set   user ids who recently left this category empty-handed
  recall:sent:{user_id}      str   6h cooldown on generic "someone is searching" pings
  recall:fav:{uid}:{peer}    str   24h cooldown on "your favourite is searching" pings
"""

import logging

from aiogram import Bot
from sqlalchemy import select

from app.bot import keyboards
from app.core import runtime_settings
from app.core.cache import get_redis
from app.db.models import Category, Favourite, User, UserStatus
from app.db.session import db_session
from app.services import chat as chat_service
from app.services import moderation, notifications
from app.services import queue as queue_service

log = logging.getLogger(__name__)

WAITING_KEY = "recall:cat:"
SENT_KEY = "recall:sent:"
FAV_SENT_KEY = "recall:fav:"

WAITING_TTL = 86_400        # remember a missed search for a day
SENT_COOLDOWN = 6 * 3600    # at most one generic recall ping per user per 6h
FAV_COOLDOWN = 86_400       # at most one favourite ping per pair per day


async def remember(category_slug: str, user_id: int) -> None:
    """Record that someone left `category_slug` without meeting anybody."""
    if not category_slug:
        return
    r = get_redis()
    key = f"{WAITING_KEY}{category_slug}"
    pipe = r.pipeline()
    pipe.sadd(key, str(user_id))
    pipe.expire(key, WAITING_TTL)
    await pipe.execute()


async def forget(category_slug: str, user_id: int) -> None:
    if category_slug:
        await get_redis().srem(f"{WAITING_KEY}{category_slug}", str(user_id))


async def _is_free(user_id: int) -> bool:
    """Not already chatting and not already queued — i.e. worth pinging."""
    if await chat_service.get_active(user_id):
        return False
    return not await queue_service.user_queue(user_id)


async def _mutual_favourites(session, user_id: int) -> dict[int, str]:
    """{partner_id: alias they know the partner by} for mutual favourites only."""
    theirs = (
        await session.execute(
            select(Favourite.user_id).where(Favourite.partner_id == user_id)
        )
    ).scalars().all()
    if not theirs:
        return {}
    mine = (
        await session.execute(
            select(Favourite.partner_id, Favourite.partner_alias).where(
                Favourite.user_id == user_id, Favourite.partner_id.in_(theirs)
            )
        )
    ).all()
    return {partner_id: alias or "Anonymous" for partner_id, alias in mine}


async def announce(category_slug: str, searcher_id: int) -> None:
    """Someone started searching: tell the people most likely to want to know.

    Runs as a background task with its own session — never blocks the enqueue.
    """
    r = get_redis()
    try:
        async with db_session() as session:
            if not await runtime_settings.flag_enabled(session, "recall_pings"):
                return
            category = (
                await session.execute(
                    select(Category).where(Category.slug == category_slug)
                )
            ).scalar_one_or_none()
            category_name = category.name if category else category_slug
            max_pings = int(
                await runtime_settings.get_setting(session, "queue.recall_max_pings", 3)
            )
            if max_pings <= 0:
                return

            from app.bot.loader import get_bot

            bot: Bot = get_bot()
            pinged: set[int] = set()

            # 1. Mutual favourites first — the most personal, most likely to convert.
            favourites = await _mutual_favourites(session, searcher_id)
            if favourites:
                blocked = await moderation.blocked_ids(session, searcher_id)
                for partner_id in favourites:
                    if partner_id in blocked or not await _is_free(partner_id):
                        continue
                    key = f"{FAV_SENT_KEY}{partner_id}:{searcher_id}"
                    if not await r.set(key, "1", nx=True, ex=FAV_COOLDOWN):
                        continue
                    partner = await session.get(User, partner_id)
                    if partner is None or partner.status != UserStatus.ACTIVE:
                        continue
                    # Name them by the alias *they* saved — never a real identity.
                    sent = await notifications.send(
                        bot, session, partner, "favourite_searching",
                        name=await _alias_for(session, partner_id, searcher_id),
                        category=category_name,
                        reply_markup=keyboards.jump_to_category(category_slug),
                    )
                    if sent:
                        pinged.add(partner_id)

            # 2. People who recently left this category empty-handed.
            waiting_key = f"{WAITING_KEY}{category_slug}"
            candidates = [
                int(x) for x in await r.smembers(waiting_key) if str(x).isdigit()
            ]
            for user_id in candidates:
                if len(pinged) >= max_pings:
                    break
                if user_id == searcher_id or user_id in pinged:
                    continue
                if not await _is_free(user_id):
                    continue
                if not await r.set(f"{SENT_KEY}{user_id}", "1", nx=True, ex=SENT_COOLDOWN):
                    continue
                target = await session.get(User, user_id)
                if target is None or target.status != UserStatus.ACTIVE:
                    await r.srem(waiting_key, str(user_id))
                    continue
                sent = await notifications.send(
                    bot, session, target, "human_waiting",
                    category=category_name,
                    reply_markup=keyboards.jump_to_category(category_slug),
                )
                # Consume the entry either way: a delivered ping did its job, and a
                # failed one means we should not keep retrying a dead chat.
                await r.srem(waiting_key, str(user_id))
                if sent:
                    pinged.add(user_id)
    except Exception:
        log.exception("recall announce failed for %s", category_slug)


async def _alias_for(session, owner_id: int, partner_id: int) -> str:
    """The display name `owner_id` saved for `partner_id`."""
    alias = (
        await session.execute(
            select(Favourite.partner_alias).where(
                Favourite.user_id == owner_id, Favourite.partner_id == partner_id
            )
        )
    ).scalar_one_or_none()
    return alias or "Someone"
