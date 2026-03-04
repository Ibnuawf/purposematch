"""Safety pipeline: reports → evidence → (AI review) → sanctions → appeals.

Privacy rule enforced here: conversation content is only persisted and only
AI-reviewed AFTER a user files a report. Nothing is scanned proactively.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings
from app.db.models import (
    Appeal,
    AppealStatus,
    Block,
    Report,
    ReportStatus,
    ReputationEvent,
    Sanction,
    SanctionType,
    User,
    UserStatus,
)
from app.services import chat as chat_service

log = logging.getLogger(__name__)


# ── Reputation ──────────────────────────────────────────────────────────────

async def add_reputation(
    session: AsyncSession, user_id: int, delta: int, reason: str, ref: str | None = None
) -> None:
    user = await session.get(User, user_id)
    if user is None or delta == 0:
        return
    user.reputation = max(0, min(200, user.reputation + delta))
    session.add(ReputationEvent(user_id=user_id, delta=delta, reason=reason, ref=ref))
    await session.flush()


# ── Blocks & mutes ──────────────────────────────────────────────────────────

async def block_user(
    session: AsyncSession, blocker_id: int, blocked_id: int, muted_only: bool = False
) -> bool:
    existing = (
        await session.execute(
            select(Block).where(Block.blocker_id == blocker_id, Block.blocked_id == blocked_id)
        )
    ).scalar_one_or_none()
    if existing:
        existing.muted_only = muted_only
        return False
    session.add(Block(blocker_id=blocker_id, blocked_id=blocked_id, muted_only=muted_only))
    if not muted_only:
        # Once per pair, forever. Users can unblock, so "no row exists" is not a
        # safe guard on its own — block/unblock/block would re-apply the penalty
        # every cycle and let anyone grind a past partner down to zero.
        ref = f"block:{blocker_id}:{blocked_id}"
        charged = (
            await session.execute(
                select(func.count(ReputationEvent.id)).where(ReputationEvent.ref == ref)
            )
        ).scalar_one()
        if not charged:
            penalty = int(await runtime_settings.get_setting(session, "reputation.blocked", -3))
            await add_reputation(session, blocked_id, penalty, "blocked_by_user", ref)
    await session.flush()
    return True


async def list_blocks(session: AsyncSession, user_id: int) -> list[Block]:
    """Only the blocks this user created.

    Deliberately not `blocked_ids`, which unions both directions for matching.
    Telling someone how many people blocked them is a hostility vector and,
    combined with timing, deanonymising.
    """
    return list(
        (
            await session.execute(
                select(Block)
                .where(Block.blocker_id == user_id)
                .order_by(Block.created_at.desc())
                .limit(200)
            )
        ).scalars()
    )


async def unblock(session: AsyncSession, user_id: int, block_id: int) -> bool:
    block = await session.get(Block, block_id)
    if block is None or block.blocker_id != user_id:
        return False
    await session.delete(block)
    await session.flush()
    return True


async def blocked_ids(session: AsyncSession, user_id: int) -> list[int]:
    """Everyone this user blocked/muted + everyone who blocked them (both ways never match)."""
    outgoing = (
        await session.execute(select(Block.blocked_id).where(Block.blocker_id == user_id))
    ).scalars()
    incoming = (
        await session.execute(select(Block.blocker_id).where(Block.blocked_id == user_id))
    ).scalars()
    return list({*outgoing, *incoming})


# ── Reports ─────────────────────────────────────────────────────────────────

async def file_report(
    session: AsyncSession,
    reporter_id: int,
    reported_id: int,
    conversation_id: int | None,
    reason: str,
    details: str | None = None,
) -> Report:
    report = Report(
        reporter_id=reporter_id,
        reported_id=reported_id,
        conversation_id=conversation_id,
        reason=reason,
        details=details,
    )
    session.add(report)
    await session.flush()

    # Only now does chat content become evidence.
    if conversation_id:
        await chat_service.persist_evidence(session, conversation_id)

    # Mass-report protection: auto-suspend only on many DISTINCT reporters.
    threshold = int(
        await runtime_settings.get_setting(session, "safety.auto_suspend_report_count", 5)
    )
    distinct_reporters = (
        await session.execute(
            select(func.count(func.distinct(Report.reporter_id))).where(
                Report.reported_id == reported_id, Report.status == ReportStatus.PENDING
            )
        )
    ).scalar_one()
    if distinct_reporters >= threshold:
        await apply_sanction(
            session,
            reported_id,
            SanctionType.SUSPENSION,
            reason=f"Auto-suspended: {distinct_reporters} pending reports",
            issued_by=None,
        )
    return report


async def resolve_report(
    session: AsyncSession,
    report_id: int,
    *,
    upheld: bool,
    resolver_id: int | None,
    note: str | None = None,
    sanction_type: str | None = None,
) -> Report | None:
    report = await session.get(Report, report_id)
    if report is None:
        return None
    report.status = ReportStatus.RESOLVED if upheld else ReportStatus.REJECTED
    report.resolved_by = resolver_id
    report.resolution_note = note
    if upheld:
        delta = int(await runtime_settings.get_setting(session, "reputation.report_upheld", -20))
        await add_reputation(session, report.reported_id, delta, "report_upheld", f"report:{report.id}")
        if sanction_type:
            await apply_sanction(
                session, report.reported_id, sanction_type,
                reason=f"Report #{report.id}: {report.reason}", issued_by=resolver_id,
            )
    else:
        # False-report detection: repeated rejected reports cost the reporter.
        penalty = int(
            await runtime_settings.get_setting(session, "safety.false_report_penalty", 5)
        )
        rejected = (
            await session.execute(
                select(func.count(Report.id)).where(
                    Report.reporter_id == report.reporter_id,
                    Report.status == ReportStatus.REJECTED,
                )
            )
        ).scalar_one()
        if rejected >= 3:
            await add_reputation(
                session, report.reporter_id, -penalty, "false_reports", f"report:{report.id}"
            )
    await session.flush()
    return report


# ── Sanctions ───────────────────────────────────────────────────────────────

async def apply_sanction(
    session: AsyncSession,
    user_id: int,
    sanction_type: str,
    reason: str,
    issued_by: int | None,
    days: int | None = None,
) -> Sanction:
    user = await session.get(User, user_id)
    expires = None
    if sanction_type in (SanctionType.MUTE, SanctionType.SUSPENSION):
        default_days = int(await runtime_settings.get_setting(session, "safety.suspension_days", 7))
        expires = datetime.now(UTC) + timedelta(days=days or default_days)

    sanction = Sanction(
        user_id=user_id, type=sanction_type, reason=reason,
        issued_by=issued_by, expires_at=expires,
    )
    session.add(sanction)

    if user:
        if sanction_type == SanctionType.BAN:
            user.status = UserStatus.BANNED
        elif sanction_type == SanctionType.SUSPENSION:
            user.status = UserStatus.SUSPENDED
        elif sanction_type == SanctionType.WARNING:
            limit = int(await runtime_settings.get_setting(session, "safety.warning_limit", 3))
            warnings = (
                await session.execute(
                    select(func.count(Sanction.id)).where(
                        Sanction.user_id == user_id,
                        Sanction.type == SanctionType.WARNING,
                        Sanction.active.is_(True),
                    )
                )
            ).scalar_one()
            if warnings + 1 >= limit:
                await session.flush()
                return await apply_sanction(
                    session, user_id, SanctionType.SUSPENSION,
                    reason=f"Reached {limit} active warnings", issued_by=issued_by,
                )
    await session.flush()
    return sanction


async def lift_sanction(session: AsyncSession, sanction_id: int) -> Sanction | None:
    sanction = await session.get(Sanction, sanction_id)
    if sanction is None:
        return None
    sanction.active = False
    await _restore_status_if_clear(session, sanction.user_id)
    await session.flush()
    return sanction


async def expire_due_sanctions(session: AsyncSession) -> int:
    """Scheduler hook: deactivate elapsed sanctions and restore user status."""
    now = datetime.now(UTC)
    due = (
        await session.execute(
            select(Sanction).where(Sanction.active.is_(True), Sanction.expires_at <= now)
        )
    ).scalars().all()
    for sanction in due:
        sanction.active = False
        await _restore_status_if_clear(session, sanction.user_id)
    await session.flush()
    return len(due)


async def _restore_status_if_clear(session: AsyncSession, user_id: int) -> None:
    remaining = (
        await session.execute(
            select(func.count(Sanction.id)).where(
                Sanction.user_id == user_id,
                Sanction.active.is_(True),
                Sanction.type.in_([SanctionType.BAN, SanctionType.SUSPENSION]),
            )
        )
    ).scalar_one()
    if remaining == 0:
        user = await session.get(User, user_id)
        if user:
            user.status = UserStatus.ACTIVE


# ── Appeals ─────────────────────────────────────────────────────────────────

async def pending_appeal(
    session: AsyncSession, user_id: int, sanction_id: int
) -> Appeal | None:
    """An open appeal on this sanction, if the user already filed one.

    `file_appeal` silently returns the existing row rather than creating a
    duplicate, which leaves callers unable to tell "filed" from "already filed".
    Ask first so the user can be told the truth.
    """
    return (
        await session.execute(
            select(Appeal).where(
                Appeal.user_id == user_id,
                Appeal.sanction_id == sanction_id,
                Appeal.status == AppealStatus.PENDING,
            )
        )
    ).scalar_one_or_none()


async def file_appeal(
    session: AsyncSession, user_id: int, sanction_id: int, text: str
) -> Appeal | None:
    sanction = await session.get(Sanction, sanction_id)
    if sanction is None or sanction.user_id != user_id:
        return None
    existing = (
        await session.execute(
            select(Appeal).where(
                Appeal.sanction_id == sanction_id, Appeal.status == AppealStatus.PENDING
            )
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    appeal = Appeal(user_id=user_id, sanction_id=sanction_id, text=text)
    session.add(appeal)
    await session.flush()
    return appeal


async def review_appeal(
    session: AsyncSession, appeal_id: int, *, accept: bool, reviewer_id: int | None
) -> Appeal | None:
    appeal = await session.get(Appeal, appeal_id)
    if appeal is None:
        return None
    appeal.status = AppealStatus.ACCEPTED if accept else AppealStatus.REJECTED
    appeal.reviewed_by = reviewer_id
    if accept:
        await lift_sanction(session, appeal.sanction_id)
    await session.flush()
    return appeal
