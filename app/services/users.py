import secrets
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Profile, Referral, User, UserRole, UserStatus


def _new_referral_code() -> str:
    return secrets.token_urlsafe(6)[:8]


async def get_by_tg_id(session: AsyncSession, tg_id: int) -> User | None:
    return (
        await session.execute(select(User).where(User.tg_id == tg_id))
    ).scalar_one_or_none()


async def get_or_create(
    session: AsyncSession,
    tg_id: int,
    tg_username: str | None = None,
    language_code: str | None = None,
    referral_code: str | None = None,
) -> tuple[User, bool]:
    """Upsert on every bot interaction. Returns (user, created)."""
    user = await get_by_tg_id(session, tg_id)
    if user:
        user.tg_username = tg_username or user.tg_username
        user.last_active_at = datetime.now(UTC)
        return user, False

    role = UserRole.ADMIN if tg_id in get_settings().admin_tg_id_list else UserRole.USER
    user = User(
        tg_id=tg_id,
        tg_username=tg_username,
        language_code=language_code,
        role=role,
        referral_code=_new_referral_code(),
        last_active_at=datetime.now(UTC),
    )
    session.add(user)
    await session.flush()
    session.add(Profile(user_id=user.id))
    await session.flush()

    if referral_code:
        referrer = (
            await session.execute(select(User).where(User.referral_code == referral_code))
        ).scalar_one_or_none()
        if referrer and referrer.id != user.id:
            session.add(Referral(referrer_id=referrer.id, referee_id=user.id))
    return user, True


async def get_profile(session: AsyncSession, user_id: int) -> Profile | None:
    return await session.get(Profile, user_id)


def is_actionable(user: User) -> bool:
    """Can this user match/chat right now?"""
    return user.status == UserStatus.ACTIVE and not user.is_deleted
