"""Premium subscriptions (Telegram Stars purchases + admin/referral grants)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PremiumPlan, Subscription


async def active_subscription(session: AsyncSession, user_id: int) -> Subscription | None:
    now = datetime.now(UTC)
    stmt = (
        select(Subscription)
        .where(Subscription.user_id == user_id, Subscription.expires_at > now)
        .order_by(Subscription.expires_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def is_premium(session: AsyncSession, user_id: int) -> bool:
    return await active_subscription(session, user_id) is not None


async def grant_days(
    session: AsyncSession,
    user_id: int,
    days: int,
    *,
    plan_id: int | None = None,
    source: str = "admin",
) -> Subscription:
    """Extend an active subscription or start a new one."""
    now = datetime.now(UTC)
    current = await active_subscription(session, user_id)
    if current:
        current.expires_at = current.expires_at + timedelta(days=days)
        await session.flush()
        return current
    sub = Subscription(
        user_id=user_id,
        plan_id=plan_id,
        started_at=now,
        expires_at=now + timedelta(days=days),
        source=source,
    )
    session.add(sub)
    await session.flush()
    from app.services.gamification import award_badge

    await award_badge(session, user_id, "premium")
    return sub


async def purchase(session: AsyncSession, user_id: int, plan_id: int) -> Subscription | None:
    plan = await session.get(PremiumPlan, plan_id)
    if plan is None or not plan.enabled:
        return None
    return await grant_days(session, user_id, plan.days, plan_id=plan.id, source="purchase")


async def enabled_plans(session: AsyncSession) -> list[PremiumPlan]:
    return list(
        (
            await session.execute(
                select(PremiumPlan).where(PremiumPlan.enabled.is_(True)).order_by(PremiumPlan.days)
            )
        ).scalars()
    )


async def expiring_soon(session: AsyncSession, within_days: int = 3) -> list[Subscription]:
    now = datetime.now(UTC)
    stmt = select(Subscription).where(
        Subscription.expires_at > now,
        Subscription.expires_at <= now + timedelta(days=within_days),
        Subscription.expiry_notified.is_(False),
    )
    return list((await session.execute(stmt)).scalars())
