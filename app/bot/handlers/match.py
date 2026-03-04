"""Category selection → queue → AI fallback → switch-to-human callbacks."""

import logging
from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards
from app.core import background, runtime_settings
from app.core.cache import get_redis
from app.db.models import Category, Profile, User
from app.services import chat as chat_service
from app.services import keyboard_lifecycle, pairing, premium, recall
from app.services import queue as queue_service
from app.services.ai import companion

log = logging.getLogger(__name__)
router = Router(name="match")


async def _enabled_categories(session: AsyncSession) -> list[Category]:
    stmt = (
        select(Category)
        .where(Category.enabled.is_(True), Category.archived.is_(False))
        .order_by(Category.sort_order)
    )
    return list((await session.execute(stmt)).scalars())


async def _daily_limit_ok(session: AsyncSession, user: User) -> bool:
    if await premium.is_premium(session, user.id):
        limit = int(await runtime_settings.get_setting(session, "limits.daily_matches_premium", 0))
    else:
        limit = int(await runtime_settings.get_setting(session, "limits.daily_matches_free", 10))
    if limit <= 0:
        return True
    key = f"daily:matches:{user.id}:{datetime.now(UTC):%Y%m%d}"
    r = get_redis()
    count = await r.incr(key)
    await r.expire(key, 86400)
    return count <= limit


@router.message(Command("match"))
async def cmd_match(message: Message, session: AsyncSession, user: User) -> None:
    await show_categories(message, session, user)


def _is_rating_card(message: Message) -> bool:
    """Does this message still offer stars? Then it is not ours to overwrite."""
    markup = getattr(message, "reply_markup", None)
    return any(
        (button.callback_data or "").startswith("rate:")
        for row in (markup.inline_keyboard if markup else [])
        for button in row
    )


# A third of the catalogue is already named for the person you are looking for
# ("Coding Partner", "Study Buddy"), so appending the noun unconditionally gave
# us "Searching for your Coding Partner partner…".
_PARTNER_NOUNS = ("partner", "buddy", "friend", "mate", "companion")


def partner_phrase(category_name: str) -> str:
    """`Coding Partner` → itself; `English Practice` → `English Practice partner`."""
    if category_name.lower().rstrip("s").endswith(_PARTNER_NOUNS):
        return category_name
    return f"{category_name} partner"


@router.callback_query(F.data == "menu:match")
async def cb_menu_match(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    await call.answer()
    # Replace the card that was tapped instead of stacking a second one under
    # it: "🔍 Find a partner" is that card's exit, and the picker answers the
    # same question. The one exception is the rating prompt — editing it away
    # would quietly cost the user their chance to rate, and us the reputation
    # signal, so that one gets a fresh message.
    await show_categories(call.message, session, user, edit=not _is_rating_card(call.message))


async def categories_message(
    session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The category picker, or an honest explanation of why there isn't one.

    Split out from `show_categories` so the Mini App hand-off endpoint can build
    exactly the same message without a `Message` to answer.
    """
    if await chat_service.get_active(user.id):
        return "You're already in a conversation — /end it first. 💬", None
    if await queue_service.user_queue(user.id):
        return "You're already in the queue!", keyboards.searching_keyboard()
    categories = await _enabled_categories(session)
    if not categories:
        return "No categories are open right now — check back soon!", None
    counts = await queue_service.queue_sizes()
    waiting = sum(counts.get(c.slug, 0) for c in categories)
    header = "🎯 <b>What are you looking for right now?</b>"
    if waiting:
        header += f"\n🟢 <b>{waiting}</b> {'person is' if waiting == 1 else 'people are'} searching right now."
    return header, keyboards.categories_keyboard(categories, counts=counts)


async def show_categories(
    message: Message, session: AsyncSession, user: User, *, edit: bool = False
) -> None:
    text, markup = await categories_message(session, user)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
            return
        except Exception:
            # Too old to edit, or unchanged. A visible answer beats a silent
            # no-op — the user pressed a button and must see something happen.
            pass
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("catpage:"))
async def cb_category_page(call: CallbackQuery, session: AsyncSession) -> None:
    page = int(call.data.split(":", 1)[1])
    categories = await _enabled_categories(session)
    counts = await queue_service.queue_sizes()
    await call.message.edit_reply_markup(
        reply_markup=keyboards.categories_keyboard(categories, page=page, counts=counts)
    )
    await call.answer()


async def begin_search(
    session: AsyncSession,
    user: User,
    profile: Profile,
    category: Category,
    *,
    target: Message,
    edit: bool = False,
) -> str | None:
    """Put the user in a category queue and confirm it.

    Shared by the category buttons, `/start cat_…` deep links and recall pings.
    Returns a short error string when the search could not start, else None.
    """
    if category is None or not category.enabled or category.archived:
        return "That category is unavailable."
    if not user.onboarded:
        return "Send /start first."
    if await chat_service.get_active(user.id):
        return "You're already chatting — /end first."
    if await queue_service.user_queue(user.id):
        return "You're already in the queue."
    if not await _daily_limit_ok(session, user):
        return "You've reached today's match limit. Premium removes it! 💎"

    candidate = await pairing.build_candidate(session, user, profile)
    await queue_service.enqueue(category.slug, candidate)
    await recall.forget(category.slug, user.id)

    others = max(0, await queue_service.category_size(category.slug) - 1)
    company = (
        f"🟢 {others} other {'person is' if others == 1 else 'people are'} searching here.\n"
        if others
        else ""
    )
    # In practice categories the AI partner is a real choice, offered now rather
    # than after a timeout — waiting for the fallback advertises an empty room.
    practice_with = None
    if await runtime_settings.flag_enabled(session, "ai_fallback") and (
        category.slug in await companion.practice_categories(session)
    ):
        practice_with = (await companion.resolve_config(session, category.slug)).name

    # One message, not two. The buttons belong to the same card as the text
    # that explains them, and there is exactly one thing to replace when the
    # match lands.
    body = (
        f"🔍 <b>Searching for your {category.icon} {partner_phrase(category.name)}…</b>\n"
        f"⏳ You're in the queue — tap below or send /cancel to stop.\n\n"
        f"{company}"
        f"We match on languages, interests, timezone and goals. "
        f"No need to wait here — carry on with your day and we'll ping you "
        f"in this chat the moment someone turns up."
    )
    markup = keyboards.searching_keyboard(practice_with)
    sent = None
    if edit:
        try:
            edited = await target.edit_text(body, reply_markup=markup)
            # edit_text answers True for inline messages, which carry no id we
            # could remember. Treat that like a failed edit and send our own.
            sent = edited if getattr(edited, "message_id", None) else None
        except Exception:
            sent = None
    if sent is None:
        sent = await target.answer(body, reply_markup=markup)
    # Remember it so the buttons can be taken back the moment this stops being
    # true — on a match, or on a /cancel typed somewhere else in the chat.
    await keyboard_lifecycle.remember(
        keyboard_lifecycle.queue_scope(user.id),
        sent.chat.id,
        sent.message_id,
        keyboard_lifecycle.QUEUE_TTL,
    )

    # Someone who gave up on this category earlier deserves to know a human arrived.
    background.spawn(
        recall.announce(category.slug, user.id), name=f"recall-{category.slug}"
    )
    return None


@router.callback_query(F.data.startswith("cat:"))
async def cb_pick_category(
    call: CallbackQuery, session: AsyncSession, user: User, profile: Profile
) -> None:
    slug = call.data.split(":", 1)[1]
    category = await pairing.category_by_slug(session, slug)
    error = await begin_search(
        session, user, profile, category, target=call.message, edit=True
    )
    await call.answer(error or "", show_alert=bool(error))


async def _leave_queue(user_id: int) -> str | None:
    """Dequeue and remember the miss, so we can call them back later."""
    category = await queue_service.dequeue(user_id)
    if category:
        await recall.remember(category, user_id)
    return category


@router.callback_query(F.data == "q:cancel")
async def cb_cancel_queue(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    category = await _leave_queue(user.id)
    if state and state.get("is_ai"):
        # Cancelling the search while chatting with AI just stops the search.
        await keyboard_lifecycle.retire(call.bot, keyboard_lifecycle.queue_scope(user.id))
        await call.answer("Search stopped — enjoy the AI chat! Use /end to leave it.")
        return
    if category:
        await call.message.edit_text(
            "Search cancelled — we'll ping you if someone starts searching here. "
            "Or come back any time with /match!"
        )
    # The cancel button also rides on position pings and the relay fallback, so
    # the message just edited is often not the one we remembered.
    await keyboard_lifecycle.retire(call.bot, keyboard_lifecycle.queue_scope(user.id))
    await call.answer()


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, user: User) -> None:
    category = await _leave_queue(user.id)
    if category:
        await keyboard_lifecycle.retire(
            message.bot, keyboard_lifecycle.queue_scope(user.id)
        )
        await message.answer(
            "Search cancelled — we'll ping you if someone starts searching here. "
            "Or come back any time with /match!"
        )
    else:
        await message.answer("You're not in a queue right now.")


# ── AI fallback offer ───────────────────────────────────────────────────────

@router.callback_query(F.data.in_({"ai:accept", "ai:now"}))
async def cb_ai_accept(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    """Start the AI practice partner — either from the fallback offer (`ai:accept`)
    or straight away from the searching message (`ai:now`)."""
    category = await queue_service.user_queue(user.id)
    if not category:
        await call.answer("You're no longer in the queue — /match to start again.", show_alert=True)
        return
    if await chat_service.get_active(user.id):
        await call.answer("Already chatting!", show_alert=True)
        return
    entries = {e["user_id"]: e for e in await queue_service.entries(category)}
    entry = entries.get(user.id)
    if entry is None:
        await call.answer("Queue entry expired — /match again.", show_alert=True)
        return
    await call.answer()
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await pairing.start_ai_chat(session, call.bot, entry, category)


@router.callback_query(F.data == "ai:decline")
async def cb_ai_decline(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    category = await queue_service.user_queue(user.id)
    if category:
        await queue_service.update_entry(category, user.id, ai_offered=True)
    await call.answer()
    await call.message.edit_text(
        "👍 Staying in the human-only queue.", reply_markup=None
    )
    await call.message.answer("⏳ Still searching…", reply_markup=keyboards.searching_keyboard())


@router.message(Command("practice"))
async def cmd_practice(
    message: Message, session: AsyncSession, user: User, profile: Profile
) -> None:
    """Start a practice session directly, without joining a queue first."""
    if not await runtime_settings.flag_enabled(session, "ai_fallback"):
        await message.answer("Practice sessions are currently unavailable.")
        return
    if await chat_service.get_active(user.id):
        await message.answer("You're already in a conversation — /end it first. 💬")
        return
    slugs = await companion.practice_categories(session)
    categories = [c for c in await _enabled_categories(session) if c.slug in slugs]
    if not categories:
        await message.answer("No practice topics are open right now — try /match.")
        return
    name = (await companion.resolve_config(session)).name
    await message.answer(
        f"✨ <b>Practise with {name}</b> — an AI partner, not a human. "
        "Pick a topic and we'll start right away.",
        reply_markup=keyboards.practice_keyboard(categories),
    )


@router.callback_query(F.data.startswith("prac:"))
async def cb_practice_topic(
    call: CallbackQuery, session: AsyncSession, user: User, profile: Profile
) -> None:
    slug = call.data.split(":", 1)[1]
    category = await pairing.category_by_slug(session, slug)
    if category is None or not category.enabled or category.archived:
        await call.answer("That topic is unavailable.", show_alert=True)
        return
    if await chat_service.get_active(user.id):
        await call.answer("You're already chatting — /end first.", show_alert=True)
        return
    await call.answer()
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    entry = await pairing.build_candidate(session, user, profile)
    await pairing.start_ai_chat(session, call.bot, entry, slug)


# ── Switch-to-human offer ───────────────────────────────────────────────────

@router.callback_query(F.data == "sw:accept")
async def cb_switch_accept(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    ok = await pairing.accept_switch(session, call.bot, user.id)
    await call.answer()
    if ok:
        await call.message.edit_text("✨ Connecting you now…")
    else:
        await call.message.edit_text("That offer expired — you're still in the queue.")


@router.callback_query(F.data == "sw:stay")
async def cb_switch_stay(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    await pairing.decline_switch(session, call.bot, user.id, keep_searching=False)
    await call.answer()
    await call.message.edit_text(
        "🤖 Staying with your AI companion. The search is paused — /end the chat "
        "and /match whenever you want a human partner."
    )


@router.callback_query(F.data == "sw:later")
async def cb_switch_later(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    await pairing.decline_switch(session, call.bot, user.id, keep_searching=True)
    await call.answer()
    await call.message.edit_text(
        "🕐 No problem — we'll keep searching and offer the next great match."
    )
