"""Quota economics for AI calls: caching, single-flight, negative caching.

``client.py`` is pure transport; this module decides whether a request is worth
making at all. On a free API quota that decision matters more than the request
itself:

* **Cache** — identical prompts (icebreakers for a category, a translation of the
  same message) are answered from Redis.
* **Single-flight** — 20 simultaneous matches in one category cost *one* API call,
  not 20.
* **Negative cache** — a request that just failed is remembered briefly, so
  re-tapping a button after a failure cannot burn quota.
"""

import asyncio
import hashlib
import json
import logging
import re

from app.core.cache import cache_get_json, cache_set_json
from app.services.ai import client

log = logging.getLogger(__name__)

CACHE_NS = "ai:v1"      # bump when prompts change — mass-invalidates every entry
NEGATIVE_TTL = 90
INFLIGHT_WAIT_SLACK = 2.0

_inflight: dict[str, asyncio.Future] = {}


# ── Key builders ────────────────────────────────────────────────────────────

def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:32] or "none"


def h(*parts: str, n: int = 16) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:n]


def canon(obj) -> str:
    """Stable serialization so equivalent inputs produce the same cache key."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _full(key: str) -> str:
    return f"{CACHE_NS}:{key}"


def _neg(key: str) -> str:
    return f"{CACHE_NS}:neg:{key}"


# ── Cached completions ──────────────────────────────────────────────────────

async def cached_complete(
    system: str,
    messages: list[dict],
    *,
    max_tokens: int,
    budget: float,
    cache_key: str | None,
    ttl: int,
    model: str | None = None,
    probe: bool = False,
) -> str | None:
    if cache_key is None:
        return await client.complete(
            system, messages, max_tokens=max_tokens, budget=budget, model=model, probe=probe
        )

    hit = await cache_get_json(_full(cache_key))
    if hit is not None:
        return hit
    if await cache_get_json(_neg(cache_key)) is not None:
        return None   # it just failed — don't spend quota rediscovering that

    # Single-flight: concurrent callers wanting the same thing share one call.
    existing = _inflight.get(cache_key)
    if existing is not None:
        try:
            return await asyncio.wait_for(
                asyncio.shield(existing), timeout=budget + INFLIGHT_WAIT_SLACK
            )
        except (TimeoutError, asyncio.CancelledError):
            return None
        except Exception:
            return None

    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    _inflight[cache_key] = future
    try:
        result = await client.complete(
            system, messages, max_tokens=max_tokens, budget=budget, model=model, probe=probe
        )
        if result:
            await cache_set_json(_full(cache_key), result, ttl=ttl)
        else:
            await cache_set_json(_neg(cache_key), 1, ttl=NEGATIVE_TTL)
        if not future.done():
            future.set_result(result)
        return result
    except Exception as exc:
        if not future.done():
            future.set_exception(exc)
        raise
    finally:
        _inflight.pop(cache_key, None)
        # Never leave a pending future behind for a waiter to hang on.
        if not future.done():
            future.set_result(None)


async def cached_complete_json(
    system: str,
    messages: list[dict],
    schema: dict,
    *,
    max_tokens: int,
    budget: float,
    cache_key: str | None,
    ttl: int,
) -> dict | None:
    if cache_key is not None:
        hit = await cache_get_json(_full(cache_key))
        if hit is not None:
            return hit
    result = await client.complete_json(
        system, messages, schema, max_tokens=max_tokens, budget=budget
    )
    if result is not None and cache_key is not None:
        await cache_set_json(_full(cache_key), result, ttl=ttl)
    return result


async def cache_lookup(cache_key: str):
    """Read-only peek — used by paths that must never block on the network."""
    return await cache_get_json(_full(cache_key))
