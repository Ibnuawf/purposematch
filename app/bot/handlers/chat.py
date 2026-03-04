"""Anonymous chat relay + in-chat actions.

Text/voice from one partner is re-sent by the bot to the other, so neither ever
sees a Telegram identity. AI conversations route to the companion instead.
"""

import asyncio
import contextlib
import logging
import time
from datetime import UTC, datetime
from html import escape as html_escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, links
from app.core import rate_limit, runtime_settings
from app.core.cache import get_redis
from app.db.models import (
    Category,
    Conversation,
    ConversationEndReason,
    Favourite,
    Profile,
    Rating,
    ReconnectRequest,
    ReconnectStatus,
    User,
)
from app.core import background
from app.db.session import db_session
from app.services import chat as chat_service
from app.services import gamification, moderation, notifications, pairing
from app.services import queue as queue_service
from app.services.ai import companion, suggestions
from app.services.ai.moderation import review_report


async def _review_report_bg(report_id: int) -> None:
    """AI review runs on its own session so it never holds the handler's."""
    try:
        async with db_session() as session:
            await review_report(session, report_id)
    except Exception:
        log.exception("AI review failed for report %s", report_id)

log = logging.getLogger(__name__)
router = Router(name="chat")

LAST_MSG_KEY = "chat:lastmsg:"   # partner's last text, per user — for /translate
REVEAL_KEY = "chat:reveal:"      # pending reveal request, per conversation
POST_REVEAL_KEY = "chat:prev:"   # post-conversation reveal offer, 24h window
SHARE_CARD_KEY = "share:card:"   # at most one share prompt per user per 3 days
PROFILE_NUDGE_KEY = "nudge:profile:"

POST_REVEAL_TTL = 86_400
SHARE_CARD_TTL = 3 * 86_400
PROFILE_NUDGE_TTL = 7 * 86_400


# ── Helpers ─────────────────────────────────────────────────────────────────

def _fmt_duration(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {secs}s"


def _username_label(u: User | None) -> str:
    return f"@{u.tg_username}" if u and u.tg_username else "(no username set)"


async def _category_of(session: AsyncSession, conv: Conversation | None) -> Category | None:
    if conv is None or not conv.category_id:
        return None
    return await session.get(Category, conv.category_id)


async def _share_link(slug: str | None, text: str) -> str | None:
    """Telegram forward sheet for an invite — None if the bot name is unknown."""
    from app.bot.loader import get_bot_username

    username = await get_bot_username()
    if not username:
        return None
    link = links.category_link(username, slug) if slug else links.start_link(username)
    return links.share_url(link, text)


async def _send_postchat_invite(session: AsyncSession, send, user: User) -> bool:
    """Send the referral invite after a good chat.

    Returns False (so the caller can fall back to the generic share card) when
    referrals are disabled or the bot username is unknown — the invite link
    can't be built without it, and the apology text `invite_message` returns in
    that case would be a strange thing to send unsolicited.
    """
    if not await runtime_settings.flag_enabled(session, "referrals"):
        return False
    from app.bot.handlers.misc import invite_message  # lazy, like _share_link

    text, markup = await invite_message(session, user)
    if markup is None:
        return False
    await send(text, reply_markup=markup, disable_web_page_preview=True)
    return True


async def _finish_conversation(
    session: AsyncSession, bot, user: User, state: dict, reason: str
) -> None:
    conv = await chat_service.end_conversation(
        session, state["conversation_id"], reason, bot=bot
    )
    duration = time.time() - state.get("started_at", time.time())

    if state.get("is_ai"):
        await companion.clear_history(state["conversation_id"])
        await queue_service.dequeue(user.id)
        await bot.send_message(
            user.tg_id,
            f"Conversation with the AI companion ended ({_fmt_duration(duration)}). "
            "Ready for a human? /match",
        )
        return

    # Reputation + badges for a completed human chat
    for uid in (user.id, state.get("partner_id")):
        if not uid:
            continue
        delta = int(await runtime_settings.get_setting(session, "reputation.completed_chat", 2))
        if duration >= 300:  # only meaningful chats earn reputation
            await moderation.add_reputation(
                session, uid, delta, "completed_chat", f"conversation:{state['conversation_id']}"
            )
        new_badges = await gamification.check_conversation_badges(session, uid)
        if duration >= 3600:
            marathon = await gamification.award_badge(session, uid, "marathon")
            if marathon:
                new_badges.append(marathon)
        target_user = user if uid == user.id else await session.get(User, uid)
        for badge in new_badges:
            try:
                await bot.send_message(
                    target_user.tg_id,
                    f"🏅 New badge: <b>{badge.name}</b> — {badge.description}",
                )
            except Exception:
                pass
        reward = await gamification.maybe_grant_referral_reward(session, uid)
        if reward:
            referrer_id, days = reward
            referrer = await session.get(User, referrer_id)
            if referrer:
                await notifications.send(
                    bot, session, referrer, "referral_reward", days=days
                )

    ratings_on = await runtime_settings.flag_enabled(session, "ratings")
    for tg_id, other_name in (
        (user.tg_id, state["partner_name"]),
        (state.get("partner_tg_id"), "your partner"),
    ):
        if not tg_id:
            continue
        try:
            text = (
                f"💬 Conversation ended ({_fmt_duration(duration)}). "
                "Thanks for keeping it kind!"
            )
            if ratings_on:
                await bot.send_message(
                    tg_id,
                    text + f"\n\nHow was chatting with <b>{other_name}</b>?",
                    reply_markup=keyboards.rating_keyboard(state["conversation_id"]),
                )
            else:
                await bot.send_message(tg_id, text)
        except Exception:
            pass

    # With ratings off there is no 4★ moment, so a genuinely good chat (long
    # enough, both sides spoke) is the next-best peak to offer the invite at.
    # Same cooldown key as the rating path — the two can never double-prompt.
    if not ratings_on and conv is not None:
        min_secs = int(
            await runtime_settings.get_setting(session, "referral.postchat_min_seconds", 300)
        )
        good = (
            duration >= min_secs
            and (conv.messages_a or 0) > 0
            and (conv.messages_b or 0) > 0
        )
        if good and await get_redis().set(
            f"{SHARE_CARD_KEY}{user.id}", "1", nx=True, ex=SHARE_CARD_TTL
        ):
            async def _send(text: str, **kwargs) -> None:
                await bot.send_message(user.tg_id, text, **kwargs)

            try:
                await _send_postchat_invite(session, _send, user)
            except Exception:
                pass

    await _nudge_empty_profiles(session, bot, user.id, state.get("partner_id"))


async def _nudge_empty_profiles(session: AsyncSession, bot, *user_ids: int | None) -> None:
    """Ask for interests only *after* a real conversation.

    Before someone's first chat this question is friction; afterwards it is an
    obvious win they now have a reason to care about.
    """
    r = get_redis()
    for uid in user_ids:
        if not uid:
            continue
        profile = await session.get(Profile, uid)
        if profile is None or profile.interests:
            continue
        if not await r.set(f"{PROFILE_NUDGE_KEY}{uid}", "1", nx=True, ex=PROFILE_NUDGE_TTL):
            continue
        target = await session.get(User, uid)
        if target is None:
            continue
        try:
            await bot.send_message(
                target.tg_id,
                "✨ Want better matches? Add a few interests — it takes 20 seconds.",
                reply_markup=keyboards.edit_profile_keyboard(),
            )
        except Exception:
            pass


# ── Commands inside a chat ──────────────────────────────────────────────────

@router.message(Command("end"))
async def cmd_end(message: Message, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        await message.answer("You're not in a conversation. /match to find a partner!")
        return
    await _finish_conversation(session, message.bot, user, state, ConversationEndReason.USER_LEFT)


@router.message(Command("report"))
async def cmd_report(message: Message, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai"):
        await message.answer("You can report a partner only during a human conversation.")
        return
    limit = int(await runtime_settings.get_setting(session, "safety.max_reports_per_day", 10))
    if not await rate_limit.allow(f"report:{user.id}", limit, 86400):
        await message.answer("You've filed a lot of reports today — please try again tomorrow.")
        return
    await message.answer("What happened?", reply_markup=keyboards.report_reason_keyboard())


@router.callback_query(F.data.startswith("rep:"))
async def cb_report_reason(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    reason = call.data.split(":", 1)[1]
    if reason == "cancel":
        await call.message.delete()
        await call.answer()
        return
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai") or not state.get("partner_id"):
        await call.answer("No active partner to report.", show_alert=True)
        return
    report = await moderation.file_report(
        session, user.id, state["partner_id"], state["conversation_id"], reason
    )
    await call.answer("Report filed.")
    await call.message.edit_text(
        "🚩 <b>Report filed.</b> Our team (assisted by AI review of the transcript) will look "
        "at it shortly. The conversation has been closed for your safety."
    )
    # Kick off AI review out-of-band so the user isn't kept waiting.
    background.spawn(_review_report_bg(report.id), name=f"ai-review-{report.id}")
    await _finish_conversation(session, call.bot, user, state, ConversationEndReason.MODERATION)


@router.message(Command("block"))
async def cmd_block(message: Message, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai") or not state.get("partner_id"):
        await message.answer("You can block a partner only during a human conversation.")
        return
    await moderation.block_user(session, user.id, state["partner_id"])
    await message.answer("🚫 Blocked. You will never be matched with them again.")
    await _finish_conversation(session, message.bot, user, state, ConversationEndReason.USER_LEFT)


@router.message(Command("mute"))
async def cmd_mute(message: Message, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai") or not state.get("partner_id"):
        await message.answer("You can mute a partner only during a human conversation.")
        return
    await moderation.block_user(session, user.id, state["partner_id"], muted_only=True)
    await message.answer("🔇 Muted — you won't be matched with them again (no penalty applied).")
    await _finish_conversation(session, message.bot, user, state, ConversationEndReason.USER_LEFT)


async def _translate_last(session: AsyncSession, user: User, profile: Profile) -> str:
    """Translate the partner's last message. Shared by /translate and the button.

    Order matters: the rate limit sits *after* the lookup so "nothing to
    translate yet" never burns a token. The limit itself is not optional —
    `suggestions.translate` keys its cache on a hash of the message text, so the
    hit rate is near zero and every call is real paid HTTP.
    """
    if not await runtime_settings.flag_enabled(session, "translation"):
        return "Translation is currently disabled."
    last = await get_redis().get(f"{LAST_MSG_KEY}{user.id}")
    if not last:
        return "No partner message to translate yet."
    if not await rate_limit.allow(f"ai:translate:{user.id}", 5, 60):
        return "Give it a moment before translating again."
    target = (profile.languages_spoken or ["english"])[0]
    await session.commit()   # don't hold a DB connection across the AI call
    translated = await suggestions.translate(last, target)
    return (
        f"🌐 <b>Translation ({target}):</b>\n{translated}" if translated
        else "Couldn't translate right now — try again in a moment."
    )


@router.message(Command("translate"))
async def cmd_translate(
    message: Message, session: AsyncSession, user: User, profile: Profile
) -> None:
    await message.answer(await _translate_last(session, user, profile))


@router.callback_query(F.data == "chat:tr")
async def cb_chat_translate(
    call: CallbackQuery, session: AsyncSession, user: User, profile: Profile
) -> None:
    # Answer first: the translation budget is 12s, which would blow the callback
    # spinner. aiogram allows only one answer per callback, so the result goes
    # out as a message.
    await call.answer("Translating…")
    await call.message.answer(await _translate_last(session, user, profile))


@router.message(Command("reveal"))
async def cmd_reveal(message: Message, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai") or not state.get("partner_tg_id"):
        await message.answer("Identity reveal only works in a human conversation.")
        return
    await get_redis().set(
        f"{REVEAL_KEY}{state['conversation_id']}:{user.id}", "1", ex=3600
    )
    await message.answer("🔐 Reveal request sent — if they agree, you'll both see usernames.")
    await message.bot.send_message(
        state["partner_tg_id"],
        "🔐 Your partner would like to <b>mutually reveal identities</b> (Telegram usernames). "
        "Only happens if you both agree.",
        reply_markup=keyboards.reveal_keyboard(),
    )


@router.callback_query(F.data.startswith("reveal:"))
async def cb_reveal(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    choice = call.data.split(":", 1)[1]
    state = await chat_service.get_active(user.id)
    await call.answer()
    if not state or state.get("is_ai"):
        await call.message.edit_text("The conversation has already ended.")
        return
    if choice == "no":
        await call.message.edit_text("👍 Staying anonymous.")
        await call.bot.send_message(
            state["partner_tg_id"], "Your partner chose to stay anonymous — all good!"
        )
        return
    requested = await get_redis().get(
        f"{REVEAL_KEY}{state['conversation_id']}:{state['partner_id']}"
    )
    if not requested:
        await call.message.edit_text("That reveal request expired.")
        return
    partner = await session.get(User, state["partner_id"])
    conv = await session.get(Conversation, state["conversation_id"])
    if conv:
        conv.identity_revealed = True
    me_name = f"@{user.tg_username}" if user.tg_username else "(no username set)"
    partner_name = f"@{partner.tg_username}" if partner and partner.tg_username else "(no username set)"
    await call.message.edit_text(f"🤝 Identities revealed! Your partner is {partner_name}")
    await call.bot.send_message(
        state["partner_tg_id"], f"🤝 Identities revealed! Your partner is {me_name}"
    )


# ── Inline chat action buttons ──────────────────────────────────────────────

@router.callback_query(F.data == "chat:end")
async def cb_chat_end(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    await call.answer()
    if state:
        await _finish_conversation(session, call.bot, user, state, ConversationEndReason.USER_LEFT)


@router.callback_query(F.data == "chat:report")
async def cb_chat_report(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state or state.get("is_ai"):
        await call.answer("Reports apply to human conversations.", show_alert=True)
        return
    await call.answer()
    await call.message.answer("What happened?", reply_markup=keyboards.report_reason_keyboard())


@router.callback_query(F.data == "chat:ice")
async def cb_chat_ice(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        await call.answer("No active conversation.", show_alert=True)
        return
    if not await runtime_settings.flag_enabled(session, "icebreakers"):
        await call.answer("Icebreakers are disabled.", show_alert=True)
        return
    await call.answer("Thinking…")
    await session.commit()   # release the DB connection before the AI call
    ideas = await suggestions.icebreakers(state.get("category_name", "conversation"), [])
    await call.message.answer("💡 " + "\n💡 ".join(ideas))


@router.callback_query(F.data.startswith("ice:s:"))
async def cb_send_icebreaker(
    call: CallbackQuery, session: AsyncSession, user: User, profile: Profile
) -> None:
    """Send one of the offered questions to the partner, as if it were typed."""
    try:
        _, _, raw_conv, raw_index = call.data.split(":", 3)
        conv_id, index = int(raw_conv), int(raw_index)
    except ValueError:
        await call.answer()
        return

    state = await chat_service.get_active(user.id)
    if not state:
        await call.answer("That chat has ended.", show_alert=True)
        return
    # The button carries its own conversation id precisely so a stale card from
    # an earlier chat cannot fire its question into the current one.
    if state.get("conversation_id") != conv_id:
        await call.answer("That chat has ended.", show_alert=True)
        return
    if state.get("is_ai"):
        await call.answer("Just type — your practice partner is listening.", show_alert=True)
        return

    questions = await chat_service.offered_icebreakers(conv_id)
    if not 0 <= index < len(questions):
        await call.answer("That suggestion expired.", show_alert=True)
        return

    # Same budget as typing: this button makes the bot send a message, so it
    # cannot be a way around the user's own flood limit.
    flood = int(await runtime_settings.get_setting(session, "safety.rate_limit_msgs_per_10s", 15))
    if not await rate_limit.allow(f"relay:{user.id}", flood, 10):
        await call.answer("🐢 Slow down a little, please.", show_alert=True)
        return
    # A double-tap arrives with the second callback already in flight, so the
    # keyboard edit below is not a guard — this claim is.
    if not await chat_service.claim_icebreaker(conv_id, user.id):
        await call.answer("Already sent.")
        return

    await call.answer("Sent!")
    delivered = await deliver_text(
        call.bot,
        session,
        state=state,
        sender_id=user.id,
        sender_name=profile.display_name or "Partner",
        text=questions[index],
    )
    # Retire both: someone who just asked question 1 does not fire question 2 a
    # second later, and leaving the sibling live reads as a bot.
    try:
        await call.message.edit_reply_markup(
            reply_markup=keyboards.chat_actions_keyboard(
                translate=_has_translate_button(call.message)
            )
        )
    except TelegramAPIError:
        pass
    if not delivered:
        await call.message.answer(
            "⚠️ Your partner seems unreachable. Use /end to close this conversation."
        )


def _has_translate_button(message: Message) -> bool:
    """Keep the translate row if this card had one — it is language-dependent."""
    markup = getattr(message, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) or []
    return any(b.callback_data == "chat:tr" for row in rows for b in row)


@router.callback_query(F.data == "chat:topic")
async def cb_chat_topic(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        await call.answer("No active conversation.", show_alert=True)
        return
    if not await rate_limit.allow(f"ai:topic:{user.id}", 3, 60):
        await call.answer("Give it a moment before asking again.", show_alert=True)
        return
    await call.answer("Thinking…")
    recent = [
        m.get("text") or "" for m in await chat_service.read_buffer(state["conversation_id"])
    ]
    await session.commit()   # release the DB connection before the AI call
    idea = await suggestions.topic_suggestions(state.get("category_name", "conversation"), recent)
    await call.message.answer(f"🧭 {idea}" if idea else "🧭 How about sharing what you're working on this week?")


@router.callback_query(F.data == "chat:timer")
async def cb_chat_timer(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        await call.answer("No active conversation.", show_alert=True)
        return
    elapsed = time.time() - state.get("started_at", time.time())
    await call.answer(f"⏱️ {_fmt_duration(elapsed)} so far", show_alert=True)


# ── Ratings / favourites / reconnect ────────────────────────────────────────

@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    _, conv_id_s, score_s = call.data.split(":")
    conv = await session.get(Conversation, int(conv_id_s))
    if conv is None or user.id not in (conv.user_a_id, conv.user_b_id):
        await call.answer("Conversation not found.", show_alert=True)
        return
    partner_id = conv.user_b_id if user.id == conv.user_a_id else conv.user_a_id
    existing = (
        await session.execute(
            select(Rating).where(Rating.conversation_id == conv.id, Rating.rater_id == user.id)
        )
    ).scalar_one_or_none()
    if existing:
        await call.answer("Already rated. 🙂")
        return
    score = int(score_s)
    session.add(
        Rating(conversation_id=conv.id, rater_id=user.id, rated_id=partner_id, score=score)
    )
    if partner_id:
        if score == 5:
            delta = int(await runtime_settings.get_setting(session, "reputation.five_star", 3))
            await moderation.add_reputation(session, partner_id, delta, "five_star_rating")
        elif score == 1:
            delta = int(await runtime_settings.get_setting(session, "reputation.low_star", -2))
            await moderation.add_reputation(session, partner_id, delta, "one_star_rating")
    await call.answer(f"Thanks — {score}⭐ recorded!")

    if score >= 4 and not conv.is_ai and partner_id:
        await _offer_after_great_chat(call, session, user, conv, score)


async def _offer_after_great_chat(
    call: CallbackQuery, session: AsyncSession, user: User, conv: Conversation, score: int
) -> None:
    """A high rating is the highest-trust moment there is — use it once."""
    category = await _category_of(session, conv)
    slug = category.slug if category else None
    category_name = category.name if category else "a conversation"

    # 5★ and still anonymous → offer the exchange while the feeling is fresh.
    if score == 5 and not conv.identity_revealed:
        marker = f"{POST_REVEAL_KEY}{conv.id}:{user.id}"
        if await get_redis().set(marker, "1", nx=True, ex=POST_REVEAL_TTL):
            try:
                await call.message.answer(
                    "🤝 That sounded like a great conversation. Want to swap Telegram "
                    "usernames so you can talk again outside the bot? "
                    "<i>Only happens if they agree too.</i>",
                    reply_markup=keyboards.post_reveal_keyboard(conv.id),
                )
            except Exception:
                pass

    # A forwardable line about a good match — how this bot actually spreads.
    if not await get_redis().set(
        f"{SHARE_CARD_KEY}{user.id}", "1", nx=True, ex=SHARE_CARD_TTL
    ):
        return
    # Prefer the referral invite: same moment, but the link is attributed and
    # both sides get Premium days. Generic card only when referrals are off.
    try:
        if await _send_postchat_invite(session, call.message.answer, user):
            return
    except Exception:
        return
    invite = (
        f"Anonymous {category_name} chats with people who want the same thing right now. "
        "Nothing is stored or read."
    )
    share = await _share_link(slug, invite)
    if share is None:
        return
    try:
        await call.message.answer(
            f"🎉 <b>{score}★ {category_name} match!</b>\n"
            "Know someone who'd like this? One tap and they land straight in the "
            "same queue — which also means faster matches for you.\n"
            "<i>Worth mentioning to them: chats aren't stored, and AI only ever reads "
            "one if it's reported.</i>",
            reply_markup=keyboards.share_keyboard(share),
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("fav:"))
async def cb_favourite(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    if not await runtime_settings.flag_enabled(session, "favourites"):
        await call.answer("Favourites are disabled.", show_alert=True)
        return
    conv = await session.get(Conversation, int(call.data.split(":", 1)[1]))
    if conv is None or conv.is_ai or user.id not in (conv.user_a_id, conv.user_b_id):
        await call.answer("Conversation not found.", show_alert=True)
        return
    partner_id = conv.user_b_id if user.id == conv.user_a_id else conv.user_a_id
    partner_profile = await session.get(Profile, partner_id)
    existing = (
        await session.execute(
            select(Favourite).where(
                Favourite.user_id == user.id, Favourite.partner_id == partner_id
            )
        )
    ).scalar_one_or_none()
    if existing:
        await call.answer("⭐ Already in your favourites.")
        return
    session.add(
        Favourite(
            user_id=user.id,
            partner_id=partner_id,
            partner_alias=partner_profile.display_name if partner_profile else "Anonymous",
        )
    )
    await call.answer("⭐ Added to favourites!")

    # Mutual? Then it stops being a private bookmark and becomes a connection
    # both sides can act on — which is the whole point of favourites.
    reverse = (
        await session.execute(
            select(Favourite).where(
                Favourite.user_id == partner_id, Favourite.partner_id == user.id
            )
        )
    ).scalar_one_or_none()
    if reverse is None:
        return
    my_profile = await session.get(Profile, user.id)
    partner = await session.get(User, partner_id)
    my_name = my_profile.display_name if my_profile else "Anonymous"
    partner_name = partner_profile.display_name if partner_profile else "Anonymous"
    await notifications.send(
        call.bot, session, user, "favourite_mutual", name=partner_name
    )
    if partner:
        await notifications.send(
            call.bot, session, partner, "favourite_mutual", name=reverse.partner_alias or my_name
        )


@router.message(Command("favourites"))
async def cmd_favourites(message: Message, session: AsyncSession, user: User) -> None:
    if not await runtime_settings.flag_enabled(session, "favourites"):
        await message.answer("Favourites are currently disabled.")
        return
    rows = (
        await session.execute(
            select(Favourite.partner_id, Favourite.partner_alias)
            .where(Favourite.user_id == user.id)
            .order_by(Favourite.created_at.desc())
            .limit(10)
        )
    ).all()
    if not rows:
        await message.answer(
            "You haven't favourited anyone yet. After a good conversation, tap "
            "<b>⭐ Favourite partner</b> — then you can invite them back any time."
        )
        return
    entries = [(pid, alias or "Anonymous") for pid, alias in rows]
    await message.answer(
        "⭐ <b>Your favourite partners</b>\n"
        "Invite one to chat — they'll get a request and you connect if they accept.",
        reply_markup=keyboards.favourites_keyboard(entries),
    )


@router.callback_query(F.data.startswith("favchat:"))
async def cb_favourite_chat(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    partner_id = int(call.data.split(":", 1)[1])
    favourite = (
        await session.execute(
            select(Favourite).where(
                Favourite.user_id == user.id, Favourite.partner_id == partner_id
            )
        )
    ).scalar_one_or_none()
    if favourite is None:
        await call.answer("That partner is no longer in your favourites.", show_alert=True)
        return
    if await chat_service.get_active(user.id):
        await call.answer("You're already chatting — /end first.", show_alert=True)
        return
    if partner_id in await moderation.blocked_ids(session, user.id):
        await call.answer("You can't reconnect with this partner.", show_alert=True)
        return

    # Reuse the pair's most recent conversation so the reconnect flow keeps its
    # category (and so ReconnectRequest's uniqueness still means something).
    conv = (
        await session.execute(
            select(Conversation)
            .where(
                Conversation.is_ai.is_(False),
                ((Conversation.user_a_id == user.id) & (Conversation.user_b_id == partner_id))
                | ((Conversation.user_a_id == partner_id) & (Conversation.user_b_id == user.id)),
            )
            .order_by(Conversation.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if conv is None:
        await call.answer("No shared conversation to reconnect from.", show_alert=True)
        return
    await _request_reconnect(call, session, user, partner_id, conv.id)


async def _request_reconnect(
    call: CallbackQuery, session: AsyncSession, user: User, partner_id: int, conv_id: int
) -> None:
    """Create (or report) a reconnect request and ping the other side once."""
    existing = (
        await session.execute(
            select(ReconnectRequest).where(
                ReconnectRequest.requester_id == user.id,
                ReconnectRequest.target_id == partner_id,
                ReconnectRequest.conversation_id == conv_id,
            )
        )
    ).scalars().first()
    if existing:
        await call.answer(
            {
                ReconnectStatus.PENDING: "Request already sent — waiting for their answer.",
                ReconnectStatus.ACCEPTED: "You already reconnected with this partner.",
                ReconnectStatus.DECLINED: "They declined this reconnect request.",
            }.get(existing.status, "Request already sent."),
            show_alert=True,
        )
        return
    request = ReconnectRequest(
        requester_id=user.id, target_id=partner_id, conversation_id=conv_id
    )
    session.add(request)
    await session.flush()
    partner = await session.get(User, partner_id)
    my_profile = await session.get(Profile, user.id)
    alias = my_profile.display_name if my_profile else "A previous partner"
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    try:
        await call.bot.send_message(
            partner.tg_id,
            f"🔁 <b>{html_escape(alias)}</b> (a previous partner) would like to reconnect. "
            "Both sides must agree.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="✅ Reconnect", callback_data=f"rc:{request.id}:yes"),
                        InlineKeyboardButton(text="❌ No thanks", callback_data=f"rc:{request.id}:no"),
                    ]
                ]
            ),
        )
        await call.answer("Reconnect request sent!")
    except Exception:
        await call.answer("Couldn't reach that partner right now.", show_alert=True)


@router.callback_query(F.data.startswith("reconnect:"))
async def cb_reconnect(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    conv = await session.get(Conversation, int(call.data.split(":", 1)[1]))
    if conv is None or conv.is_ai or user.id not in (conv.user_a_id, conv.user_b_id):
        await call.answer("Conversation not found.", show_alert=True)
        return
    partner_id = conv.user_b_id if user.id == conv.user_a_id else conv.user_a_id
    if partner_id in await moderation.blocked_ids(session, user.id):
        await call.answer("You can't reconnect with this partner.", show_alert=True)
        return
    # One request per conversation — repeat taps must not ping the partner again.
    await _request_reconnect(call, session, user, partner_id, conv.id)


# ── Post-conversation identity exchange ─────────────────────────────────────

@router.callback_query(F.data.startswith("pr:"))
async def cb_post_reveal(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    conv = await session.get(Conversation, int(call.data.split(":", 1)[1]))
    if conv is None or conv.is_ai or user.id not in (conv.user_a_id, conv.user_b_id):
        await call.answer("Conversation not found.", show_alert=True)
        return
    if conv.identity_revealed:
        await call.answer("You've already exchanged usernames.", show_alert=True)
        return
    partner_id = conv.user_b_id if user.id == conv.user_a_id else conv.user_a_id
    partner = await session.get(User, partner_id) if partner_id else None
    if partner is None:
        await call.answer("That partner is unavailable.", show_alert=True)
        return
    await get_redis().set(
        f"{POST_REVEAL_KEY}ask:{conv.id}:{user.id}", "1", ex=POST_REVEAL_TTL
    )
    try:
        await call.bot.send_message(
            partner.tg_id,
            "🤝 Your recent partner would like to <b>exchange Telegram usernames</b> "
            "so you can keep talking. Only happens if you agree.",
            reply_markup=keyboards.post_reveal_answer_keyboard(conv.id),
        )
    except Exception:
        await call.answer("Couldn't reach them right now.", show_alert=True)
        return
    await call.answer("Asked! We'll let you know.")
    with contextlib.suppress(Exception):  # the button has done its job either way
        await call.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("pra:"))
async def cb_post_reveal_answer(
    call: CallbackQuery, session: AsyncSession, user: User
) -> None:
    _, conv_id_s, answer = call.data.split(":")
    conv = await session.get(Conversation, int(conv_id_s))
    await call.answer()
    if conv is None or user.id not in (conv.user_a_id, conv.user_b_id):
        await call.message.edit_text("That request is no longer valid.")
        return
    partner_id = conv.user_b_id if user.id == conv.user_a_id else conv.user_a_id
    if answer == "no":
        await call.message.edit_text("👍 Staying anonymous — that's always okay.")
        return
    asked = await get_redis().get(f"{POST_REVEAL_KEY}ask:{conv.id}:{partner_id}")
    if not asked:
        await call.message.edit_text("That request expired.")
        return
    partner = await session.get(User, partner_id) if partner_id else None
    conv.identity_revealed = True
    await call.message.edit_text(
        f"🤝 Identities exchanged! Your partner is {_username_label(partner)}"
    )
    if partner:
        try:
            await call.bot.send_message(
                partner.tg_id,
                f"🤝 They said yes! Identities exchanged — your partner is {_username_label(user)}",
            )
        except Exception:
            pass


@router.callback_query(F.data.startswith("rc:"))
async def cb_reconnect_answer(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    _, req_id_s, answer = call.data.split(":")
    request = await session.get(ReconnectRequest, int(req_id_s))
    await call.answer()
    if request is None or request.target_id != user.id or request.status != ReconnectStatus.PENDING:
        await call.message.edit_text("That request is no longer valid.")
        return
    if answer == "no":
        request.status = ReconnectStatus.DECLINED
        await call.message.edit_text("Declined — no worries.")
        return
    request.status = ReconnectStatus.ACCEPTED
    requester = await session.get(User, request.requester_id)
    # Both must be free right now.
    if await chat_service.get_active(user.id) or await chat_service.get_active(requester.id):
        await call.message.edit_text(
            "One of you is currently busy — try reconnecting later from history."
        )
        return
    me_profile = await session.get(Profile, user.id)
    req_profile = await session.get(Profile, requester.id)
    a = await pairing.build_candidate(session, requester, req_profile)
    b = await pairing.build_candidate(session, user, me_profile)
    conv = await session.get(Conversation, request.conversation_id) if request.conversation_id else None
    slug = "daily-conversation"
    if conv and conv.category_id:
        from app.db.models import Category

        category = await session.get(Category, conv.category_id)
        if category:
            slug = category.slug
    await call.message.edit_text("🔁 Reconnecting you now…")
    await pairing.connect_pair(session, call.bot, a, b, slug, 100.0, ["You chose each other again"])
    for uid in (user.id, requester.id):
        await gamification.award_badge(session, uid, "comeback")


# ── The relay itself (keep these handlers LAST in this router) ──────────────

@router.message(F.voice)
async def relay_voice(
    message: Message, session: AsyncSession, user: User, profile: Profile
) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        return
    if state.get("is_ai"):
        await message.answer("🤖 The AI companion can only read text for now.")
        return
    if not await runtime_settings.flag_enabled(session, "voice_messages"):
        await message.answer("Voice messages are currently disabled.")
        return
    flood = int(await runtime_settings.get_setting(session, "safety.rate_limit_msgs_per_10s", 15))
    if not await rate_limit.allow(f"relay:{user.id}", flood, 10):
        await message.answer("🐢 Slow down a little, please.")
        return
    sender = html_escape(profile.display_name or "Partner")
    try:
        await message.bot.send_voice(
            state["partner_tg_id"], message.voice.file_id,
            caption=f"🎙 from <b>{sender}</b>",
        )
    except Exception:
        await message.answer("Couldn't deliver that voice message.")
        return
    await chat_service.buffer_message(state["conversation_id"], user.id, "voice", None)
    await chat_service.bump_message_count(session, state["conversation_id"], user.id)
    await chat_service.touch_activity(state["conversation_id"])
    await chat_service.mark_spoke(state["conversation_id"], user.id)


async def _ai_turn(
    message: Message, session: AsyncSession, user: User, state: dict, text: str
) -> None:
    """One turn with the AI practice partner, paced so it reads like a person.

    No per-message robot prefix: it was disclosed once when the partner joined,
    and stamping every line made the whole thing feel like a consolation prize.
    """
    slug = state.get("category", "")
    category_name = state.get("category_name", "conversation")
    config = await companion.resolve_config(session, slug)
    await session.commit()   # never hold a DB connection across the AI call

    await message.bot.send_chat_action(message.chat.id, "typing")
    started = time.monotonic()
    result = await companion.reply(
        state["conversation_id"], category_name, text, config=config
    )
    await chat_service.buffer_message(state["conversation_id"], None, "text", result.text)

    name = html_escape(state.get("partner_name") or config.name)
    for index, chunk in enumerate(_split_reply(result.text)):
        if index:
            await message.bot.send_chat_action(message.chat.id, "typing")
        await _type_pause(chunk, started if index == 0 else time.monotonic())
        await message.answer(f"💬 <b>{name}:</b> {html_escape(chunk)}")

    if result.finished:
        await _finish_ai_session(message, session, user, state, config.name)


def _split_reply(text: str, limit: int = 2) -> list[str]:
    """Real people send two short messages, not one wall of text."""
    parts = [p.strip() for p in (text or "").split("\n\n") if p.strip()]
    if len(parts) <= 1:
        return [text or ""]
    if len(parts) > limit:  # keep the tail together rather than spamming
        parts = [*parts[: limit - 1], "\n\n".join(parts[limit - 1 :])]
    return parts


async def _type_pause(chunk: str, since: float) -> None:
    """Hold the typing indicator for roughly as long as writing would take."""
    target = min(0.5 + len(chunk) / 55.0, 2.5)
    remaining = target - (time.monotonic() - since)
    if remaining > 0:
        await asyncio.sleep(remaining)


async def _finish_ai_session(
    message: Message, session: AsyncSession, user: User, state: dict, name: str
) -> None:
    """The session ran its course: close it and hand the user back to humans."""
    conv_id = state["conversation_id"]
    await chat_service.end_conversation(
        session, conv_id, ConversationEndReason.COMPLETED, bot=message.bot
    )
    await companion.clear_history(conv_id)
    queued = await queue_service.user_queue(user.id)
    await message.answer(
        f"— that's the end of your session with {html_escape(name)}. "
        + (
            "You're still in the queue for a human partner. 🔍"
            if queued
            else "Ready for a human partner?"
        ),
        reply_markup=None if queued else keyboards.main_menu(),
    )


async def deliver_text(
    bot,
    session: AsyncSession,
    *,
    state: dict,
    sender_id: int,
    sender_name: str,
    text: str,
) -> bool:
    """Buffer, count, touch, mark-spoke, then relay one line to a human partner.

    The single delivery primitive: anything that puts words in front of a
    partner goes through here, so a tapped icebreaker counts as having shown up
    (`mark_spoke`) exactly like a typed message does. Without that the ghost
    check would close the match as a no-show.

    Returns False when Telegram refused; callers word their own apology.
    """
    conversation_id = state["conversation_id"]
    await chat_service.buffer_message(conversation_id, sender_id, "text", text)
    await chat_service.bump_message_count(session, conversation_id, sender_id)
    await chat_service.touch_activity(conversation_id)
    await chat_service.mark_spoke(conversation_id, sender_id)
    try:
        await bot.send_chat_action(state["partner_tg_id"], "typing")
        await bot.send_message(
            state["partner_tg_id"],
            f"💬 <b>{html_escape(sender_name)}:</b> {html_escape(text)}",
        )
        await get_redis().set(f"{LAST_MSG_KEY}{state['partner_id']}", text, ex=3600)
        return True
    except Exception:
        return False


@router.message(F.text & ~F.text.startswith("/"))
async def relay_text(
    message: Message, session: AsyncSession, user: User, profile: Profile
) -> None:
    state = await chat_service.get_active(user.id)
    if not state:
        position = await queue_service.position(user.id)
        if position:
            await message.answer(
                f"⏳ Still searching — position {position[0]} of {position[1]}.",
                reply_markup=keyboards.searching_keyboard(),
            )
        else:
            await message.answer(
                "You're not in a conversation. Tap below to find a partner!",
                reply_markup=keyboards.main_menu(),
            )
        return

    text = message.text[:4000]

    # Blocked-words filter (admin-managed)
    blocked_words = await runtime_settings.get_setting(session, "safety.blocked_words", [])
    lowered = text.lower()
    if any(w and w.lower() in lowered for w in blocked_words):
        await message.answer("⚠️ That message contains blocked content and wasn't delivered.")
        return

    flood = int(await runtime_settings.get_setting(session, "safety.rate_limit_msgs_per_10s", 15))
    if not await rate_limit.allow(f"relay:{user.id}", flood, 10):
        await message.answer("🐢 Slow down a little, please.")
        return

    if state.get("is_ai"):
        await chat_service.buffer_message(state["conversation_id"], user.id, "text", text)
        await chat_service.bump_message_count(session, state["conversation_id"], user.id)
        await chat_service.touch_activity(state["conversation_id"])
        await chat_service.mark_spoke(state["conversation_id"], user.id)
        await _ai_turn(message, session, user, state, text)
        return

    delivered = await deliver_text(
        message.bot,
        session,
        state=state,
        sender_id=user.id,
        sender_name=profile.display_name or "Partner",
        text=text,
    )
    if not delivered:
        await message.answer(
            "⚠️ Your partner seems unreachable. Use /end to close this conversation."
        )
