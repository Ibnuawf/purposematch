"""Analytics for the admin dashboard and the user-facing Mini App."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_get_json, cache_set_json

from app.db.models import (
    Block,
    Category,
    Conversation,
    Rating,
    Referral,
    Report,
    Subscription,
    User,
)


def _now() -> datetime:
    return datetime.now(UTC)


async def platform_overview(session: AsyncSession) -> dict:
    now = _now()
    day_ago, week_ago, month_ago = now - timedelta(days=1), now - timedelta(days=7), now - timedelta(days=30)

    total_users = (await session.execute(select(func.count(User.id)))).scalar_one()
    dau = (
        await session.execute(select(func.count(User.id)).where(User.last_active_at >= day_ago))
    ).scalar_one()
    wau = (
        await session.execute(select(func.count(User.id)).where(User.last_active_at >= week_ago))
    ).scalar_one()
    mau = (
        await session.execute(select(func.count(User.id)).where(User.last_active_at >= month_ago))
    ).scalar_one()

    convs_week = (
        await session.execute(
            select(
                func.count(Conversation.id),
                func.sum(case((Conversation.is_ai.is_(True), 1), else_=0)),
            ).where(Conversation.started_at >= week_ago)
        )
    ).one()
    total_convs, ai_convs = convs_week[0] or 0, convs_week[1] or 0

    try:
        avg_len = (
            await session.execute(
                select(
                    func.avg(
                        func.extract("epoch", Conversation.ended_at)
                        - func.extract("epoch", Conversation.started_at)
                    )
                ).where(Conversation.ended_at.isnot(None), Conversation.started_at >= week_ago)
            )
        ).scalar()
    except Exception:
        # SQLite has no extract('epoch'); average in Python over the recent window.
        rows = (
            await session.execute(
                select(Conversation.started_at, Conversation.ended_at).where(
                    Conversation.ended_at.isnot(None), Conversation.started_at >= week_ago
                )
            )
        ).all()
        durations = [(e - s).total_seconds() for s, e in rows if e and s]
        avg_len = sum(durations) / len(durations) if durations else None

    pending_reports = (
        await session.execute(select(func.count(Report.id)).where(Report.status == "pending"))
    ).scalar_one()
    blocks_week = (
        await session.execute(select(func.count(Block.id)).where(Block.created_at >= week_ago))
    ).scalar_one()
    active_premium = (
        await session.execute(
            select(func.count(Subscription.id)).where(Subscription.expires_at > now)
        )
    ).scalar_one()
    referrals_week = (
        await session.execute(select(func.count(Referral.id)).where(Referral.created_at >= week_ago))
    ).scalar_one()

    human = total_convs - ai_convs
    return {
        "users": {"total": total_users, "dau": dau, "wau": wau, "mau": mau},
        "conversations_7d": {
            "total": total_convs,
            "human": human,
            "ai": ai_convs,
            "human_pct": round(human / total_convs * 100, 1) if total_convs else 0,
            "ai_pct": round(ai_convs / total_convs * 100, 1) if total_convs else 0,
            "avg_length_seconds": round(float(avg_len), 1) if avg_len else 0,
        },
        "safety": {"pending_reports": pending_reports, "blocks_7d": blocks_week},
        "premium": {"active_subscriptions": active_premium},
        "referrals_7d": referrals_week,
        "generated_at": now.isoformat(),
    }


async def category_popularity(session: AsyncSession, days: int = 30) -> list[dict]:
    since = _now() - timedelta(days=days)
    stmt = (
        select(Category.name, Category.icon, func.count(Conversation.id).label("count"))
        .join(Conversation, Conversation.category_id == Category.id)
        .where(Conversation.started_at >= since)
        .group_by(Category.id)
        .order_by(func.count(Conversation.id).desc())
        .limit(30)
    )
    return [
        {"name": name, "icon": icon, "conversations": count}
        for name, icon, count in (await session.execute(stmt)).all()
    ]


async def geography(session: AsyncSession) -> list[dict]:
    from app.db.models import Profile

    stmt = (
        select(Profile.country, func.count(Profile.user_id))
        .where(Profile.country.isnot(None))
        .group_by(Profile.country)
        .order_by(func.count(Profile.user_id).desc())
        .limit(25)
    )
    return [{"country": c, "users": n} for c, n in (await session.execute(stmt)).all()]


async def user_stats(session: AsyncSession, user_id: int) -> dict:
    """Four aggregates — cached briefly since the Mini App shows this on Home."""
    cache_key = f"stats:user:{user_id}"
    cached = await cache_get_json(cache_key)
    if cached is not None:
        return cached

    week_ago = _now() - timedelta(days=7)
    mine = (Conversation.user_a_id == user_id) | (Conversation.user_b_id == user_id)

    total = (await session.execute(select(func.count(Conversation.id)).where(mine))).scalar_one()
    this_week = (
        await session.execute(
            select(func.count(Conversation.id)).where(mine, Conversation.started_at >= week_ago)
        )
    ).scalar_one()
    total_messages = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (Conversation.user_a_id == user_id, Conversation.messages_a),
                            else_=Conversation.messages_b,
                        )
                    ),
                    0,
                )
            ).where(mine)
        )
    ).scalar_one()
    avg_rating = (
        await session.execute(select(func.avg(Rating.score)).where(Rating.rated_id == user_id))
    ).scalar()

    stats = {
        "conversations_total": total,
        "conversations_7d": this_week,
        "messages_sent": int(total_messages or 0),
        "avg_rating": round(float(avg_rating), 2) if avg_rating else None,
    }
    await cache_set_json(cache_key, stats, ttl=60)
    return stats
