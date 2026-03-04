"""Durable backup of the matching queue.

`queue.py` stays Redis-only on purpose — it is hot-path state. But on this
deployment Redis is in-process fakeredis, and the host stops the app after 30
minutes idle, so every restart used to discard everyone who was mid-search
without telling them. They simply waited forever for a matchmaker that was no
longer running.

This module mirrors the queue into `queue_entries` (full replace, so it can
never drift) and reads it back on startup:

  save()     — called periodically by the matchmaker and once on shutdown
  restore()  — called once during startup, before the workers begin

Restore is deliberately not a blind replay. Someone whose wait already exceeded
`queue.max_wait_seconds` while the app was down is *not* put back into a queue
they have long since walked away from; they are handed to the recall system
instead, so they get a "someone is searching" ping the next time that category
comes alive. That turns a silent loss into a reason to come back.
"""

import logging
import time

from sqlalchemy import delete, select

from app.core import runtime_settings
from app.db.models import QueueEntry, User, UserStatus
from app.services import queue as queue_service
from app.services import recall

log = logging.getLogger(__name__)


async def save(session) -> int:
    """Replace the stored snapshot with the live queue. Returns rows written."""
    rows: list[QueueEntry] = []
    for slug in await queue_service.active_categories():
        for entry in await queue_service.entries(slug):
            user_id = entry.get("user_id")
            if not user_id:
                continue
            rows.append(
                QueueEntry(
                    user_id=user_id,
                    category_slug=slug,
                    joined_at=float(entry.get("joined_at", time.time())),
                    payload=entry,
                )
            )

    # Full replace: the snapshot is worthless if it can disagree with Redis.
    await session.execute(delete(QueueEntry))
    for row in rows:
        session.add(row)
    await session.flush()
    return len(rows)


async def restore(session) -> tuple[int, int]:
    """Rebuild the Redis queue from the snapshot. Returns (restored, expired)."""
    stored = (await session.execute(select(QueueEntry))).scalars().all()
    if not stored:
        return 0, 0

    max_wait = int(
        await runtime_settings.get_setting(session, "queue.max_wait_seconds", 600)
    )
    now = time.time()
    restored = expired = 0

    for row in stored:
        user = await session.get(User, row.user_id)
        if user is None or user.status != UserStatus.ACTIVE or user.is_deleted:
            continue

        waited = now - row.joined_at
        if max_wait > 0 and waited > max_wait:
            # They gave up long ago as far as they know — don't silently hold
            # them in a queue; make sure the next arrival brings them back.
            await recall.remember(row.category_slug, row.user_id)
            expired += 1
            continue

        candidate = dict(row.payload or {})
        candidate["user_id"] = row.user_id
        # Original join time is preserved, so downtime does not cost them their
        # place in line — the same guarantee the ghost rescue makes.
        await queue_service.enqueue(
            row.category_slug, candidate, joined_at=row.joined_at
        )
        restored += 1

    await session.execute(delete(QueueEntry))
    await session.flush()
    if restored or expired:
        log.info("queue restored: %s waiting, %s expired into recall", restored, expired)
    return restored, expired
