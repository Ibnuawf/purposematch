"""Moderation pipeline: sanctions, escalation, report auto-actions, appeals."""

from sqlalchemy import select

from app.db.models import Report, Sanction, SanctionType, UserStatus
from app.services import moderation


class TestSanctions:
    async def test_ban_sets_status(self, db, make_user):
        user = await make_user()
        await moderation.apply_sanction(db, user.id, SanctionType.BAN, "test", None)
        assert user.status == UserStatus.BANNED

    async def test_warnings_escalate_to_suspension(self, db, make_user):
        user = await make_user()
        # default safety.warning_limit = 3
        await moderation.apply_sanction(db, user.id, SanctionType.WARNING, "w1", None)
        await moderation.apply_sanction(db, user.id, SanctionType.WARNING, "w2", None)
        await moderation.apply_sanction(db, user.id, SanctionType.WARNING, "w3", None)
        assert user.status == UserStatus.SUSPENDED
        types = [
            s.type for s in (await db.execute(select(Sanction))).scalars()
        ]
        assert SanctionType.SUSPENSION in types

    async def test_lift_restores_active(self, db, make_user):
        user = await make_user()
        sanction = await moderation.apply_sanction(
            db, user.id, SanctionType.SUSPENSION, "test", None
        )
        assert user.status == UserStatus.SUSPENDED
        await moderation.lift_sanction(db, sanction.id)
        assert user.status == UserStatus.ACTIVE


class TestReports:
    async def test_mass_reports_auto_suspend(self, db, make_user):
        target = await make_user()
        reporters = [await make_user() for _ in range(5)]
        for reporter in reporters:
            await moderation.file_report(db, reporter.id, target.id, None, "spam")
        assert target.status == UserStatus.SUSPENDED

    async def test_single_report_does_not_suspend(self, db, make_user):
        target = await make_user()
        reporter = await make_user()
        await moderation.file_report(db, reporter.id, target.id, None, "spam")
        assert target.status == UserStatus.ACTIVE

    async def test_upheld_report_costs_reputation(self, db, make_user):
        target = await make_user()
        reporter = await make_user()
        report = await moderation.file_report(db, reporter.id, target.id, None, "scam")
        before = target.reputation
        await moderation.resolve_report(db, report.id, upheld=True, resolver_id=None)
        assert target.reputation < before
        assert report.status == "resolved"

    async def test_rejected_report_status(self, db, make_user):
        target = await make_user()
        reporter = await make_user()
        report = await moderation.file_report(db, reporter.id, target.id, None, "other")
        await moderation.resolve_report(db, report.id, upheld=False, resolver_id=None)
        assert report.status == "rejected"


class TestBlocks:
    async def test_block_is_bidirectional_for_matching(self, db, make_user):
        a = await make_user()
        b = await make_user()
        await moderation.block_user(db, a.id, b.id)
        assert b.id in await moderation.blocked_ids(db, a.id)
        assert a.id in await moderation.blocked_ids(db, b.id)

    async def test_mute_applies_no_penalty(self, db, make_user):
        a = await make_user()
        b = await make_user()
        before = b.reputation
        await moderation.block_user(db, a.id, b.id, muted_only=True)
        assert b.reputation == before


class TestAppeals:
    async def test_accepted_appeal_lifts_sanction(self, db, make_user):
        user = await make_user()
        sanction = await moderation.apply_sanction(
            db, user.id, SanctionType.SUSPENSION, "test", None
        )
        appeal = await moderation.file_appeal(db, user.id, sanction.id, "please forgive me!")
        assert appeal is not None
        await moderation.review_appeal(db, appeal.id, accept=True, reviewer_id=None)
        assert user.status == UserStatus.ACTIVE

    async def test_cannot_appeal_others_sanction(self, db, make_user):
        a = await make_user()
        b = await make_user()
        sanction = await moderation.apply_sanction(db, a.id, SanctionType.BAN, "test", None)
        assert await moderation.file_appeal(db, b.id, sanction.id, "not even my sanction") is None
