"""/start, deep links, and the optional profile editor.

Signing up asks for nothing. A new user picks a purpose and is searching within
seconds; we borrow their Telegram first name and language as a starting profile.
The questionnaire still exists — it just runs later, as `/profile`, once they
have had a conversation and actually want better matches.

Deep links understood by /start:
  ref_{code}   — referral attribution (+ a welcome gift for the invitee)
  cat_{slug}   — skip the menu and start searching that category immediately
"""

import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards
from app.bot.handlers.match import begin_search, categories_message
from app.core import runtime_settings
from app.db.models import Profile, Referral, User
from app.services import chat as chat_service
from app.services import pairing
from app.services import premium as premium_service

log = logging.getLogger(__name__)
router = Router(name="start")


class ProfileEdit(StatesGroup):
    """One state, one question. The full form is the Mini App's job."""

    interests = State()


WELCOME = (
    "👋 <b>Welcome to PurposeMatch!</b>\n\n"
    "Meet people who want the <i>same thing at the same moment</i> — a coding partner, "
    "English practice, a study buddy, startup brainstorming and much more.\n\n"
    "🕵️ You are always <b>anonymous</b>: partners only ever see your display name, "
    "never your Telegram account.\n"
    "🔒 <b>Nothing you say is stored or read.</b> Messages live only in memory for 24h, "
    "and AI reviews a conversation <i>only</i> if someone reports it — never otherwise."
)

# Bridges the welcome into the category picker. They arrive as one message:
# three notifications in a row before the user has done anything reads as spam,
# and the first thing a new user sees should be the buttons, not a wall.
ONBOARD_BRIDGE = (
    "Pick what you're looking for — you can be chatting in seconds. "
    "(Profile details are optional: /profile whenever you want better matches.)"
)


async def _quick_provision(message: Message, user: User, profile: Profile) -> None:
    """Give a brand-new user a usable profile without asking them anything."""
    if not profile.display_name:
        first = (message.from_user.first_name or "").strip()
        profile.display_name = (first or "Anonymous")[:64]
    if not profile.languages_spoken and user.language_code:
        profile.languages_spoken = [user.language_code.split("-")[0].lower()]
    user.onboarded = True


async def _credit_referral(
    message: Message, session: AsyncSession, user: User, code: str
) -> None:
    referrer = (
        await session.execute(select(User).where(User.referral_code == code))
    ).scalar_one_or_none()
    if referrer is None or referrer.id == user.id:
        return
    existing = (
        await session.execute(select(Referral).where(Referral.referee_id == user.id))
    ).scalar_one_or_none()
    if existing is not None:
        return
    session.add(Referral(referrer_id=referrer.id, referee_id=user.id))

    # The invitee is rewarded immediately; the inviter only after the invitee
    # actually completes a chat (see gamification.maybe_grant_referral_reward),
    # which is what makes farming invites pointless.
    days = int(
        await runtime_settings.get_setting(session, "referral.referee_premium_days", 3)
    )
    if days > 0:
        await premium_service.grant_days(session, user.id, days, source="referral")
        await message.answer(
            f"🎁 <b>Welcome gift:</b> {days} days of Premium, because a friend invited you. "
            "Unlimited matches and priority in the queue."
        )


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    session: AsyncSession,
    user: User,
    profile: Profile,
) -> None:
    await state.clear()  # never let a half-finished profile edit swallow /start
    payload = (command.args or "").strip()
    fresh = not user.onboarded

    if fresh:
        if payload.startswith("ref_"):
            await _credit_referral(message, session, user, payload[4:])
        await _quick_provision(message, user, profile)

    welcomed = False
    if payload.startswith("cat_") and await runtime_settings.flag_enabled(
        session, "deep_links"
    ):
        category = await pairing.category_by_slug(session, payload[4:])
        if category is not None and category.enabled and not category.archived:
            # A deep link goes straight to the search card, so the welcome
            # cannot ride along with the picker — it gets its own message here.
            if fresh:
                await message.answer(WELCOME)
                welcomed = True
            error = await begin_search(session, user, profile, category, target=message)
            if error is None:
                return
            await message.answer(error)

    if fresh:
        text, markup = await categories_message(session, user)
        intro = "" if welcomed else f"{WELCOME}\n\n"
        await message.answer(f"{intro}{ONBOARD_BRIDGE}\n\n{text}", reply_markup=markup)
        return

    await message.answer(
        f"Welcome back, <b>{profile.display_name}</b>! What would you like to do?",
        reply_markup=keyboards.main_menu(),
    )


# ── Optional profile editor ─────────────────────────────────────────────────
#
# The full form (languages, goals, availability, bio) lives in the Mini App —
# a webview is the right shape for a form. The bot keeps one fast path, because
# interests are the field that actually moves match quality.

_EDIT_INTRO = (
    "✏️ <b>Your profile</b>\n\n"
    "Everything — languages, goals, availability, bio — lives in the app.\n\n"
)
_EDIT_FAST_PATH = (
    "Or just send me your interests right here, comma-separated:\n"
    "<code>python, chess, running</code>\n\n"
    "<i>/cancel to leave things as they are.</i>"
)


async def _begin_edit(message: Message, state: FSMContext, *, armed: bool) -> None:
    if armed:
        await state.set_state(ProfileEdit.interests)
    await message.answer(
        _EDIT_INTRO + (_EDIT_FAST_PATH if armed else "You're mid-conversation, so I won't "
                       "listen for interests here — that would swallow your next message."),
        reply_markup=keyboards.webapp_keyboard("profile", "✏️ Edit full profile"),
    )


@router.message(Command("profile"))
async def cmd_profile(message: Message, state: FSMContext, user: User) -> None:
    # Never arm the capture state during a chat: a matching state filter beats
    # the relay handler, so the user's next message to their partner would be
    # eaten as "interests" instead of being delivered.
    busy = bool(await chat_service.get_active(user.id))
    await _begin_edit(message, state, armed=not busy)


@router.callback_query(F.data == "profile:edit")
async def cb_profile_edit(call: CallbackQuery, state: FSMContext, user: User) -> None:
    await call.answer()
    busy = bool(await chat_service.get_active(user.id))
    await _begin_edit(call.message, state, armed=not busy)


@router.message(StateFilter(ProfileEdit), Command("cancel"))
async def pe_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("No problem — nothing changed.", reply_markup=keyboards.main_menu())


@router.message(ProfileEdit.interests, F.text & ~F.text.startswith("/"))
async def pe_interests(
    message: Message, state: FSMContext, user: User, profile: Profile
) -> None:
    text = message.text.strip()
    if text.lower() != "skip":
        items = [x.strip().lower() for x in text.split(",") if x.strip()][:15]
        if not items:
            await message.answer("Send at least one interest, e.g. <code>python, chess</code>")
            return  # stay in the state so they can try again
        profile.interests = items
    user.onboarded = True
    await state.clear()
    await message.answer(
        "✅ <b>Saved!</b> Richer profiles get better matches — the rest of the form "
        "is in the app.",
        reply_markup=keyboards.main_menu(),
    )


@router.message(ProfileEdit.interests)
async def pe_not_text(message: Message) -> None:
    """Anything that isn't text would otherwise fall through to the chat relay,
    leaving the user stuck in a state they can't see."""
    await message.answer(
        "Send your interests as text, e.g. <code>python, chess</code> — or /cancel."
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>PurposeMatch</b>\n\n"
        "<b>In this chat</b>\n"
        "/match — find a partner by purpose\n"
        "/practice — warm up with an AI partner\n"
        "/end — leave the current conversation\n"
        "/favourites — invite a favourite partner back\n"
        "<i>while chatting:</i> /report /block /mute /translate /reveal\n"
        "<i>while searching:</i> /cancel\n\n"
        "<b>Everything else</b>\n"
        "/profile — interests here, the full form in the app\n"
        "/invite — your referral link\n"
        "/premium — premium plans\n"
        "/appeal — appeal an account restriction\n\n"
        "History, stats, notification settings and blocked people all live in "
        "the app — tap below.\n\n"
        "🔒 <b>Your privacy</b>\nPartners only ever see your display name. Messages are kept "
        "in memory for 24 hours and never written to disk, and AI reads a conversation "
        "<i>only</i> after someone files a report — there is no background scanning.",
        reply_markup=keyboards.main_menu(),
    )
