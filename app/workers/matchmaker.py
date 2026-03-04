"""Background matchmaker.

Every tick:
  1. dissolve pending switch-offers nobody answered
  2. per category: pick the best admissible pair (premium first, threshold
     decays with wait) and connect — or create a switch offer if a side is
     currently talking to the AI companion
  3. offer the AI companion to users waiting past the fallback delay
  4. push queue-position updates and enforce the hard max wait
"""

import asyncio
import logging
import time

from aiogram import Bot

from app.bot import keyboards, links
from app.core import runtime_settings
from app.core.cache import get_redis
from app.db.session import db_session
from app.services import events, matching, pairing, queue_backup, recall
from app.services import queue as queue_service

log = logging.getLogger(__name__)

# After this long without a match, add "invite someone" to the position ping —
# in a thin market the fastest way to get matched is to bring your own partner.
INVITE_AFTER_SECONDS = 120

# How often the queue is mirrored to the database (see services/queue_backup).
BACKUP_INTERVAL_SECONDS = 30


async def run_matchmaker(bot: Bot, stop_event: asyncio.Event) -> None:
    log.info("matchmaker started")
    last_backup = 0.0
    while not stop_event.is_set():
        try:
            async with db_session() as session:
                interval = int(
                    await runtime_settings.get_setting(session, "queue.match_check_interval", 3)
                )
                await _tick(bot, session)
                # Insurance against a hard kill, where the shutdown hook never
                # runs. Cheap: the queue is tens of rows, not thousands.
                if time.time() - last_backup >= BACKUP_INTERVAL_SECONDS:
                    await queue_backup.save(session)
                    last_backup = time.time()
        except Exception:
            log.exception("matchmaker tick failed")
            interval = 5
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(1, interval))
        except TimeoutError:
            pass
    log.info("matchmaker stopped")


async def _tick(bot: Bot, session) -> None:
    await pairing.expire_stale_offers(session, bot)

    settings = await runtime_settings.all_settings(session)
    weights = settings.get("matching.weights", {})
    base_threshold = float(settings.get("matching.min_score", 15))
    decay = float(settings.get("matching.score_decay_per_30s", 8))
    thin_pool = int(settings.get("matching.thin_pool_size", 3))
    thin_grace = float(settings.get("matching.thin_pool_grace_seconds", 20))
    ai_after = int(settings.get("queue.ai_fallback_seconds", 45))
    max_wait = int(settings.get("queue.max_wait_seconds", 600))
    ai_enabled = await runtime_settings.flag_enabled(session, "ai_fallback")
    partner_name = str(settings.get("ai.companion_name") or "our AI partner")

    # During a scheduled event everyone is searching at once, so we accept
    # looser matches — a decent conversation now beats a perfect one never.
    if await runtime_settings.flag_enabled(session, "events") and events.is_event_now(settings):
        base_threshold = max(0.0, base_threshold - events.threshold_relax(settings))

    now = time.time()
    r = get_redis()

    for category in await queue_service.active_categories():
        entries = await queue_service.entries(category)
        if not entries:
            continue

        # Skip anyone already reserved in a pending switch offer.
        free: list[dict] = []
        for entry in entries:
            if await r.get(f"{pairing.PEND_USER_KEY}{entry['user_id']}"):
                continue
            free.append(entry)

        # Pair as many as possible this tick.
        pool = list(free)
        while len(pool) >= 2:
            pick = matching.best_pairing(
                pool, weights, base_threshold, decay, now,
                thin_pool=thin_pool, thin_grace=thin_grace,
            )
            if pick is None:
                break
            a, b, score, reasons = pick
            if await pairing.pair_recently_declined(a["user_id"], b["user_id"]):
                # Remove the longer-waiting one from this round's pool and retry.
                pool = [e for e in pool if e["user_id"] != b["user_id"]]
                continue
            pool = [e for e in pool if e["user_id"] not in (a["user_id"], b["user_id"])]
            await queue_service.remove_pair(category, a["user_id"], b["user_id"])
            if a.get("ai_active") or b.get("ai_active"):
                await pairing.create_pending_offer(bot, a, b, category, score, reasons)
            else:
                await pairing.connect_pair(session, bot, a, b, category, score, reasons)

        # AI fallback offers + wait housekeeping for whoever is still waiting.
        for entry in await queue_service.entries(category):
            waited = now - entry.get("joined_at", now)
            if entry.get("ai_active"):
                continue
            if waited > max_wait:
                await queue_service.dequeue(entry["user_id"])
                # Remember the miss so they hear about the next person who shows up.
                await recall.remember(category, entry["user_id"])
                try:
                    await bot.send_message(
                        entry["tg_id"],
                        "😔 No match this time — but we'll ping you the moment "
                        "someone starts searching here.",
                        reply_markup=keyboards.search_and_share_keyboard(
                            category, await _invite_link(category)
                        ),
                    )
                except Exception:
                    pass
                continue
            if ai_enabled and not entry.get("ai_offered") and waited >= ai_after:
                await queue_service.update_entry(category, entry["user_id"], ai_offered=True)
                try:
                    # Framed as a warm-up worth doing, not as an apology for an
                    # empty room — the old copy announced the app was empty.
                    await bot.send_message(
                        entry["tg_id"],
                        f"✨ Want to warm up with {partner_name} while you wait? "
                        "A quick practice round, and we'll still hand you a human "
                        "partner the moment one appears.",
                        reply_markup=keyboards.ai_offer_keyboard(partner_name),
                    )
                except Exception:
                    pass
            elif not entry.get("ai_offered") and waited >= 30 and int(waited) % 60 < 5:
                last_key = f"q:notified:{entry['user_id']}"
                if not await r.exists(last_key):
                    await r.set(last_key, "1", ex=55)
                    position = await queue_service.position(entry["user_id"])
                    if position:
                        markup = None
                        if waited >= INVITE_AFTER_SECONDS:
                            share = await _invite_link(category)
                            if share:
                                markup = keyboards.share_keyboard(
                                    share, "📣 Invite someone who'd chat about this"
                                )
                        try:
                            await bot.send_message(
                                entry["tg_id"],
                                f"⏳ Still searching… position {position[0]} of {position[1]}.",
                                reply_markup=markup,
                            )
                        except Exception:
                            pass


async def _invite_link(category_slug: str) -> str | None:
    """Share sheet that drops the friend straight into this category's queue."""
    from app.bot.loader import get_bot_username

    username = await get_bot_username()
    if not username:
        return None
    return links.share_url(
        links.category_link(username, category_slug),
        "Chat with someone who wants the same thing right now — anonymously.",
    )
