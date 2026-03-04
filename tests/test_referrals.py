"""Referral rewards: only after the invitee completes a real chat, only once."""

from datetime import UTC, datetime

from app.db.models import Conversation, Referral
from app.services import gamification


async def _completed_chat(db, user_id: int, partner_id: int, is_ai: bool = False):
    now = datetime.now(UTC)
    conv = Conversation(
        user_a_id=user_id, user_b_id=None if is_ai else partner_id,
        is_ai=is_ai, started_at=now, ended_at=now,
    )
    db.add(conv)
    await db.flush()
    return conv


class TestReferralRewards:
    async def test_no_reward_before_first_chat(self, db, make_user):
        referrer = await make_user()
        referee = await make_user()
        db.add(Referral(referrer_id=referrer.id, referee_id=referee.id))
        await db.flush()
        assert await gamification.maybe_grant_referral_reward(db, referee.id) is None

    async def test_reward_after_completed_human_chat(self, db, make_user):
        referrer = await make_user()
        referee = await make_user()
        other = await make_user()
        db.add(Referral(referrer_id=referrer.id, referee_id=referee.id))
        await db.flush()
        await _completed_chat(db, referee.id, other.id)
        result = await gamification.maybe_grant_referral_reward(db, referee.id)
        assert result is not None
        referrer_id, days = result
        assert referrer_id == referrer.id
        assert days > 0

    async def test_ai_chats_do_not_count(self, db, make_user):
        referrer = await make_user()
        referee = await make_user()
        db.add(Referral(referrer_id=referrer.id, referee_id=referee.id))
        await db.flush()
        await _completed_chat(db, referee.id, 0, is_ai=True)
        assert await gamification.maybe_grant_referral_reward(db, referee.id) is None

    async def test_reward_granted_only_once(self, db, make_user):
        referrer = await make_user()
        referee = await make_user()
        other = await make_user()
        db.add(Referral(referrer_id=referrer.id, referee_id=referee.id))
        await db.flush()
        await _completed_chat(db, referee.id, other.id)
        assert await gamification.maybe_grant_referral_reward(db, referee.id) is not None
        assert await gamification.maybe_grant_referral_reward(db, referee.id) is None


class TestBadges:
    async def test_first_chat_badge(self, db, make_user):
        from app.db.seed import seed

        await seed(db)
        user = await make_user()
        other = await make_user()
        await _completed_chat(db, user.id, other.id)
        new = await gamification.check_conversation_badges(db, user.id)
        assert any(b.slug == "first-chat" for b in new)
        # idempotent
        assert not await gamification.check_conversation_badges(db, user.id)
