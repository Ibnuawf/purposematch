"""Queue survival across a restart.

Redis is in-process on this deployment, so a restart wipes the queue. These
tests simulate that: save, clear Redis (the "restart"), restore.
"""

import time

import pytest_asyncio
from sqlalchemy import select

from app.db.models import Category, QueueEntry, UserStatus
from app.services import queue as queue_service
from app.services import queue_backup, recall


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="coding-partner", name="Coding Partner", icon="👩‍💻", sort_order=1)
    db.add(cat)
    await db.flush()
    return cat


def candidate(user, **kw):
    base = {
        "user_id": user.id,
        "tg_id": user.tg_id,
        "display_name": f"u{user.id}",
        "reputation": 100,
        "premium": False,
        "interests": ["python"],
        "languages_spoken": ["en"],
        "blocked": [],
    }
    base.update(kw)
    return base


async def simulate_restart(redis_client):
    """Everything in Redis is lost — exactly what an idle stop does."""
    await redis_client.flushall()


class TestSave:
    async def test_saves_everyone_waiting(self, db, make_user, redis_client, category):
        a, b = await make_user(), await make_user()
        await queue_service.enqueue("coding-partner", candidate(a))
        await queue_service.enqueue("coding-partner", candidate(b))

        assert await queue_backup.save(db) == 2

    async def test_an_empty_queue_saves_nothing(self, db, redis_client):
        assert await queue_backup.save(db) == 0

    async def test_save_replaces_rather_than_appends(self, db, make_user, redis_client, category):
        a = await make_user()
        await queue_service.enqueue("coding-partner", candidate(a))
        await queue_backup.save(db)
        await queue_service.dequeue(a.id)

        # A stale snapshot would be worse than none — it must reflect reality.
        assert await queue_backup.save(db) == 0
        assert (await db.execute(select(QueueEntry))).scalars().all() == []


class TestRestore:
    async def test_a_waiting_user_survives_a_restart(
        self, db, make_user, redis_client, category
    ):
        user = await make_user()
        await queue_service.enqueue("coding-partner", candidate(user))
        await queue_backup.save(db)

        await simulate_restart(redis_client)
        assert await queue_service.user_queue(user.id) is None  # genuinely gone

        restored, expired = await queue_backup.restore(db)

        assert (restored, expired) == (1, 0)
        assert await queue_service.user_queue(user.id) == "coding-partner"

    async def test_place_in_line_is_preserved(self, db, make_user, redis_client, category):
        """Downtime must not cost someone their seniority."""
        early, late = await make_user(), await make_user()
        joined = time.time() - 200
        await queue_service.enqueue("coding-partner", candidate(early), joined_at=joined)
        await queue_service.enqueue("coding-partner", candidate(late))
        await queue_backup.save(db)
        await simulate_restart(redis_client)

        await queue_backup.restore(db)

        entries = await queue_service.entries("coding-partner")
        assert [e["user_id"] for e in entries] == [early.id, late.id]
        assert entries[0]["joined_at"] == joined

    async def test_the_candidate_snapshot_survives(self, db, make_user, redis_client, category):
        """Matching needs the profile data, not just the user id."""
        user = await make_user()
        await queue_service.enqueue(
            "coding-partner", candidate(user, interests=["chess"], languages_spoken=["am"])
        )
        await queue_backup.save(db)
        await simulate_restart(redis_client)
        await queue_backup.restore(db)

        entry = (await queue_service.entries("coding-partner"))[0]
        assert entry["interests"] == ["chess"]
        assert entry["languages_spoken"] == ["am"]
        assert entry["tg_id"] == user.tg_id

    async def test_a_long_outage_hands_people_to_recall_instead(
        self, db, make_user, redis_client, category
    ):
        """Someone who waited past max_wait has moved on — don't hold them
        hostage in a queue, but make sure they hear about the next arrival."""
        user = await make_user()
        await queue_service.enqueue(
            "coding-partner", candidate(user), joined_at=time.time() - 5000
        )
        await queue_backup.save(db)
        await simulate_restart(redis_client)

        restored, expired = await queue_backup.restore(db)

        assert (restored, expired) == (0, 1)
        assert await queue_service.user_queue(user.id) is None
        assert str(user.id) in await redis_client.smembers("recall:cat:coding-partner")

    async def test_suspended_users_are_not_restored(
        self, db, make_user, redis_client, category
    ):
        user = await make_user()
        await queue_service.enqueue("coding-partner", candidate(user))
        await queue_backup.save(db)
        await simulate_restart(redis_client)

        user.status = UserStatus.SUSPENDED
        await db.flush()

        restored, _ = await queue_backup.restore(db)
        assert restored == 0
        assert await queue_service.user_queue(user.id) is None

    async def test_restore_consumes_the_snapshot(self, db, make_user, redis_client, category):
        """A second restore must not resurrect people who already left."""
        user = await make_user()
        await queue_service.enqueue("coding-partner", candidate(user))
        await queue_backup.save(db)
        await simulate_restart(redis_client)

        await queue_backup.restore(db)
        await queue_service.dequeue(user.id)
        await simulate_restart(redis_client)

        assert await queue_backup.restore(db) == (0, 0)
        assert await queue_service.user_queue(user.id) is None

    async def test_restoring_nothing_is_harmless(self, db, redis_client):
        assert await queue_backup.restore(db) == (0, 0)


class TestRoundTrip:
    async def test_multiple_categories_land_back_in_the_right_queues(
        self, db, make_user, redis_client
    ):
        db.add(Category(slug="coding-partner", name="Coding", icon="👩‍💻", sort_order=1))
        db.add(Category(slug="english-practice", name="English", icon="🇬🇧", sort_order=2))
        await db.flush()
        a, b, c = await make_user(), await make_user(), await make_user()
        await queue_service.enqueue("coding-partner", candidate(a))
        await queue_service.enqueue("coding-partner", candidate(b))
        await queue_service.enqueue("english-practice", candidate(c))

        assert await queue_backup.save(db) == 3
        await simulate_restart(redis_client)
        restored, _ = await queue_backup.restore(db)

        assert restored == 3
        assert await queue_service.category_size("coding-partner") == 2
        assert await queue_service.category_size("english-practice") == 1
        assert await queue_service.user_queue(c.id) == "english-practice"

    async def test_recall_memory_is_not_clobbered_by_restore(
        self, db, make_user, redis_client, category
    ):
        """Restore writes to the recall set; it must add, not replace."""
        earlier = await make_user()
        await recall.remember("coding-partner", earlier.id)

        stale = await make_user()
        await queue_service.enqueue(
            "coding-partner", candidate(stale), joined_at=time.time() - 5000
        )
        await queue_backup.save(db)
        await simulate_restart(redis_client)
        # flushall wiped the earlier memory too, so re-establish it
        await recall.remember("coding-partner", earlier.id)
        await queue_backup.restore(db)

        members = await redis_client.smembers("recall:cat:coding-partner")
        assert {str(earlier.id), str(stale.id)} <= members
