"""Seeing and undoing your own blocks.

Two things have to hold: the list never reveals anything about the blocked
person beyond what the blocker themselves did, and being able to unblock must
not turn the block penalty into a repeatable weapon.
"""

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.api.routes import miniapp
from app.db.models import Favourite, ReputationEvent
from app.services import moderation


@pytest_asyncio.fixture
async def pair(db, make_user):
    return await make_user(), await make_user()


class TestListing:
    @pytest.mark.asyncio
    async def test_only_the_blocks_you_created_are_listed(self, db, pair, redis_client):
        me, them = pair
        await moderation.block_user(db, me.id, them.id)
        assert len(await miniapp.my_blocks(db, me)) == 1

    @pytest.mark.asyncio
    async def test_it_never_reveals_who_blocked_you(self, db, pair, redis_client):
        """"3 people blocked you" is a hostility vector and a deanonymiser."""
        me, them = pair
        await moderation.block_user(db, them.id, me.id)
        assert await miniapp.my_blocks(db, me) == []

    @pytest.mark.asyncio
    async def test_a_stranger_is_labelled_by_date_not_by_name(self, db, pair, redis_client):
        me, them = pair
        them.display_name = "should-never-appear"
        await moderation.block_user(db, me.id, them.id)
        [row] = await miniapp.my_blocks(db, me)
        assert row.label.startswith("Blocked on")
        assert "should-never-appear" not in row.label

    @pytest.mark.asyncio
    async def test_a_favourite_keeps_the_alias_you_saved(self, db, pair, redis_client):
        """A snapshot the blocker already has — not a live profile read."""
        me, them = pair
        db.add(Favourite(user_id=me.id, partner_id=them.id, partner_alias="Chess friend"))
        await db.flush()
        await moderation.block_user(db, me.id, them.id)
        [row] = await miniapp.my_blocks(db, me)
        assert row.label == "Chess friend"


class TestUnblocking:
    @pytest.mark.asyncio
    async def test_unblocking_lets_the_pair_match_again(self, db, pair, redis_client):
        me, them = pair
        await moderation.block_user(db, me.id, them.id)
        [row] = await miniapp.my_blocks(db, me)
        await miniapp.delete_block(row.id, db, me)
        assert await moderation.blocked_ids(db, me.id) == []

    @pytest.mark.asyncio
    async def test_unblocking_someone_elses_block_is_a_not_found(
        self, db, pair, make_user, redis_client
    ):
        me, them = pair
        outsider = await make_user()
        await moderation.block_user(db, me.id, them.id)
        [row] = await miniapp.my_blocks(db, me)
        with pytest.raises(HTTPException) as exc:
            await miniapp.delete_block(row.id, db, outsider)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_re_blocking_does_not_apply_a_second_reputation_penalty(self, db, pair):
        """Otherwise block → unblock → block grinds anyone down to zero."""
        me, them = pair
        await moderation.block_user(db, me.id, them.id)
        after_first = them.reputation

        [row] = await miniapp.my_blocks(db, me)
        await moderation.unblock(db, me.id, row.id)
        await moderation.block_user(db, me.id, them.id)

        assert them.reputation == after_first
        charges = (
            await db.execute(
                select(ReputationEvent).where(ReputationEvent.reason == "blocked_by_user")
            )
        ).scalars().all()
        assert len(charges) == 1
