"""Badges + referral rewards."""

import logging
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings
from app.db.models import (
    Badge,
    Conversation,
    Rating,
    Referral,
    UserBadge,
)

log = logging.getLogger(__name__)


async def award_badge(session: AsyncSession, user_id: int, slug: str) -> Badge | None:
    """Idempotent. Returns the Badge only when newly awarded."""
    badge = (
        await session.execute(select(Badge).where(Badge.slug == slug))
    ).scalar_one_or_none()
    if badge is None:
        return None
    already = (
        await session.execute(
            select(UserBadge).where(UserBadge.user_id == user_id, UserBadge.badge_id == badge.id)
        )
    ).scalar_one_or_none()
    if already:
        return None
    session.add(UserBadge(user_id=user_id, badge_id=badge.id))
    await session.flush()
    return badge


async def user_badges(session: AsyncSession, user_id: int) -> list[Badge]:
    stmt = (
        select(Badge)
        .join(UserBadge, UserBadge.badge_id == Badge.id)
        .where(UserBadge.user_id == user_id)
    )
    return list((await session.execute(stmt)).scalars())


async def check_conversation_badges(session: AsyncSession, user_id: int) -> list[Badge]:
    """Called after each completed conversation; returns newly awarded badges."""
    new: list[Badge] = []
    completed = (
        await session.execute(
            select(func.count(Conversation.id)).where(
                ((Conversation.user_a_id == user_id) | (Conversation.user_b_id == user_id)),
                Conversation.ended_at.isnot(None),
                Conversation.is_ai.is_(False),
            )
        )
    ).scalar_one()
    for count, slug in ((1, "first-chat"), (10, "ten-chats"), (50, "fifty-chats")):
        if completed >= count:
            badge = await award_badge(session, user_id, slug)
            if badge:
                new.append(badge)

    five_stars = (
        await session.execute(
            select(func.count(Rating.id)).where(Rating.rated_id == user_id, Rating.score == 5)
        )
    ).scalar_one()
    if five_stars >= 10:
        badge = await award_badge(session, user_id, "helpful")
        if badge:
            new.append(badge)
    return new


# ── Referrals ───────────────────────────────────────────────────────────────

async def maybe_grant_referral_reward(
    session: AsyncSession, referee_id: int
) -> tuple[int, int] | None:
    """After the referee completes a chat, reward the referrer once.

    Returns (referrer_id, premium_days) when a reward was granted.
    Anti-abuse: the reward requires the invitee to actually complete
    `referral.min_referee_chats` human conversations, one reward per referee.
    """
    referral = (
        await session.execute(
            select(Referral).where(
                Referral.referee_id == referee_id, Referral.reward_granted.is_(False)
            )
        )
    ).scalar_one_or_none()
    if referral is None:
        return None

    min_chats = int(
        await runtime_settings.get_setting(session, "referral.min_referee_chats", 1)
    )
    completed = (
        await session.execute(
            select(func.count(Conversation.id)).where(
                ((Conversation.user_a_id == referee_id) | (Conversation.user_b_id == referee_id)),
                Conversation.ended_at.isnot(None),
                Conversation.is_ai.is_(False),
            )
        )
    ).scalar_one()
    if completed < min_chats:
        return None

    referral.reward_granted = True
    days = int(await runtime_settings.get_setting(session, "referral.reward_premium_days", 3))
    from app.services import premium as premium_service  # local import avoids cycle

    await premium_service.grant_days(session, referral.referrer_id, days, source="referral")

    invited = (
        await session.execute(
            select(func.count(Referral.id)).where(
                Referral.referrer_id == referral.referrer_id, Referral.reward_granted.is_(True)
            )
        )
    ).scalar_one()
    if invited >= 5:
        await award_badge(session, referral.referrer_id, "ambassador")
    await session.flush()
    return referral.referrer_id, days


async def referral_stats(session: AsyncSession, user_id: int) -> dict:
    total = (
        await session.execute(
            select(func.count(Referral.id)).where(Referral.referrer_id == user_id)
        )
    ).scalar_one()
    rewarded = (
        await session.execute(
            select(func.count(Referral.id)).where(
                Referral.referrer_id == user_id, Referral.reward_granted.is_(True)
            )
        )
    ).scalar_one()
    return {"invited": total, "rewarded": rewarded, "joined_at": datetime.now(UTC).isoformat()}
