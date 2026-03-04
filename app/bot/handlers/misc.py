"""Referral links, premium purchase (Telegram Stars), appeals hint."""

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, links
from app.bot.loader import get_bot_username
from app.core import runtime_settings
from app.db.models import User
from app.services import gamification, premium

log = logging.getLogger(__name__)
router = Router(name="misc")


async def invite_message(session: AsyncSession, user: User) -> tuple[str, object | None]:
    username = await get_bot_username()
    if not username:
        return "Couldn't build your invite link right now — try again shortly.", None
    link = links.referral_link(username, user.referral_code)
    stats = await gamification.referral_stats(session, user.id)
    mine = int(await runtime_settings.get_setting(session, "referral.reward_premium_days", 3))
    theirs = int(await runtime_settings.get_setting(session, "referral.referee_premium_days", 3))
    gift = (
        f"They get <b>{theirs} days of Premium</b> the moment they join, and you get "
        f"<b>{mine} days</b> once they've had their first chat.\n\n"
        if theirs > 0
        else f"Each friend who joins and completes a chat earns you <b>{mine} days of Premium</b>.\n\n"
    )
    text = (
        "🎁 <b>Invite friends, earn Premium</b>\n\n"
        f"{gift}"
        f"Your link:\n{link}\n\n"
        f"Invited so far: {stats['invited']} · Rewarded: {stats['rewarded']}"
    )
    share = links.share_url(
        link, "Anonymous chats with people who want the same thing right now."
    )
    return text, keyboards.share_keyboard(share, "📣 Share my invite link")


@router.message(Command("invite"))
async def cmd_invite(message: Message, session: AsyncSession, user: User) -> None:
    if not await runtime_settings.flag_enabled(session, "referrals"):
        await message.answer("The referral program is currently disabled.")
        return
    text, markup = await invite_message(session, user)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "menu:invite")
async def cb_invite(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    await call.answer()
    if not await runtime_settings.flag_enabled(session, "referrals"):
        await call.message.answer("The referral program is currently disabled.")
        return
    text, markup = await invite_message(session, user)
    await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.message(Command("premium"))
async def cmd_premium(message: Message, session: AsyncSession, user: User) -> None:
    await _show_premium(message, session, user)


@router.callback_query(F.data == "menu:premium")
async def cb_premium(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    await call.answer()
    await _show_premium(call.message, session, user)


async def premium_message(
    session: AsyncSession, user: User
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Plan buttons, or why there are none. Shared with the Mini App hand-off."""
    if not await runtime_settings.flag_enabled(session, "premium"):
        return "Premium is currently unavailable.", None
    sub = await premium.active_subscription(session, user.id)
    if sub:
        return f"💎 You're Premium until <b>{sub.expires_at:%Y-%m-%d}</b>. Thank you!", None
    plans = await premium.enabled_plans(session)
    if not plans:
        return "No plans available right now.", None
    rows = [
        [
            InlineKeyboardButton(
                text=f"💎 {p.name} — {p.price_stars}⭐ / {p.days}d",
                callback_data=f"buy:{p.id}",
            )
        ]
        for p in plans
    ]
    features = "\n".join(f"• {f}" for f in plans[0].features)
    return (
        f"💎 <b>PurposeMatch Premium</b>\n\n{features}\n\nPay with Telegram Stars:",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def _show_premium(message: Message, session: AsyncSession, user: User) -> None:
    text, markup = await premium_message(session, user)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(call: CallbackQuery, session: AsyncSession, user: User) -> None:
    plan_id = int(call.data.split(":", 1)[1])
    from app.db.models import PremiumPlan

    plan = await session.get(PremiumPlan, plan_id)
    if plan is None or not plan.enabled:
        await call.answer("Plan unavailable.", show_alert=True)
        return
    await call.answer()
    await call.bot.send_invoice(
        chat_id=call.message.chat.id,
        title=f"PurposeMatch {plan.name}",
        description=f"{plan.days} days of Premium: " + ", ".join(plan.features[:3]),
        payload=f"premium:{plan.id}",
        currency="XTR",  # Telegram Stars
        prices=[LabeledPrice(label=plan.name, amount=plan.price_stars)],
    )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_payment(message: Message, session: AsyncSession, user: User) -> None:
    payload = message.successful_payment.invoice_payload
    if not payload.startswith("premium:"):
        return
    plan_id = int(payload.split(":", 1)[1])
    sub = await premium.purchase(session, user.id, plan_id)
    if sub:
        await message.answer(
            f"💎 <b>Welcome to Premium!</b> Active until {sub.expires_at:%Y-%m-%d}.\n"
            "You now have unlimited matches and priority queue."
        )


@router.message(Command("appeal"))
async def cmd_appeal(message: Message) -> None:
    await message.answer(
        "🛡️ Appeals are read by a human. Open the app to see any restrictions on "
        "your account and write your appeal there.",
        reply_markup=keyboards.webapp_keyboard("settings", "🛡️ Open appeals"),
    )
