"""Reading back your own appeals.

Filing already worked; what was missing was any way for a user to see what
happened to their appeal — and a truthful answer when they file twice.
"""

import pytest

from app.api import schemas
from app.api.routes import miniapp
from app.db.models import SanctionType
from app.services import moderation


async def sanctioned(db, make_user):
    user = await make_user()
    sanction = await moderation.apply_sanction(
        db, user.id, SanctionType.WARNING, "test", None
    )
    return user, sanction


class TestReading:
    @pytest.mark.asyncio
    async def test_appeals_are_scoped_to_the_requesting_user(self, db, make_user):
        mine, my_sanction = await sanctioned(db, make_user)
        theirs, their_sanction = await sanctioned(db, make_user)
        await moderation.file_appeal(db, mine.id, my_sanction.id, "mine, please review")
        await moderation.file_appeal(db, theirs.id, their_sanction.id, "theirs, unrelated")

        rows = await miniapp.my_appeals(db, mine)
        assert [r.text for r in rows] == ["mine, please review"]

    @pytest.mark.asyncio
    async def test_an_appeal_never_exposes_the_reviewing_moderator(self, db, make_user):
        user, sanction = await sanctioned(db, make_user)
        moderator = await make_user()
        appeal = await moderation.file_appeal(db, user.id, sanction.id, "please reconsider")
        await moderation.review_appeal(db, appeal.id, accept=False, reviewer_id=moderator.id)

        [row] = await miniapp.my_appeals(db, user)
        assert row.status == "rejected"
        assert not hasattr(row, "reviewed_by")


class TestFiling:
    @pytest.mark.asyncio
    async def test_a_first_appeal_reports_that_it_was_created(
        self, db, make_user, redis_client
    ):
        user, sanction = await sanctioned(db, make_user)
        result = await miniapp.file_appeal(
            schemas.AppealIn(sanction_id=sanction.id, text="my first appeal"), db, user
        )
        assert result["created"] is True

    @pytest.mark.asyncio
    async def test_a_second_appeal_says_so_instead_of_claiming_success(
        self, db, make_user, redis_client
    ):
        """The service returns the existing row; the route must not call that new."""
        user, sanction = await sanctioned(db, make_user)
        payload = schemas.AppealIn(sanction_id=sanction.id, text="please have another look")
        first = await miniapp.file_appeal(payload, db, user)
        second = await miniapp.file_appeal(payload, db, user)
        assert second["created"] is False
        assert second["appeal_id"] == first["appeal_id"]

    @pytest.mark.asyncio
    async def test_a_sixth_appeal_in_an_hour_is_rate_limited(
        self, db, make_user, redis_client
    ):
        from fastapi import HTTPException

        user, sanction = await sanctioned(db, make_user)
        payload = schemas.AppealIn(sanction_id=sanction.id, text="reconsider please")
        for _ in range(5):
            await miniapp.file_appeal(payload, db, user)
        with pytest.raises(HTTPException) as exc:
            await miniapp.file_appeal(payload, db, user)
        assert exc.value.status_code == 429
