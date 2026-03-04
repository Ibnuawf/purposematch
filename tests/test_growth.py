"""Activation/retention plumbing: queue liveness, recall, ghost detection, links.

These cover the parts of the growth features that can fail silently — a recall
ping that fires twice, a re-queue that loses someone's place in line, a Redis
key that outlives its conversation.
"""

import time

import pytest

from app.bot import links
from app.services import chat as chat_service
from app.services import matching, recall
from app.services import queue as queue_service


def candidate(uid: int, **overrides) -> dict:
    base = {
        "user_id": uid,
        "tg_id": 1000 + uid,
        "display_name": f"u{uid}",
        "reputation": 100,
        "premium": False,
        "interests": [],
        "languages_spoken": [],
        "blocked": [],
    }
    base.update(overrides)
    return base


# ── Queue liveness ──────────────────────────────────────────────────────────

class TestQueueCounts:
    async def test_category_size_counts_waiters(self, redis_client):
        assert await queue_service.category_size("coding-partner") == 0
        await queue_service.enqueue("coding-partner", candidate(1))
        await queue_service.enqueue("coding-partner", candidate(2))
        assert await queue_service.category_size("coding-partner") == 2

    async def test_category_size_of_unknown_category_is_zero(self, redis_client):
        assert await queue_service.category_size("nope") == 0

    async def test_enqueue_can_preserve_an_earlier_place_in_line(self, redis_client):
        """A user re-queued after a partner ghosted keeps their seniority."""
        original = time.time() - 300
        await queue_service.enqueue("coding-partner", candidate(1), joined_at=original)
        await queue_service.enqueue("coding-partner", candidate(2))
        entries = await queue_service.entries("coding-partner")
        assert entries[0]["user_id"] == 1  # sorted by joined_at, oldest first
        assert entries[0]["joined_at"] == pytest.approx(original)

    async def test_enqueue_defaults_to_now(self, redis_client):
        await queue_service.enqueue("coding-partner", candidate(1))
        entry = (await queue_service.entries("coding-partner"))[0]
        assert entry["joined_at"] == pytest.approx(time.time(), abs=5)


# ── Missed-connection recall ────────────────────────────────────────────────

class TestRecallMemory:
    async def test_remember_then_forget(self, redis_client):
        await recall.remember("chess-discussion", 7)
        assert await redis_client.smembers("recall:cat:chess-discussion") == {"7"}
        await recall.forget("chess-discussion", 7)
        assert await redis_client.smembers("recall:cat:chess-discussion") == set()

    async def test_remember_expires(self, redis_client):
        await recall.remember("chess-discussion", 7)
        ttl = await redis_client.ttl("recall:cat:chess-discussion")
        assert 0 < ttl <= recall.WAITING_TTL

    async def test_remember_is_idempotent(self, redis_client):
        await recall.remember("chess-discussion", 7)
        await recall.remember("chess-discussion", 7)
        assert await redis_client.scard("recall:cat:chess-discussion") == 1

    async def test_blank_category_is_ignored(self, redis_client):
        await recall.remember("", 7)  # must not create a "recall:cat:" key
        assert await redis_client.keys("recall:cat:*") == []

    async def test_queued_user_is_not_worth_pinging(self, redis_client):
        await queue_service.enqueue("coding-partner", candidate(3))
        assert not await recall._is_free(3)

    async def test_idle_user_is_worth_pinging(self, redis_client):
        assert await recall._is_free(99)


class TestMutualFavourites:
    async def test_only_mutual_pairs_are_returned(self, db, make_user):
        from app.db.models import Favourite

        a, b, c = await make_user(), await make_user(), await make_user()
        # a <-> b is mutual; a -> c is one-sided.
        db.add_all([
            Favourite(user_id=a.id, partner_id=b.id, partner_alias="Bee"),
            Favourite(user_id=b.id, partner_id=a.id, partner_alias="Ay"),
            Favourite(user_id=a.id, partner_id=c.id, partner_alias="Cee"),
        ])
        await db.flush()

        mutual = await recall._mutual_favourites(db, a.id)
        assert set(mutual) == {b.id}

    async def test_no_favourites_returns_empty(self, db, make_user):
        user = await make_user()
        assert await recall._mutual_favourites(db, user.id) == {}

    async def test_alias_is_the_one_the_recipient_saved(self, db, make_user):
        from app.db.models import Favourite

        a, b = await make_user(), await make_user()
        db.add_all([
            Favourite(user_id=a.id, partner_id=b.id, partner_alias="Bee"),
            Favourite(user_id=b.id, partner_id=a.id, partner_alias="Ay"),
        ])
        await db.flush()
        # b is told about a using the name b chose for a.
        assert await recall._alias_for(db, b.id, a.id) == "Ay"


# ── Ghost / freeze markers ──────────────────────────────────────────────────

class TestSpokeMarkers:
    async def test_silence_is_detected(self, redis_client):
        assert not await chat_service.has_spoken(1, 10)

    async def test_speaking_is_recorded(self, redis_client):
        await chat_service.mark_spoke(1, 10)
        assert await chat_service.has_spoken(1, 10)
        assert not await chat_service.has_spoken(1, 11)  # per participant

    async def test_watch_round_trip(self, redis_client):
        await chat_service.watch_conversation(5, {"a_id": 1, "b_id": 2, "category": "chess"})
        watched = await chat_service.watched_conversations()
        assert watched[5]["category"] == "chess"
        await chat_service.unwatch_conversation(5)
        assert await chat_service.watched_conversations() == {}

    async def test_corrupt_watch_entries_are_skipped(self, redis_client):
        await redis_client.hset(chat_service.GHOST_KEY, "6", "not json")
        assert await chat_service.watched_conversations() == {}

    async def test_nudge_fires_only_once(self, redis_client):
        assert await chat_service.nudge_once(9)
        assert not await chat_service.nudge_once(9)


class TestConversationCleanup:
    async def test_ending_a_conversation_clears_its_redis_keys(
        self, db, make_user, redis_client
    ):
        a, b = await make_user(), await make_user()
        conv = await chat_service.start_conversation(db, a.id, b.id, None)
        await chat_service.mark_spoke(conv.id, a.id)
        await chat_service.watch_conversation(conv.id, {"a_id": a.id, "b_id": b.id})
        await chat_service.nudge_once(conv.id)
        assert await chat_service.last_activity(conv.id) is not None

        await chat_service.end_conversation(db, conv.id, "timeout")

        assert await chat_service.last_activity(conv.id) is None
        assert not await chat_service.has_spoken(conv.id, a.id)
        assert await chat_service.watched_conversations() == {}
        # The nudge marker is gone too, so a reconnect can be nudged afresh.
        assert await chat_service.nudge_once(conv.id)


# ── Fresh, near-empty profiles must still find each other ───────────────────

class TestQuickStartMatching:
    """Quick-start users have almost no profile. They must still match, or the
    onboarding shortcut would trade one dead end for another."""

    WEIGHTS = None  # engine defaults
    MIN_SCORE = 15.0   # shipped default
    DECAY = 8.0
    THIN = 3
    GRACE = 20.0

    def pair(self, pool, now, **kw):
        return matching.best_pairing(
            pool, self.WEIGHTS, self.MIN_SCORE, self.DECAY, now,
            thin_pool=kw.get("thin_pool", self.THIN),
            thin_grace=kw.get("thin_grace", self.GRACE),
        )

    def test_a_thin_queue_still_waits_out_the_grace(self):
        """The grace exists so a genuinely better match can still turn up."""
        now = time.time()
        pool = [candidate(1, joined_at=now), candidate(2, joined_at=now)]
        assert self.pair(pool, now) is None

    def test_a_thin_queue_pairs_right_after_the_grace(self):
        now = time.time()
        waited = now - (self.GRACE + 1)
        pool = [candidate(1, joined_at=waited), candidate(2, joined_at=waited)]
        pick = self.pair(pool, now)
        assert pick is not None, "with nobody better coming, waiting buys nothing"
        assert {pick[0]["user_id"], pick[1]["user_id"]} == {1, 2}

    def test_the_observed_77_percent_match_no_longer_waits_84_seconds(self):
        """Regression: the live match on 2026-07-28 scored 7.7, which under the
        old bar (30, decay 8/30s) could not clear until ~84s of mutual waiting."""
        now = time.time()
        amharic = candidate(1, joined_at=now - 25, languages_spoken=["amharic"],
                            interests=["python", "chess", "running"])
        english = candidate(3, joined_at=now - 25, languages_spoken=["en"], interests=[])
        score, _ = matching.compatibility(amharic, english, self.WEIGHTS)
        assert score < 10, "nothing in common — this is the case that used to stall"

        old_bar = matching.dynamic_threshold(30.0, 25, self.DECAY)
        assert score < old_bar, "old behaviour: still blocked at 25s"

        assert self.pair([amharic, english], now) is not None

    def test_a_busy_queue_keeps_the_quality_bar(self):
        """The override is only for thin queues — with choice, hold out.

        25s is the discriminating moment: past the thin-queue grace, but the
        normal decayed bar (≈8.3) still rejects a blank 7.8 pair.
        """
        now = time.time()
        pool = [candidate(i, joined_at=now - 25) for i in range(1, 6)]
        assert len(pool) > self.THIN
        assert self.pair(pool, now) is None

    def test_the_same_pair_at_the_same_moment_matches_when_the_queue_is_thin(self):
        """Same wait, same scores — only the pool size differs."""
        now = time.time()
        pool = [candidate(i, joined_at=now - 25) for i in range(1, 3)]
        assert self.pair(pool, now) is not None

    def test_a_busy_queue_still_decays_to_a_match(self):
        now = time.time()
        pool = [candidate(i, joined_at=now - 300) for i in range(1, 6)]
        assert self.pair(pool, now) is not None

    def test_the_best_pair_still_wins_in_a_thin_queue(self):
        """A dropped bar must not mean a worse partner."""
        now = time.time()
        waited = now - 60
        pool = [
            candidate(1, joined_at=waited, languages_spoken=["en"], interests=["chess"]),
            candidate(2, joined_at=waited, languages_spoken=["fr"], interests=[]),
            candidate(3, joined_at=waited, languages_spoken=["en"], interests=["chess"]),
        ]
        pick = self.pair(pool, now)
        assert {pick[0]["user_id"], pick[1]["user_id"]} == {1, 3}

    def test_a_shared_telegram_language_matches_immediately(self):
        """/start fills languages from Telegram; that alone should clear the bar."""
        now = time.time()
        pool = [
            candidate(1, joined_at=now, languages_spoken=["en"]),
            candidate(2, joined_at=now, languages_spoken=["en"]),
        ]
        assert self.pair(pool, now) is not None

    def test_hard_filters_are_never_bypassed_by_the_override(self):
        """Blocks must survive a dropped score bar."""
        now = time.time()
        waited = now - 600
        pool = [candidate(1, joined_at=waited, blocked=[2]), candidate(2, joined_at=waited)]
        assert self.pair(pool, now) is None


class TestThinPoolThreshold:
    def test_disabled_when_thin_pool_is_zero(self):
        assert matching.dynamic_threshold(
            30, 999, 8, pool_size=2, thin_pool=0, thin_grace=0
        ) == 0.0  # falls through to normal decay, which has bottomed out

    def test_large_pool_ignores_the_override(self):
        assert matching.dynamic_threshold(
            30, 0, 8, pool_size=10, thin_pool=3, thin_grace=20
        ) == 30.0

    def test_thin_pool_inside_grace_keeps_the_bar(self):
        assert matching.dynamic_threshold(
            30, 5, 8, pool_size=2, thin_pool=3, thin_grace=20
        ) == pytest.approx(30 - 8 * (5 / 30))

    def test_thin_pool_past_grace_drops_the_bar(self):
        assert matching.dynamic_threshold(
            30, 20, 8, pool_size=2, thin_pool=3, thin_grace=20
        ) == 0.0

    def test_unknown_pool_size_behaves_as_before(self):
        assert matching.dynamic_threshold(
            30, 0, 8, pool_size=None, thin_pool=3, thin_grace=20
        ) == 30.0


# ── Deep links ──────────────────────────────────────────────────────────────

class TestLinks:
    def test_category_link(self):
        assert links.category_link("MyBot", "chess") == "https://t.me/MyBot?start=cat_chess"

    def test_referral_link(self):
        assert links.referral_link("MyBot", "abc123") == "https://t.me/MyBot?start=ref_abc123"

    def test_bare_start_link(self):
        assert links.start_link("MyBot") == "https://t.me/MyBot"

    def test_share_url_encodes_both_parts(self):
        url = links.share_url("https://t.me/MyBot?start=cat_chess", "Chat & play")
        assert "url=https%3A%2F%2Ft.me%2FMyBot%3Fstart%3Dcat_chess" in url
        assert "text=Chat%20%26%20play" in url

    def test_payloads_survive_a_round_trip(self):
        """Whatever we build, /start must be able to parse back out."""
        payload = links.category_link("MyBot", "study-buddy").split("?start=", 1)[1]
        assert payload.startswith("cat_")
        assert payload.removeprefix("cat_") == "study-buddy"
