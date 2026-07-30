"""Mini App API — everything the Telegram WebApp needs.

Auth: POST /auth/telegram exchanges validated WebApp initData for a JWT.
"""

import logging

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import and_, or_, select

from app.api import schemas
from app.api.deps import DB, CurrentUser
from app.config import get_settings
from app.core import rate_limit, runtime_settings
from app.core.security import AuthError, issue_token, validate_init_data
from app.db.models import Appeal, Category, Conversation, Favourite, Profile, Sanction
from app.services import analytics, gamification, moderation
from app.services import chat as chat_service
from app.services import premium as premium_service
from app.services import users as user_service
from app.services.ai import suggestions

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["miniapp"])


# ── Auth ────────────────────────────────────────────────────────────────────

@router.post("/auth/telegram", response_model=schemas.TokenOut)
async def auth_telegram(
    body: schemas.TelegramAuthIn, session: DB, request: Request
) -> schemas.TokenOut:
    # Per-client, not global: a single shared bucket meant one busy user could
    # 429 everybody else.
    client_ip = request.client.host if request.client else "unknown"
    if not await rate_limit.allow(f"auth:webapp:{client_ip}", 30, 60):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Try again shortly")
    try:
        tg_user = validate_init_data(body.init_data, get_settings().bot_token)
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    if not tg_user.get("id"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "No user in initData")

    user, _ = await user_service.get_or_create(
        session,
        tg_id=int(tg_user["id"]),
        tg_username=tg_user.get("username"),
        language_code=tg_user.get("language_code"),
    )
    profile = await user_service.get_profile(session, user.id)
    return schemas.TokenOut(
        token=issue_token(str(user.id), "user"),
        user_id=user.id,
        display_name=profile.display_name if profile else "Anonymous",
        role=user.role,
    )


# ── Profile ─────────────────────────────────────────────────────────────────

async def _profile_out(session, user, profile: Profile) -> schemas.ProfileOut:
    badges = [
        {"slug": b.slug, "name": b.name, "icon": b.icon, "description": b.description}
        for b in await gamification.user_badges(session, user.id)
    ]
    return schemas.ProfileOut(
        display_name=profile.display_name,
        country=profile.country,
        city=profile.city,
        timezone=profile.timezone,
        languages_spoken=profile.languages_spoken or [],
        languages_learning=profile.languages_learning or [],
        age_range=profile.age_range,
        gender=profile.gender,
        gender_preference=profile.gender_preference,
        experience_level=profile.experience_level,
        interests=profile.interests or [],
        skills=profile.skills or [],
        goals=profile.goals or [],
        availability=profile.availability or {},
        bio=profile.bio,
        preferred_categories=profile.preferred_categories or [],
        settings=profile.settings or {},
        reputation=user.reputation,
        badges=badges,
        is_premium=await premium_service.is_premium(session, user.id),
        referral_code=user.referral_code,
    )


@router.get("/me", response_model=schemas.ProfileOut)
async def get_me(session: DB, user: CurrentUser) -> schemas.ProfileOut:
    profile = await user_service.get_profile(session, user.id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Profile missing")
    return await _profile_out(session, user, profile)


@router.put("/me", response_model=schemas.ProfileOut)
async def update_me(body: schemas.ProfileUpdateIn, session: DB, user: CurrentUser):
    profile = await user_service.get_profile(session, user.id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Profile missing")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(profile, field, value)
    await session.flush()
    return await _profile_out(session, user, profile)


@router.get("/me/profile-tips")
async def profile_tips(session: DB, user: CurrentUser) -> dict:
    profile = await user_service.get_profile(session, user.id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Profile missing")
    summary = {
        "interests": profile.interests,
        "skills": profile.skills,
        "goals": profile.goals,
        "languages": profile.languages_spoken,
        "availability": profile.availability,
        "bio_length": len(profile.bio or ""),
    }
    await session.commit()   # don't hold a DB connection across the AI call
    tips = await suggestions.profile_tips(summary)
    return {"tips": tips or "Add more interests and availability slots to get better matches!"}


# ── Categories ──────────────────────────────────────────────────────────────

@router.get("/categories", response_model=list[schemas.CategoryOut])
async def list_categories(session: DB, user: CurrentUser):
    stmt = (
        select(Category)
        .where(Category.enabled.is_(True), Category.archived.is_(False))
        .order_by(Category.sort_order)
    )
    return [
        schemas.CategoryOut.model_validate(c, from_attributes=True)
        for c in (await session.execute(stmt)).scalars()
    ]


# ── History & favourites ────────────────────────────────────────────────────

@router.get("/history", response_model=list[schemas.ConversationOut])
async def history(session: DB, user: CurrentUser, limit: int = 50):
    if not await runtime_settings.flag_enabled(session, "history"):
        return []
    conversations = await chat_service.user_history(session, user.id, limit=min(limit, 200))

    # Batch the lookups: a per-row session.get() here was ~400 queries per request.
    partner_ids = {
        (c.user_b_id if c.user_a_id == user.id else c.user_a_id)
        for c in conversations
        if not c.is_ai
    } - {None}
    category_ids = {c.category_id for c in conversations if c.category_id}

    names: dict[int, str] = {}
    if partner_ids:
        rows = await session.execute(
            select(Profile.user_id, Profile.display_name).where(Profile.user_id.in_(partner_ids))
        )
        names = {uid: name for uid, name in rows.all()}
    categories: dict[int, str] = {}
    if category_ids:
        rows = await session.execute(
            select(Category.id, Category.name).where(Category.id.in_(category_ids))
        )
        categories = {cid: name for cid, name in rows.all()}

    out = []
    for conv in conversations:
        partner_id = conv.user_b_id if conv.user_a_id == user.id else conv.user_a_id
        alias = "AI Companion" if conv.is_ai else names.get(partner_id, "Anonymous")
        category_name = categories.get(conv.category_id) if conv.category_id else None
        duration = (
            int((conv.ended_at - conv.started_at).total_seconds()) if conv.ended_at else None
        )
        out.append(
            schemas.ConversationOut(
                id=conv.id,
                partner_alias=alias,
                is_ai=conv.is_ai,
                category=category_name,
                compatibility_score=conv.compatibility_score,
                started_at=conv.started_at,
                ended_at=conv.ended_at,
                duration_seconds=duration,
                my_messages=conv.messages_a if conv.user_a_id == user.id else conv.messages_b,
            )
        )
    return out


@router.get("/history/export")
async def export_history(session: DB, user: CurrentUser) -> dict:
    if not await runtime_settings.flag_enabled(session, "export"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Export disabled")
    conversations = await chat_service.user_history(session, user.id, limit=1000)
    return {
        "exported_for_user": user.id,
        "conversations": [
            {
                "id": c.id,
                "is_ai": c.is_ai,
                "started_at": c.started_at.isoformat(),
                "ended_at": c.ended_at.isoformat() if c.ended_at else None,
                "my_messages": c.messages_a if c.user_a_id == user.id else c.messages_b,
                "compatibility_score": c.compatibility_score,
            }
            for c in conversations
        ],
    }


@router.get("/favourites", response_model=list[schemas.FavouriteOut])
async def favourites(session: DB, user: CurrentUser):
    stmt = select(Favourite).where(Favourite.user_id == user.id).order_by(Favourite.created_at.desc())
    return [
        schemas.FavouriteOut(id=f.id, partner_alias=f.partner_alias, created_at=f.created_at)
        for f in (await session.execute(stmt)).scalars()
    ]


@router.delete("/favourites/{fav_id}")
async def delete_favourite(fav_id: int, session: DB, user: CurrentUser) -> dict:
    fav = await session.get(Favourite, fav_id)
    if fav is None or fav.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    await session.delete(fav)
    return {"ok": True}


# ── Analytics / referrals / premium ─────────────────────────────────────────

@router.get("/analytics/me")
async def my_analytics(session: DB, user: CurrentUser) -> dict:
    if not await runtime_settings.flag_enabled(session, "analytics"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Analytics disabled")
    return await analytics.user_stats(session, user.id)


@router.get("/referrals")
async def my_referrals(session: DB, user: CurrentUser) -> dict:
    stats = await gamification.referral_stats(session, user.id)
    stats["code"] = user.referral_code
    # The Mini App cannot discover the bot's username on its own, so build the
    # invite link here rather than shipping a broken one.
    from app.bot import links
    from app.bot.loader import get_bot_username

    username = await get_bot_username()
    stats["link"] = (
        links.referral_link(username, user.referral_code) if username else None
    )
    return stats


@router.get("/premium")
async def premium_info(session: DB, user: CurrentUser) -> dict:
    sub = await premium_service.active_subscription(session, user.id)
    plans = await premium_service.enabled_plans(session)
    return {
        "active": sub is not None,
        "expires_at": sub.expires_at.isoformat() if sub else None,
        "plans": [
            {
                "id": p.id,
                "name": p.name,
                "days": p.days,
                "price_stars": p.price_stars,
                "features": p.features,
            }
            for p in plans
        ],
    }


# ── Safety: sanctions + appeals ─────────────────────────────────────────────

@router.get("/sanctions", response_model=list[schemas.SanctionOut])
async def my_sanctions(session: DB, user: CurrentUser):
    stmt = (
        select(Sanction).where(Sanction.user_id == user.id).order_by(Sanction.created_at.desc())
    )
    return [
        schemas.SanctionOut.model_validate(s, from_attributes=True)
        for s in (await session.execute(stmt)).scalars()
    ]


@router.get("/appeals", response_model=list[schemas.AppealOut])
async def my_appeals(session: DB, user: CurrentUser):
    stmt = select(Appeal).where(Appeal.user_id == user.id).order_by(Appeal.created_at.desc())
    return [
        schemas.AppealOut.model_validate(a, from_attributes=True)
        for a in (await session.execute(stmt)).scalars()
    ]


@router.post("/appeals")
async def file_appeal(body: schemas.AppealIn, session: DB, user: CurrentUser) -> dict:
    # Each appeal is up to 2000 stored characters, and a moderator reads it.
    if not await rate_limit.allow(f"appeal:{user.id}", 5, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many appeals — try later")
    # Ask before writing so "already pending" isn't reported as a fresh success.
    existing = await moderation.pending_appeal(session, user.id, body.sanction_id)
    appeal = await moderation.file_appeal(session, user.id, body.sanction_id, body.text)
    if appeal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sanction not found")
    return {
        "ok": True,
        "appeal_id": appeal.id,
        "status": appeal.status,
        "created": existing is None,
    }


# ── Safety: blocklist ───────────────────────────────────────────────────────

async def _last_shared_conversation(
    session, user_id: int, other_ids: list[int]
) -> dict[int, tuple]:
    """{other_id: (started_at, category_name)} for the most recent shared chat."""
    if not other_ids:
        return {}
    stmt = (
        select(Conversation)
        .where(
            Conversation.is_ai.is_(False),
            or_(
                and_(Conversation.user_a_id == user_id, Conversation.user_b_id.in_(other_ids)),
                and_(Conversation.user_b_id == user_id, Conversation.user_a_id.in_(other_ids)),
            ),
        )
        .order_by(Conversation.started_at.desc())
        .limit(500)
    )
    conversations = list((await session.execute(stmt)).scalars())
    category_ids = {c.category_id for c in conversations if c.category_id}
    categories: dict[int, str] = {}
    if category_ids:
        rows = await session.execute(
            select(Category.id, Category.name).where(Category.id.in_(category_ids))
        )
        categories = {cid: name for cid, name in rows.all()}
    out: dict[int, tuple] = {}
    for conv in conversations:  # newest first, so the first hit per peer wins
        other = conv.user_b_id if conv.user_a_id == user_id else conv.user_a_id
        if other in other_ids and other not in out:
            out[other] = (conv.started_at, categories.get(conv.category_id))
    return out


@router.get("/blocks", response_model=list[schemas.BlockOut])
async def my_blocks(session: DB, user: CurrentUser):
    """People this user blocked, described without naming them.

    There is no stored name for a blocked person, and we deliberately do not
    read their live profile: it is mutable, so the list would become a
    change-detector on someone the blocker has no relationship with.
    """
    blocks = await moderation.list_blocks(session, user.id)
    if not blocks:
        return []
    ids = [b.blocked_id for b in blocks]
    aliases = dict(
        (
            await session.execute(
                select(Favourite.partner_id, Favourite.partner_alias).where(
                    Favourite.user_id == user.id, Favourite.partner_id.in_(ids)
                )
            )
        ).all()
    )
    last = await _last_shared_conversation(session, user.id, ids)

    out = []
    for block in blocks:
        # A snapshot the blocker already saved themselves, when we have one.
        alias = aliases.get(block.blocked_id)
        label = alias or f"Blocked on {block.created_at:%d %b %Y}"
        context = None
        if block.blocked_id in last:
            started, category = last[block.blocked_id]
            context = f"{category} · " if category else ""
            context += f"chatted {started:%d %b %Y}"
        out.append(
            schemas.BlockOut(
                id=block.id,
                label=label,
                context=context,
                muted_only=block.muted_only,
                created_at=block.created_at,
            )
        )
    return out


@router.delete("/blocks/{block_id}")
async def delete_block(block_id: int, session: DB, user: CurrentUser) -> dict:
    if not await rate_limit.allow(f"unblock:{user.id}", 5, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many — try again later")
    # 404 rather than 403 on someone else's id: block ids are a global sequence,
    # so a 403 would confirm which ones exist.
    if not await moderation.unblock(session, user.id, block_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return {"ok": True}


# ── Hand-off to the bot ─────────────────────────────────────────────────────

@router.post("/handoff")
async def handoff(body: schemas.HandoffIn, session: DB, user: CurrentUser) -> dict:
    """Ask the bot to DM the caller the keyboard for `action`, then close.

    The Mini App is never a second front door: it does not run a parallel search
    or purchase UI, it hands the user back to the chat where the verbs live.
    """
    # This endpoint makes the bot message you, so an unbounded one is a
    # self-spam button. Burst guard plus an hourly ceiling.
    if not await rate_limit.allow(f"handoff:{user.id}", 1, 3):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "One moment…")
    if not await rate_limit.allow(f"handoff:hour:{user.id}", 20, 3600):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many — try again later")

    if body.action == "invite" and not await runtime_settings.flag_enabled(session, "referrals"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Referrals are disabled")
    if body.action == "premium" and not await runtime_settings.flag_enabled(session, "premium"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Premium is unavailable")

    # Lazy: importing the bot handlers pulls in aiogram and the dispatcher.
    from app.bot.handlers.match import categories_message
    from app.bot.handlers.misc import invite_message, premium_message
    from app.bot.loader import get_bot

    builders = {
        "match": categories_message,
        "premium": premium_message,
        "invite": invite_message,
    }
    text, markup = await builders[body.action](session, user)
    # Commit before the network round-trip so the DM can never describe state
    # that a later failure rolls back.
    await session.commit()

    try:
        await get_bot().send_message(
            user.tg_id, text, reply_markup=markup, disable_web_page_preview=True
        )
    except TelegramForbiddenError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Open the bot chat first, then try again"
        ) from exc
    except TelegramAPIError as exc:
        log.warning("handoff send failed for user %s", user.id, exc_info=True)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Couldn't reach Telegram — try again"
        ) from exc
    return {"ok": True}


@router.get("/flags")
async def public_flags(session: DB, user: CurrentUser) -> dict:
    """Feature switches the Mini App uses to hide disabled sections."""
    return await runtime_settings.all_flags(session)
