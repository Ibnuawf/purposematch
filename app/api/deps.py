"""FastAPI dependencies: DB session, Mini App user auth, admin auth, audit."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import AuthError, decode_token
from app.db.models import AuditLog, User, UserRole
from app.db.session import get_session_factory


async def get_db() -> AsyncIterator[AsyncSession]:
    async with get_session_factory()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


DB = Annotated[AsyncSession, Depends(get_db)]


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    return authorization.split(" ", 1)[1]


async def current_user(
    session: DB, authorization: Annotated[str | None, Header()] = None
) -> User:
    token = _bearer(authorization)
    try:
        payload = decode_token(token, expected_kind="user")
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    user = await session.get(User, int(payload["sub"]))
    if user is None or user.is_deleted:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")
    if user.status == "banned":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Account banned")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


async def current_admin(
    session: DB, authorization: Annotated[str | None, Header()] = None
) -> dict:
    token = _bearer(authorization)
    try:
        payload = decode_token(token, expected_kind="admin")
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    return payload


Admin = Annotated[dict, Depends(current_admin)]


async def moderator_or_admin_user(session: DB, user: CurrentUser) -> User:
    if user.role not in (UserRole.ADMIN, UserRole.MODERATOR):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    return user


async def audit(
    session: AsyncSession,
    actor_label: str,
    action: str,
    target: str | None = None,
    data: dict | None = None,
    actor_id: int | None = None,
) -> None:
    session.add(
        AuditLog(
            actor_id=actor_id,
            actor_label=actor_label,
            action=action,
            target=target,
            data=data or {},
            created_at=datetime.now(UTC),
        )
    )
