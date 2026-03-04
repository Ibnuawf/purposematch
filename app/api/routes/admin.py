"""Admin dashboard API. Everything an operator can change without touching code.

Auth: POST /admin/login (env-bootstrapped credentials) → admin JWT.
Every mutating action lands in the audit log.
"""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import func, or_, select

from app.api import schemas
from app.api.deps import DB, Admin, audit
from app.core import rate_limit, runtime_settings
from app.core.security import issue_token, verify_admin_login
from app.db.models import (
    Appeal,
    AppealStatus,
    AuditLog,
    Category,
    Conversation,
    ConversationMessage,
    FeatureFlag,
    NotificationTemplate,
    PremiumPlan,
    Profile,
    Report,
    ReportStatus,
    Sanction,
    User,
    UserStatus,
)
from app.services import analytics, moderation
from app.services import premium as premium_service
from app.services import queue as queue_service
from app.services.ai.moderation import review_report

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"])


# ── Auth ────────────────────────────────────────────────────────────────────

@router.post("/login")
async def admin_login(body: schemas.AdminLoginIn) -> dict:
    if not await rate_limit.allow("admin:login", 10, 300):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts")
    if not verify_admin_login(body.username, body.password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad credentials")
    return {"token": issue_token(body.username, "admin")}


# ── Analytics ───────────────────────────────────────────────────────────────

@router.get("/analytics/overview")
async def overview(session: DB, admin: Admin) -> dict:
    return await analytics.platform_overview(session)


@router.get("/analytics/categories")
async def categories_analytics(session: DB, admin: Admin, days: int = 30) -> list[dict]:
    return await analytics.category_popularity(session, days=min(days, 365))


@router.get("/analytics/geography")
async def geography(session: DB, admin: Admin) -> list[dict]:
    return await analytics.geography(session)


@router.get("/queue")
async def queue_status(session: DB, admin: Admin) -> dict:
    return {"sizes": await queue_service.queue_sizes()}


# ── Users ───────────────────────────────────────────────────────────────────

def _user_out(user: User, profile: Profile | None) -> schemas.AdminUserOut:
    return schemas.AdminUserOut(
        id=user.id,
        tg_id=user.tg_id,
        tg_username=user.tg_username,
        display_name=profile.display_name if profile else "—",
        status=user.status,
        role=user.role,
        reputation=user.reputation,
        onboarded=user.onboarded,
        created_at=user.created_at,
        last_active_at=user.last_active_at,
        deleted=user.is_deleted,
    )


@router.get("/users", response_model=list[schemas.AdminUserOut])
async def search_users(
    session: DB, admin: Admin, q: str = "", status_filter: str = "", limit: int = 50, offset: int = 0
):
    stmt = select(User).order_by(User.created_at.desc()).limit(min(limit, 200)).offset(offset)
    if q:
        if q.isdigit():
            stmt = stmt.where(or_(User.tg_id == int(q), User.id == int(q)))
        else:
            stmt = stmt.where(User.tg_username.ilike(f"%{q}%"))
    if status_filter:
        stmt = stmt.where(User.status == status_filter)
    users = (await session.execute(stmt)).scalars().all()
    out = []
    for user in users:
        profile = await session.get(Profile, user.id)
        out.append(_user_out(user, profile))
    return out


@router.get("/users/{user_id}")
async def user_detail(user_id: int, session: DB, admin: Admin) -> dict:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    profile = await session.get(Profile, user_id)
    sanctions = (
        await session.execute(
            select(Sanction).where(Sanction.user_id == user_id).order_by(Sanction.created_at.desc())
        )
    ).scalars().all()
    reports_against = (
        await session.execute(select(func.count(Report.id)).where(Report.reported_id == user_id))
    ).scalar_one()
    stats = await analytics.user_stats(session, user_id)
    return {
        "user": _user_out(user, profile).model_dump(),
        "profile": {
            "country": profile.country if profile else None,
            "languages": profile.languages_spoken if profile else [],
            "interests": profile.interests if profile else [],
            "bio": profile.bio if profile else None,
        },
        "sanctions": [
            schemas.SanctionOut.model_validate(s, from_attributes=True).model_dump()
            for s in sanctions
        ],
        "reports_against": reports_against,
        "stats": stats,
        "is_premium": await premium_service.is_premium(session, user_id),
    }


@router.post("/users/{user_id}/sanction")
async def sanction_user(
    user_id: int, body: schemas.SanctionIn, session: DB, admin: Admin
) -> dict:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    sanction = await moderation.apply_sanction(
        session, user_id, body.type, body.reason, issued_by=None, days=body.days
    )
    await audit(session, admin["sub"], f"sanction.{body.type}", f"user:{user_id}",
                {"reason": body.reason, "days": body.days})
    return {"ok": True, "sanction_id": sanction.id}


@router.post("/users/{user_id}/lift/{sanction_id}")
async def lift(user_id: int, sanction_id: int, session: DB, admin: Admin) -> dict:
    sanction = await moderation.lift_sanction(session, sanction_id)
    if sanction is None or sanction.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sanction not found")
    await audit(session, admin["sub"], "sanction.lift", f"sanction:{sanction_id}")
    return {"ok": True}


@router.delete("/users/{user_id}")
async def soft_delete_user(user_id: int, session: DB, admin: Admin) -> dict:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    user.deleted_at = datetime.now(UTC)
    user.status = UserStatus.BANNED
    await audit(session, admin["sub"], "user.delete", f"user:{user_id}")
    return {"ok": True}


@router.post("/users/{user_id}/restore")
async def restore_user(user_id: int, session: DB, admin: Admin) -> dict:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    user.deleted_at = None
    user.status = UserStatus.ACTIVE
    await audit(session, admin["sub"], "user.restore", f"user:{user_id}")
    return {"ok": True}


@router.post("/users/{user_id}/premium")
async def grant_premium(
    user_id: int, body: schemas.GrantPremiumIn, session: DB, admin: Admin
) -> dict:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    sub = await premium_service.grant_days(session, user_id, body.days, source="admin")
    await audit(session, admin["sub"], "premium.grant", f"user:{user_id}", {"days": body.days})
    return {"ok": True, "expires_at": sub.expires_at.isoformat()}


# ── Reports & appeals ───────────────────────────────────────────────────────

@router.get("/reports")
async def list_reports(
    session: DB, admin: Admin, status_filter: str = "pending", limit: int = 50, offset: int = 0
) -> list[dict]:
    stmt = select(Report).order_by(Report.created_at.desc()).limit(min(limit, 200)).offset(offset)
    if status_filter:
        stmt = stmt.where(Report.status == status_filter)
    reports = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "reporter_id": r.reporter_id,
            "reported_id": r.reported_id,
            "conversation_id": r.conversation_id,
            "reason": r.reason,
            "details": r.details,
            "status": r.status,
            "ai_verdict": r.ai_verdict,
            "created_at": r.created_at.isoformat(),
        }
        for r in reports
    ]


@router.get("/reports/{report_id}")
async def report_detail(report_id: int, session: DB, admin: Admin) -> dict:
    report = await session.get(Report, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
    evidence = []
    if report.conversation_id:
        messages = (
            await session.execute(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == report.conversation_id)
                .order_by(ConversationMessage.id)
            )
        ).scalars().all()
        evidence = [
            {
                "sender_id": m.sender_id,
                "is_reported_user": m.sender_id == report.reported_id,
                "type": m.content_type,
                "text": m.content_text,
                "sent_at": m.sent_at.isoformat() if m.sent_at else None,
            }
            for m in messages
        ]
    return {
        "id": report.id,
        "reporter_id": report.reporter_id,
        "reported_id": report.reported_id,
        "reason": report.reason,
        "details": report.details,
        "status": report.status,
        "ai_verdict": report.ai_verdict,
        "evidence": evidence,
        "created_at": report.created_at.isoformat(),
    }


@router.post("/reports/{report_id}/ai-review")
async def trigger_ai_review(report_id: int, session: DB, admin: Admin) -> dict:
    verdict = await review_report(session, report_id)
    if verdict is None:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "AI review unavailable")
    return {"ok": True, "verdict": verdict}


@router.post("/reports/{report_id}/resolve")
async def resolve(
    report_id: int, body: schemas.ReportResolveIn, session: DB, admin: Admin
) -> dict:
    report = await moderation.resolve_report(
        session, report_id, upheld=body.upheld, resolver_id=None,
        note=body.note, sanction_type=body.sanction_type,
    )
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
    await audit(
        session, admin["sub"], "report.resolve", f"report:{report_id}",
        {"upheld": body.upheld, "sanction": body.sanction_type},
    )
    return {"ok": True, "status": report.status}


@router.get("/appeals")
async def list_appeals(session: DB, admin: Admin, status_filter: str = "pending") -> list[dict]:
    stmt = select(Appeal).order_by(Appeal.created_at.desc()).limit(100)
    if status_filter:
        stmt = stmt.where(Appeal.status == status_filter)
    appeals = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": a.id, "user_id": a.user_id, "sanction_id": a.sanction_id,
            "text": a.text, "status": a.status, "created_at": a.created_at.isoformat(),
        }
        for a in appeals
    ]


@router.post("/appeals/{appeal_id}/review")
async def review_appeal_route(appeal_id: int, accept: bool, session: DB, admin: Admin) -> dict:
    appeal = await moderation.review_appeal(session, appeal_id, accept=accept, reviewer_id=None)
    if appeal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appeal not found")
    await audit(session, admin["sub"], "appeal.review", f"appeal:{appeal_id}", {"accept": accept})
    return {"ok": True, "status": appeal.status}


# ── Categories ──────────────────────────────────────────────────────────────

@router.get("/categories", response_model=list[schemas.CategoryOut])
async def all_categories(session: DB, admin: Admin):
    stmt = select(Category).order_by(Category.sort_order)
    return [
        schemas.CategoryOut.model_validate(c, from_attributes=True)
        for c in (await session.execute(stmt)).scalars()
    ]


@router.post("/categories", response_model=schemas.CategoryOut)
async def create_category(body: schemas.CategoryIn, session: DB, admin: Admin):
    existing = (
        await session.execute(select(Category).where(Category.slug == body.slug))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, "Slug already exists")
    category = Category(**body.model_dump(), is_custom=True)
    session.add(category)
    await session.flush()
    await audit(session, admin["sub"], "category.create", f"category:{category.slug}")
    return schemas.CategoryOut.model_validate(category, from_attributes=True)


@router.patch("/categories/{category_id}", response_model=schemas.CategoryOut)
async def update_category(
    category_id: int, body: schemas.CategoryUpdateIn, session: DB, admin: Admin
):
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(category, field, value)
    await session.flush()
    await audit(session, admin["sub"], "category.update", f"category:{category.slug}",
                body.model_dump(exclude_unset=True))
    return schemas.CategoryOut.model_validate(category, from_attributes=True)


# ── Feature flags / settings / templates ────────────────────────────────────

@router.get("/flags")
async def flags(session: DB, admin: Admin) -> list[dict]:
    rows = (await session.execute(select(FeatureFlag))).scalars().all()
    return [
        {"key": f.key, "enabled": f.enabled, "description": f.description} for f in rows
    ]


@router.put("/flags/{key}")
async def set_flag_route(key: str, body: schemas.FlagUpdateIn, session: DB, admin: Admin) -> dict:
    await runtime_settings.set_flag(session, key, body.enabled)
    await audit(session, admin["sub"], "flag.set", f"flag:{key}", {"enabled": body.enabled})
    return {"ok": True}


@router.get("/settings")
async def settings_list(session: DB, admin: Admin) -> list[dict]:
    from app.db.models import AppSetting

    rows = (await session.execute(select(AppSetting).order_by(AppSetting.key))).scalars().all()
    return [{"key": s.key, "value": s.value, "description": s.description} for s in rows]


@router.put("/settings/{key}")
async def set_setting_route(
    key: str, body: schemas.SettingUpdateIn, session: DB, admin: Admin
) -> dict:
    await runtime_settings.set_setting(session, key, body.value, body.description or "")
    await audit(session, admin["sub"], "setting.set", f"setting:{key}", {"value": body.value})
    return {"ok": True}


@router.get("/templates")
async def templates(session: DB, admin: Admin) -> list[dict]:
    rows = (await session.execute(select(NotificationTemplate))).scalars().all()
    return [{"key": t.key, "text": t.text, "enabled": t.enabled} for t in rows]


@router.put("/templates/{key}")
async def update_template(
    key: str, body: schemas.TemplateUpdateIn, session: DB, admin: Admin
) -> dict:
    template = await session.get(NotificationTemplate, key)
    if template is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Template not found")
    if body.text is not None:
        template.text = body.text
    if body.enabled is not None:
        template.enabled = body.enabled
    await audit(session, admin["sub"], "template.update", f"template:{key}")
    return {"ok": True}


# ── Premium plans ───────────────────────────────────────────────────────────

@router.get("/plans")
async def plans(session: DB, admin: Admin) -> list[dict]:
    rows = (await session.execute(select(PremiumPlan))).scalars().all()
    return [
        {
            "id": p.id, "name": p.name, "days": p.days,
            "price_stars": p.price_stars, "features": p.features, "enabled": p.enabled,
        }
        for p in rows
    ]


@router.post("/plans")
async def create_plan(body: schemas.PlanIn, session: DB, admin: Admin) -> dict:
    plan = PremiumPlan(**body.model_dump())
    session.add(plan)
    await session.flush()
    await audit(session, admin["sub"], "plan.create", f"plan:{plan.id}")
    return {"ok": True, "id": plan.id}


@router.patch("/plans/{plan_id}")
async def update_plan(plan_id: int, body: schemas.PlanIn, session: DB, admin: Admin) -> dict:
    plan = await session.get(PremiumPlan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")
    for field, value in body.model_dump().items():
        setattr(plan, field, value)
    await audit(session, admin["sub"], "plan.update", f"plan:{plan_id}")
    return {"ok": True}


# ── Audit log ───────────────────────────────────────────────────────────────

@router.get("/audit")
async def audit_log(session: DB, admin: Admin, limit: int = 100) -> list[dict]:
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(min(limit, 500))
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": a.id, "actor": a.actor_label, "action": a.action,
            "target": a.target, "data": a.data, "at": a.created_at.isoformat(),
        }
        for a in rows
    ]
