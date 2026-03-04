"""Matching queue on Redis.

Keys:
  q:cat:{slug}        hash  user_id -> candidate JSON (see services.matching)
  q:user:{user_id}    str   category slug the user currently waits in
The queue is intentionally Redis-only: it is ephemeral, hot-path state.
"""

import json
import time
from typing import Any

from app.core.cache import get_redis

QUEUE_PREFIX = "q:cat:"
USER_KEY = "q:user:"


async def enqueue(
    category: str, candidate: dict[str, Any], *, joined_at: float | None = None
) -> None:
    """Add a candidate to a category queue.

    `joined_at` may be back-dated to preserve someone's place in line when they
    are re-queued through no fault of their own (e.g. a partner who never replied).
    """
    candidate = {
        **candidate,
        "joined_at": joined_at if joined_at is not None else time.time(),
        "ai_offered": False,
        "ai_active": False,
    }
    r = get_redis()
    pipe = r.pipeline()
    pipe.hset(f"{QUEUE_PREFIX}{category}", str(candidate["user_id"]), json.dumps(candidate))
    pipe.set(f"{USER_KEY}{candidate['user_id']}", category)
    await pipe.execute()


async def dequeue(user_id: int) -> str | None:
    """Remove user from whatever queue they're in. Returns the category or None."""
    r = get_redis()
    category = await r.get(f"{USER_KEY}{user_id}")
    if not category:
        return None
    pipe = r.pipeline()
    pipe.hdel(f"{QUEUE_PREFIX}{category}", str(user_id))
    pipe.delete(f"{USER_KEY}{user_id}")
    await pipe.execute()
    return category


async def user_queue(user_id: int) -> str | None:
    return await get_redis().get(f"{USER_KEY}{user_id}")


async def entries(category: str) -> list[dict[str, Any]]:
    raw = await get_redis().hgetall(f"{QUEUE_PREFIX}{category}")
    out = []
    for value in raw.values():
        try:
            out.append(json.loads(value))
        except json.JSONDecodeError:
            continue
    return sorted(out, key=lambda c: c.get("joined_at", 0))


async def update_entry(category: str, user_id: int, **fields: Any) -> dict | None:
    r = get_redis()
    raw = await r.hget(f"{QUEUE_PREFIX}{category}", str(user_id))
    if not raw:
        return None
    entry = json.loads(raw)
    entry.update(fields)
    await r.hset(f"{QUEUE_PREFIX}{category}", str(user_id), json.dumps(entry))
    return entry


async def position(user_id: int) -> tuple[int, int] | None:
    """(position, total) in the user's queue, 1-based; None if not queued."""
    category = await user_queue(user_id)
    if not category:
        return None
    queue = await entries(category)
    for idx, entry in enumerate(queue, start=1):
        if entry["user_id"] == user_id:
            return idx, len(queue)
    return None


async def remove_pair(category: str, user_a: int, user_b: int) -> None:
    r = get_redis()
    pipe = r.pipeline()
    pipe.hdel(f"{QUEUE_PREFIX}{category}", str(user_a), str(user_b))
    pipe.delete(f"{USER_KEY}{user_a}", f"{USER_KEY}{user_b}")
    await pipe.execute()


async def active_categories() -> list[str]:
    keys = []
    async for key in get_redis().scan_iter(match=f"{QUEUE_PREFIX}*"):
        keys.append(key.removeprefix(QUEUE_PREFIX))
    return keys


async def category_size(category: str) -> int:
    return int(await get_redis().hlen(f"{QUEUE_PREFIX}{category}") or 0)


async def queue_sizes() -> dict[str, int]:
    r = get_redis()
    sizes = {}
    for cat in await active_categories():
        sizes[cat] = await r.hlen(f"{QUEUE_PREFIX}{cat}")
    return sizes
