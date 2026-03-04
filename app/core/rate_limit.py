"""Sliding-window rate limiting on Redis. Fail-open on Redis outage."""

import logging
import time

from app.core.cache import get_redis

log = logging.getLogger(__name__)


async def allow(key: str, limit: int, window_seconds: int) -> bool:
    """Return True if the action identified by `key` is under `limit` per window."""
    now = time.time()
    redis_key = f"rl:{key}"
    try:
        r = get_redis()
        pipe = r.pipeline()
        pipe.zremrangebyscore(redis_key, 0, now - window_seconds)
        pipe.zadd(redis_key, {f"{now}:{id(object())}": now})
        pipe.zcard(redis_key)
        pipe.expire(redis_key, window_seconds + 1)
        _, _, count, _ = await pipe.execute()
        return int(count) <= limit
    except Exception:
        log.warning("rate limiter unavailable; allowing request", exc_info=True)
        return True


async def remaining_cooldown(key: str) -> int:
    try:
        ttl = await get_redis().ttl(f"rl:{key}")
        return max(ttl, 0)
    except Exception:
        return 0
