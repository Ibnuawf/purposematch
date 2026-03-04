"""Periodic housekeeping: silent-start rescue, idle-chat timeouts, sanction
expiry, premium expiry notices, daily reminders, weekly summaries, channel
posts and scheduled-event announcements."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from sqlalchemy import func, select

from app.bot import keyboards
from app.core import runtime_settings
from app.core.cache import get_redis
from app.db.models import Category, Conversation, Profile, User, UserStatus
from app.db.session import db_session
from app.services import channel as channel_service
from app.services import chat as chat_service
from app.services import events as event_service
from app.services import moderation, notifications, pairing, recall
from app.services import premium as premium_service
from app.services import queue as queue_service
from app.services.ai import companion, suggestions

log = logging.getLogger(__name__)

TICK_SECONDS = 60
DAILY_REMINDER_HOUR_UTC = 18
WEEKLY_SUMMARY_WEEKDAY = 6  # Sunday
FRESH_CHAT_SECONDS = 15 * 60   # only rescue the opening of a conversation
EVENT_REMINDER_LEAD_MINUTES = 60


async def run_scheduler(bot: Bot, stop_event: asyncio.Event) -> None:
    log.info("scheduler started")
    while not stop_event.is_set():
        try:
            async with db_session() as session:
                await _ghost_checks(bot, session)
                await _close_idle_conversations(bot, session)
                expired = await moderation.expire_due_sanctions(session)
                if expired:
                    log.info("expired %s sanctions", expired)
                await _premium_expiry_notices(bot, session)
                await _daily_reminders(bot, session)
                await _weekly_summaries(bot, session)
                await _event_notices(bot, session)
                await _daily_channel_post(bot, session)
        except Exception:
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=TICK_SECONDS)
        except TimeoutError:
            pass
    log.info("scheduler stopped")


# ── Silent-start rescue ─────────────────────────────────────────────────────

async def _ghost_checks(bot: Bot, session) -> None:
    """Close matches where somebody never showed up.

    A first match that goes nowhere is what convinces a new user the product
    doesn't work — so the person who *did* turn up gets an apology and their
    place in the queue back, rather than a long wait for the idle timeout.

    Two clocks, because the two cases want opposite things. When *nobody* has
    spoken, both sides are simply away from their phone and deserve hours to
    come back. When exactly *one* has spoken, the person waiting is stuck
    staring at a partner who never arrived — and cannot be matched with anyone
    else while that conversation is open, so rescuing them is urgent.
    """
    grace = int(
        await runtime_settings.get_setting(session, "conversation.ghost_grace_seconds", 7200)
    )
    one_sided = int(
        await runtime_settings.get_setting(
            session, "conversation.ghost_one_sided_seconds", 150
        )
    )
    if grace <= 0 and one_sided <= 0:
        return
    # The two cases run on their own clocks, so enter on whichever comes first
    # and decide per conversation below.
    threshold = min(x for x in (grace, one_sided) if x > 0)
    now = time.time()
    for conv_id, watch in (await chat_service.watched_conversations()).items():
        age = now - watch.get("started_at", now)
        if age < threshold:
            continue
        conv = await session.get(Conversation, conv_id)
        if conv is None or conv.ended_at is not None:
            await chat_service.unwatch_conversation(conv_id)
            continue

        a_id, b_id = watch.get("a_id"), watch.get("b_id")
        a_spoke = await chat_service.has_spoken(conv_id, a_id)
        b_spoke = await chat_service.has_spoken(conv_id, b_id)
        if a_spoke and b_spoke:
            await chat_service.unwatch_conversation(conv_id)
            continue

        nobody_spoke = not a_spoke and not b_spoke
        due = grace if nobody_spoke else one_sided
        if due <= 0 or age < due:
            continue

        slug = watch.get("category") or ""
        await chat_service.end_conversation(session, conv_id, "timeout", bot=bot)

        if nobody_spoke:
            for uid, tg_id in ((a_id, watch.get("a_tg")), (b_id, watch.get("b_tg"))):
                await recall.remember(slug, uid)
                if not tg_id:
                    continue
                try:
                    await bot.send_message(
                        tg_id,
                        "🤐 Neither of you got a word in — closing that one. "
                        "Ready to try again?",
                        reply_markup=(
                            keyboards.jump_to_category(slug, "🔍 Search again")
                            if slug
                            else keyboards.main_menu()
                        ),
                    )
                except Exception:
                    pass
            continue

        # Exactly one person showed up: put them back at the front of the line.
        speaker_id = a_id if a_spoke else b_id
        await _requeue_after_ghost(bot, session, speaker_id, slug, watch.get("started_at", now))


async def _requeue_after_ghost(
    bot: Bot, session, user_id: int, slug: str, joined_at: float
) -> None:
    user = await session.get(User, user_id)
    profile = await session.get(Profile, user_id)
    if user is None or profile is None:
        return
    category = await pairing.category_by_slug(session, slug) if slug else None
    category_name = category.name if category else "your"
    requeued = False
    if category and category.enabled and not category.archived:
        candidate = await pairing.build_candidate(session, user, profile)
        # Back-dated so the wasted minutes still count toward their wait — they
        # should not lose their place because someone else went quiet.
        await queue_service.enqueue(slug, candidate, joined_at=joined_at)
        requeued = True

    # The template covers the normal (re-queued) case; if it is disabled, or the
    # category has since closed, say the accurate thing instead.
    sent = requeued and await notifications.send(
        bot, session, user, "ghost_apology", category=category_name
    )
    if sent:
        return
    try:
        await bot.send_message(
            user.tg_id,
            "😕 Your partner never replied — sorry about that. "
            + (
                "You're back in the queue, keeping your place in line."
                if requeued
                else "Try again with /match."
            ),
            reply_markup=(
                None
                if requeued or not slug
                else keyboards.jump_to_category(slug, "🔍 Search again")
            ),
        )
    except Exception:
        pass


async def _close_idle_conversations(bot: Bot, session) -> None:
    idle_minutes = int(
        await runtime_settings.get_setting(session, "conversation.idle_timeout_minutes", 30)
    )
    max_minutes = int(
        await runtime_settings.get_setting(session, "conversation.max_duration_minutes", 0)
    )
    nudge_after = int(
        await runtime_settings.get_setting(session, "conversation.freeze_nudge_seconds", 180)
    )
    watched = await chat_service.watched_conversations()
    r = get_redis()
    seen_conversations: set[int] = set()
    async for key in r.scan_iter(match=f"{chat_service.ACTIVE_KEY}*"):
        raw = await r.get(key)
        if not raw:
            continue
        try:
            state = json.loads(raw)
        except json.JSONDecodeError:
            continue
        conv_id = state.get("conversation_id")
        if not conv_id or conv_id in seen_conversations:
            continue
        seen_conversations.add(conv_id)
        try:
            owner_id = int(key.removeprefix(chat_service.ACTIVE_KEY))
        except (ValueError, AttributeError):
            owner_id = None

        now = time.time()
        last = await chat_service.last_activity(conv_id) or state.get("started_at", now)
        idle_expired = idle_minutes > 0 and now - last > idle_minutes * 60
        duration_expired = (
            max_minutes > 0 and now - state.get("started_at", now) > max_minutes * 60
        )
        if not (idle_expired or duration_expired):
            await _maybe_nudge(
                bot, session, conv_id, state, owner_id, now, last, nudge_after, watched
            )
            continue

        await chat_service.end_conversation(session, conv_id, "timeout", bot=bot)
        if state.get("is_ai"):
            await companion.clear_history(conv_id)
        owner = await session.get(User, owner_id) if owner_id else None
        owner_tg = owner.tg_id if owner else None
        # A dead end here is where people leave. Offer the same category back
        # in one tap — they already told us what they wanted.
        slug = state.get("category")
        markup = (
            keyboards.jump_to_category(slug, "🔍 Find a new partner")
            if slug
            else keyboards.find_partner_keyboard()
        )
        for tg_id in filter(None, {state.get("partner_tg_id"), owner_tg}):
            try:
                await bot.send_message(
                    tg_id,
                    "⏱️ This conversation was closed after a period of inactivity.",
                    reply_markup=markup,
                )
            except Exception:
                pass


async def _maybe_nudge(
    bot: Bot,
    session,
    conv_id: int,
    state: dict,
    owner_id: int | None,
    now: float,
    last: float,
    nudge_after: int,
    watched: dict,
) -> None:
    """Both said hello and then froze — drop in one icebreaker, once.

    Only for conversations still in their opening minutes, and never for ones
    the silent-start check still owns (there, one side simply isn't there).
    """
    if nudge_after <= 0 or state.get("is_ai") or conv_id in watched:
        return
    if now - state.get("started_at", now) > FRESH_CHAT_SECONDS:
        return
    if now - last < nudge_after:
        return
    if not await chat_service.nudge_once(conv_id):
        return
    # Cache-or-static: this never makes a network call.
    ideas = await suggestions.icebreakers_cached(state.get("category_name", "conversation"), [])
    if not ideas:
        return
    # The scan visits one state entry per conversation, so the owner's own tg id
    # has to be looked up — the entry only carries their partner's.
    owner = await session.get(User, owner_id) if owner_id else None
    targets = {state.get("partner_tg_id"), owner.tg_id if owner else None}
    for tg_id in filter(None, targets):
        try:
            await bot.send_message(tg_id, f"💡 Need a spark? {ideas[0]}")
        except Exception:
            pass


async def _premium_expiry_notices(bot: Bot, session) -> None:
    for sub in await premium_service.expiring_soon(session, within_days=3):
        user = await session.get(User, sub.user_id)
        if user is None:
            continue
        expires = sub.expires_at
        if expires.tzinfo is None:  # SQLite returns naive datetimes
            expires = expires.replace(tzinfo=UTC)
        days_left = max(1, (expires - datetime.now(UTC)).days)
        sent = await notifications.send(bot, session, user, "premium_expiry", days=days_left)
        if sent:
            sub.expiry_notified = True


async def _once_per_day(marker: str) -> bool:
    r = get_redis()
    key = f"sched:{marker}:{datetime.now(UTC):%Y%m%d}"
    return bool(await r.set(key, "1", nx=True, ex=90000))


async def _busiest_category(session) -> tuple[str, str, int] | None:
    """(slug, name, waiting) for the category with the most people searching now.

    None when nobody is searching anywhere — the reminder must describe the
    queue as it actually is, so with an empty queue there is nothing to say.
    """
    rows = (
        await session.execute(
            select(Category.slug, Category.name).where(Category.enabled.is_(True))
        )
    ).all()
    best: tuple[str, str, int] | None = None
    for slug, name in rows:
        waiting = await queue_service.category_size(slug)
        if waiting and (best is None or waiting > best[2]):
            best = (slug, name, waiting)
    return best


async def _daily_reminders(bot: Bot, session) -> None:
    now = datetime.now(UTC)
    if now.hour != DAILY_REMINDER_HOUR_UTC:
        return
    busiest = await _busiest_category(session)
    if busiest is None:
        # Claim no marker: if somebody starts searching later this hour the
        # reminder can still go out, truthfully.
        return
    if not await _once_per_day("daily"):
        return
    slug, category_name, waiting = busiest
    week_ago = now - timedelta(days=7)
    stmt = (
        select(User)
        .where(
            User.status == UserStatus.ACTIVE,
            User.onboarded.is_(True),
            User.last_active_at >= week_ago,
        )
        .limit(500)
    )
    users = (await session.execute(stmt)).scalars().all()
    keyboard = keyboards.jump_to_category(slug, "🔍 Jump back in")
    for user in users:
        # Skip anyone already chatting or already queued — the latter would
        # also make the count wrong, since they are one of the waiters.
        if await chat_service.get_active(user.id):
            continue
        if await queue_service.user_queue(user.id):
            continue
        await notifications.send(
            bot, session, user, "daily_reminder",
            category=category_name,
            count=waiting,
            people="person" if waiting == 1 else "people",
            reply_markup=keyboard,
        )
        await asyncio.sleep(0.05)  # gentle on Telegram limits


async def _weekly_summaries(bot: Bot, session) -> None:
    now = datetime.now(UTC)
    if (
        now.weekday() != WEEKLY_SUMMARY_WEEKDAY
        or now.hour != DAILY_REMINDER_HOUR_UTC
        or not await _once_per_day("weekly")
    ):
        return
    week_ago = now - timedelta(days=7)
    stmt = select(User).where(
        User.status == UserStatus.ACTIVE, User.last_active_at >= week_ago
    ).limit(1000)
    users = (await session.execute(stmt)).scalars().all()
    from app.services import analytics

    for user in users:
        stats = await analytics.user_stats(session, user.id)
        if stats["conversations_7d"] == 0:
            continue
        await notifications.send(
            bot, session, user, "weekly_summary",
            chats=stats["conversations_7d"],
            messages=stats["messages_sent"],
            badges="—",
        )
        await asyncio.sleep(0.05)


# ── Scheduled matching events ───────────────────────────────────────────────

async def _event_notices(bot: Bot, session) -> None:
    """Remind people just before the weekly window, and open it publicly.

    Fifty users spread across a week is a dead app; the same fifty in one hour
    feels busy — which is the entire point of running an event.
    """
    if not await runtime_settings.flag_enabled(session, "events"):
        return
    settings = await runtime_settings.all_settings(session)
    title = event_service.title(settings)
    when = event_service.start_time_label(settings)

    if event_service.starts_within(settings, EVENT_REMINDER_LEAD_MINUTES) and (
        await _once_per_day("event-remind")
    ):
        week_ago = datetime.now(UTC) - timedelta(days=7)
        users = (
            await session.execute(
                select(User)
                .where(
                    User.status == UserStatus.ACTIVE,
                    User.onboarded.is_(True),
                    User.last_active_at >= week_ago,
                )
                .limit(500)
            )
        ).scalars().all()
        for user in users:
            await notifications.send(
                bot, session, user, "event_reminder", title=title, time=when
            )
            await asyncio.sleep(0.05)
        log.info("event reminder sent to %s users", len(users))

    if event_service.is_event_now(settings) and await _once_per_day("event-start"):
        await channel_service.post(
            bot,
            session,
            f"{title} is <b>live now</b> — everyone searches at the same time, "
            f"so matches come fast. Open the bot and pick a purpose. 👇",
            reply_markup=await _open_bot_keyboard(),
        )


async def _open_bot_keyboard():
    from app.bot import links
    from app.bot.loader import get_bot_username

    username = await get_bot_username()
    if not username:
        return None
    return keyboards.share_keyboard(links.start_link(username), "💬 Open PurposeMatch")


# ── Public channel ──────────────────────────────────────────────────────────

async def _daily_channel_post(bot: Bot, session) -> None:
    """One honest daily stat post. Skipped entirely on a dead day — an empty
    scoreboard is worse advertising than silence."""
    if not await channel_service.target(session):
        return
    hour = int(await runtime_settings.get_setting(session, "channel.post_hour_utc", 18))
    now = datetime.now(UTC)
    if now.hour != hour % 24 or not await _once_per_day("chpost"):
        return

    day_ago = now - timedelta(days=1)
    conversations = (
        await session.execute(
            select(func.count(Conversation.id)).where(
                Conversation.started_at >= day_ago, Conversation.is_ai.is_(False)
            )
        )
    ).scalar_one() or 0
    if conversations <= 0:
        log.info("skipping channel post: no conversations in the last 24h")
        return

    top_category = (
        await session.execute(
            select(Category.name)
            .join(Conversation, Conversation.category_id == Category.id)
            .where(Conversation.started_at >= day_ago)
            .group_by(Category.id)
            .order_by(func.count(Conversation.id).desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    waiting = sum((await queue_service.queue_sizes()).values())

    lines = [
        f"🔥 <b>Today on PurposeMatch</b>",
        f"💬 {conversations} anonymous conversation{'s' if conversations != 1 else ''}",
    ]
    if top_category:
        lines.append(f"🏆 Most active: <b>{top_category}</b>")
    if waiting:
        lines.append(f"🟢 {waiting} searching right now")
    lines.append("")
    lines.append("🔒 Anonymous, and not stored — AI reads a chat only if it's reported.")
    await channel_service.post(
        bot, session, "\n".join(lines), reply_markup=await _open_bot_keyboard()
    )
