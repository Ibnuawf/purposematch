"""Silent-start rescue.

A first match where nobody speaks is the most damaging thing that can happen to
a new user, and the rescue has to be exactly right: it ends live conversations
and moves people back into the queue, so a false positive is expensive.
"""

import time

import pytest_asyncio

from app.db.models import Category, Conversation, NotificationTemplate
from app.services import chat as chat_service
from app.services import pairing
from app.services import queue as queue_service
from app.workers import scheduler

# Two clocks, on purpose. Nobody spoke → both are just away, give them hours.
# Exactly one spoke → that person is stuck and unmatchable until we free them.
GRACE = 7200
ONE_SIDED = 150


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="chess-discussion", name="Chess Discussion", icon="♟️", sort_order=1)
    db.add(cat)
    db.add(
        NotificationTemplate(
            key="ghost_apology",
            text="Your partner never replied. Back in the {category} queue.",
        )
    )
    await db.flush()
    return cat


async def matched_pair(db, make_user, category, *, age_seconds: float):
    """Two users mid-conversation, matched `age_seconds` ago."""
    a, b = await make_user(), await make_user()
    conv = await chat_service.start_conversation(db, a.id, b.id, category.id)
    started = time.time() - age_seconds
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
                "started_at": started,
            },
        )
    await chat_service.watch_conversation(
        conv.id,
        {
            "a_id": a.id, "a_tg": a.tg_id,
            "b_id": b.id, "b_tg": b.tg_id,
            "category": category.slug,
            "started_at": started,
        },
    )
    return a, b, conv


class TestGhostChecks:
    async def test_nothing_happens_inside_the_grace_period(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE - 60)
        await scheduler._ghost_checks(fake_bot, db)

        assert fake_bot.sent == []
        assert (await db.get(Conversation, conv.id)).ended_at is None
        assert await chat_service.get_active(a.id) is not None

    async def test_a_healthy_conversation_stops_being_watched(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.mark_spoke(conv.id, a.id)
        await chat_service.mark_spoke(conv.id, b.id)

        await scheduler._ghost_checks(fake_bot, db)

        assert fake_bot.sent == []
        assert (await db.get(Conversation, conv.id)).ended_at is None
        assert await chat_service.watched_conversations() == {}

    async def test_mutual_silence_closes_the_chat_and_tells_both(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)

        await scheduler._ghost_checks(fake_bot, db)

        assert (await db.get(Conversation, conv.id)).ended_at is not None
        assert fake_bot.texts_to(a.tg_id) and fake_bot.texts_to(b.tg_id)
        # Neither is re-queued — neither of them showed up.
        assert await queue_service.user_queue(a.id) is None
        assert await queue_service.user_queue(b.id) is None
        # Both are remembered so the next arrival can call them back.
        assert await redis_client.smembers("recall:cat:chess-discussion") == {
            str(a.id), str(b.id)
        }

    async def test_the_person_who_showed_up_is_requeued_and_the_ghost_is_not(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.mark_spoke(conv.id, a.id)  # only A said hello

        await scheduler._ghost_checks(fake_bot, db)

        assert (await db.get(Conversation, conv.id)).ended_at is not None
        assert await queue_service.user_queue(a.id) == "chess-discussion"
        assert await queue_service.user_queue(b.id) is None
        # A is told what happened; B (who never engaged) is not pestered.
        assert fake_bot.texts_to(a.tg_id)
        assert fake_bot.texts_to(b.tg_id) == []

    async def test_requeued_user_keeps_their_place_in_line(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.mark_spoke(conv.id, a.id)
        # Someone who joined during the failed match must not overtake them.
        newcomer = await make_user()
        await queue_service.enqueue(
            "chess-discussion", {"user_id": newcomer.id, "tg_id": newcomer.tg_id}
        )

        await scheduler._ghost_checks(fake_bot, db)

        order = [e["user_id"] for e in await queue_service.entries("chess-discussion")]
        assert order[0] == a.id, "the rescued user should be ahead of the newcomer"

    async def test_an_already_ended_conversation_is_just_forgotten(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.end_conversation(db, conv.id, "user_left")
        # end_conversation clears the watch, so re-add it to simulate a stale entry.
        await chat_service.watch_conversation(
            conv.id, {"a_id": a.id, "b_id": b.id, "category": category.slug,
                      "started_at": time.time() - GRACE - 60}
        )

        await scheduler._ghost_checks(fake_bot, db)

        assert fake_bot.sent == []
        assert await chat_service.watched_conversations() == {}

    async def test_a_stranded_user_is_rescued_long_before_the_silent_pair(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """They cannot be matched with anyone while this chat is open."""
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=ONE_SIDED + 60)
        await chat_service.mark_spoke(conv.id, a.id)

        await scheduler._ghost_checks(fake_bot, db)

        assert (await db.get(Conversation, conv.id)).ended_at is not None
        assert await queue_service.user_queue(a.id) == "chess-discussion"

    async def test_a_pair_who_are_both_away_are_left_alone_at_that_point(
        self, db, make_user, redis_client, fake_bot, category
    ):
        """Same age, nobody spoke: they get hours, not minutes."""
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=ONE_SIDED + 60)

        await scheduler._ghost_checks(fake_bot, db)

        assert (await db.get(Conversation, conv.id)).ended_at is None
        assert fake_bot.sent == []

    async def test_zero_one_sided_disables_only_the_rescue(
        self, db, make_user, redis_client, fake_bot, category
    ):
        from app.core import runtime_settings

        await runtime_settings.set_setting(db, "conversation.ghost_one_sided_seconds", 0)
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.mark_spoke(conv.id, a.id)

        await scheduler._ghost_checks(fake_bot, db)

        assert (await db.get(Conversation, conv.id)).ended_at is None
        assert await queue_service.user_queue(a.id) is None

    async def test_zero_grace_disables_the_check(
        self, db, make_user, redis_client, fake_bot, category
    ):
        from app.core import runtime_settings

        await runtime_settings.set_setting(db, "conversation.ghost_grace_seconds", 0)
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 600)

        await scheduler._ghost_checks(fake_bot, db)

        assert fake_bot.sent == []
        assert (await db.get(Conversation, conv.id)).ended_at is None


class TestGhostCleanup:
    async def test_ending_via_the_rescue_clears_active_state(
        self, db, make_user, redis_client, fake_bot, category
    ):
        a, b, conv = await matched_pair(db, make_user, category, age_seconds=GRACE + 60)
        await chat_service.mark_spoke(conv.id, a.id)

        await scheduler._ghost_checks(fake_bot, db)

        assert await chat_service.get_active(a.id) is None
        assert await chat_service.get_active(b.id) is None
        assert await chat_service.watched_conversations() == {}


class TestConnectPairRegistersTheWatch:
    async def test_a_new_match_is_watched(
        self, db, make_user, redis_client, fake_bot, category, monkeypatch
    ):
        from app.db.models import Profile
        from app.services.ai import suggestions

        async def no_warm(*args, **kwargs):
            return None

        monkeypatch.setattr(suggestions, "warm_icebreakers", no_warm)

        a, b = await make_user(), await make_user()
        cand_a = await pairing.build_candidate(db, a, await db.get(Profile, a.id))
        cand_b = await pairing.build_candidate(db, b, await db.get(Profile, b.id))

        conv_id = await pairing.connect_pair(
            db, fake_bot, cand_a, cand_b, category.slug, 88.0, ["Same goal"]
        )

        watched = await chat_service.watched_conversations()
        assert conv_id in watched
        assert watched[conv_id]["category"] == category.slug
        assert {watched[conv_id]["a_id"], watched[conv_id]["b_id"]} == {a.id, b.id}
