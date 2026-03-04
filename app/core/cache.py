"""Shared async Redis client + tiny JSON helpers."""

import json
from typing import Any

import redis.asyncio as aioredis

from app.config import get_settings

_redis: aioredis.Redis | None = None


def get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        url = get_settings().redis_url
        if url.startswith("memory://"):
            # Single-process deployments (e.g. shared hosting without Redis):
            # fakeredis gives the full asyncio Redis API in-memory.
            import fakeredis.aioredis

            _redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        else:
            _redis = aioredis.from_url(url, decode_responses=True, health_check_interval=30)
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


async def cache_get_json(key: str) -> Any | None:
    raw = await get_redis().get(key)
    return json.loads(raw) if raw else None


async def cache_set_json(key: str, value: Any, ttl: int | None = None) -> None:
    await get_redis().set(key, json.dumps(value, ensure_ascii=False), ex=ttl)


async def cache_delete(*keys: str) -> None:
    if keys:
        await get_redis().delete(*keys)
