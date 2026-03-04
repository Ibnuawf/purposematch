"""Restart reconciliation.

The bug this exists for: conversation 9 in production stayed open forever after a
restart, locking both users out of matching and getting them matched to each
other a second time. These tests reproduce that shape.
"""

import pytest
import pytest_asyncio

from app.db.models import Category, Conversation
from app.services import chat as chat_service
from app.services import conversation_backup
from app.services import queue as queue_service

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="chess-discussion", name="Chess Discussion", icon="♟️", sort_order=1)
    db.add(cat)
    await db.flush()
    return cat


async def live_pair(db, make_user, category):
    """Two users in a conversation, with the Redis state a real match leaves."""
    a, b = await make_user(), await make_user()
    conv = await chat_service.start_conversation(db, a.id, b.id, category.id)
    for me, partner in ((a, b), (b, a)):
        await chat_service.set_active(
            me.id,
            {
                "conversation_id": conv.id,
                "partner_id": partner.id,
                "partner_tg_id": partner.tg_id,
                "partner_name": "someone",
                "is_ai": False,
                "category": category.slug,
                "category_name": category.name,
            },
        )
    return a, b, conv


class TestReconcile:
    async def test_a_conversation_that_lost_its_state_is_closed(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id)  # what a restart does

        tally = await conversation_backup.reconcile(db, fake_bot)

        refreshed = await db.get(Conversation, conv.id)
        assert refreshed.ended_at is not None
        assert refreshed.end_reason == "restart"
        assert tally["closed"] == 1

    async def test_both_people_can_search_again(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """The whole point: an open row bars them from begin_search forever."""
        a, b, conv = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id)

        await conversation_backup.reconcile(db, fake_bot)

        assert await chat_service.get_active(a.id) is None
        assert await chat_service.get_active(b.id) is None
        assert await queue_service.user_queue(a.id) is None

    async def test_a_conversation_whose_state_survived_is_left_alone(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """On a deployment with real Redis there is nothing to reconcile."""
        a, b, conv = await live_pair(db, make_user, category)

        tally = await conversation_backup.reconcile(db, fake_bot)

        assert (await db.get(Conversation, conv.id)).ended_at is None
        assert tally == {"checked": 1, "live": 1, "closed": 0, "notified": 0}
        assert fake_bot.sent == []

    async def test_state_pointing_at_a_different_conversation_does_not_count(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """The stale row is exactly the one whose users moved on."""
        a, b, conv = await live_pair(db, make_user, category)
        for uid in (a.id, b.id):
            state = await chat_service.get_active(uid)
            state["conversation_id"] = conv.id + 999
            await chat_service.set_active(uid, state)

        await conversation_backup.reconcile(db, fake_bot)

        assert (await db.get(Conversation, conv.id)).ended_at is not None

    async def test_both_sides_are_told_and_given_a_way_back(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id)

        await conversation_backup.reconcile(db, fake_bot)

        assert fake_bot.texts_to(a.tg_id) and fake_bot.texts_to(b.tg_id)
        assert any("restart" in t.lower() for t in fake_bot.texts_to(a.tg_id))

    async def test_an_ancient_conversation_is_closed_but_nobody_is_pestered(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """Conversation 9 was days old. Nobody wants that notification."""
        from datetime import UTC, datetime, timedelta

        a, b, conv = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id)
        conv.started_at = datetime.now(UTC) - timedelta(days=3)
        await db.flush()

        tally = await conversation_backup.reconcile(db, fake_bot)

        assert (await db.get(Conversation, conv.id)).ended_at is not None
        assert tally["closed"] == 1
        assert tally["notified"] == 0
        assert fake_bot.sent == []

    async def test_an_ai_conversation_is_reconciled_too(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """user_b_id is NULL for these — the None must not crash the sweep."""
        a = await make_user()
        conv = await chat_service.start_conversation(db, a.id, None, category.id, is_ai=True)

        await conversation_backup.reconcile(db, fake_bot)

        assert (await db.get(Conversation, conv.id)).ended_at is not None

    async def test_a_dead_chat_does_not_stop_the_others(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """One blocked user must not leave everyone else locked out."""
        a, b, first = await live_pair(db, make_user, category)
        c, d, second = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id, c.id, d.id)

        async def refuse(chat_id, *args, **kwargs):
            if chat_id == a.tg_id:
                raise RuntimeError("bot was blocked by the user")
            return await original(chat_id, *args, **kwargs)

        original = fake_bot.send_message
        fake_bot.send_message = refuse

        tally = await conversation_backup.reconcile(db, fake_bot)

        assert tally["closed"] == 2
        assert (await db.get(Conversation, first.id)).ended_at is not None
        assert (await db.get(Conversation, second.id)).ended_at is not None

    async def test_nothing_open_is_a_cheap_no_op(
        self, db, redis_client, fake_bot
    ):
        assert await conversation_backup.reconcile(db, fake_bot) == {
            "checked": 0, "live": 0, "closed": 0, "notified": 0
        }

    async def test_it_runs_without_a_bot(
        self, db, make_user, redis_client, category
    ):
        """Teardown must never depend on being able to talk to Telegram."""
        a, b, conv = await live_pair(db, make_user, category)
        await chat_service.clear_active(a.id, b.id)

        tally = await conversation_backup.reconcile(db, None)

        assert (await db.get(Conversation, conv.id)).ended_at is not None
        assert tally["notified"] == 0
