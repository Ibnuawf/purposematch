"""Caching and single-flight: the difference between 1 API call and 20."""

import asyncio

import pytest

from app.services.ai import client, gateway, health, suggestions


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    health.reset()
    gateway._inflight.clear()
    store: dict[str, object] = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, value, ttl=None):
        store[key] = value

    # Patch the cache helpers where gateway imported them.
    monkeypatch.setattr(gateway, "cache_get_json", fake_get)
    monkeypatch.setattr(gateway, "cache_set_json", fake_set)
    yield store
    health.reset()
    gateway._inflight.clear()


class TestSingleFlight:
    async def test_concurrent_identical_requests_make_one_call(self, monkeypatch):
        calls = 0

        async def slow_complete(*args, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return "Q1\nQ2\nQ3"

        monkeypatch.setattr(client, "complete", slow_complete)

        results = await asyncio.gather(
            *[suggestions.icebreakers("Coding Partner", ["python"]) for _ in range(20)]
        )
        assert calls == 1, f"20 concurrent requests made {calls} API calls"
        assert all(r == results[0] for r in results)

    async def test_second_call_is_served_from_cache(self, monkeypatch):
        calls = 0

        async def counting_complete(*args, **kwargs):
            nonlocal calls
            calls += 1
            return "Q1\nQ2\nQ3"

        monkeypatch.setattr(client, "complete", counting_complete)

        await suggestions.icebreakers("Chess Discussion", ["openings"])
        await suggestions.icebreakers("Chess Discussion", ["openings"])
        assert calls == 1, "the cached result was not reused"

    async def test_interest_order_does_not_split_the_cache(self, monkeypatch):
        calls = 0

        async def counting_complete(*args, **kwargs):
            nonlocal calls
            calls += 1
            return "Q1\nQ2\nQ3"

        monkeypatch.setattr(client, "complete", counting_complete)
        await suggestions.icebreakers("AI Discussion", ["python", "ml"])
        await suggestions.icebreakers("AI Discussion", ["ML", "Python"])
        assert calls == 1, "equivalent inputs produced different cache keys"


class TestNegativeCache:
    async def test_repeat_failure_does_not_re_call(self, monkeypatch):
        calls = 0

        async def failing_complete(*args, **kwargs):
            nonlocal calls
            calls += 1
            return None

        monkeypatch.setattr(client, "complete", failing_complete)

        assert await suggestions.translate("hello there", "french") is None
        assert await suggestions.translate("hello there", "french") is None
        assert calls == 1, "a known-failing request was retried immediately"


class TestFallbacks:
    async def test_icebreakers_fall_back_to_static(self, monkeypatch):
        async def dead_complete(*args, **kwargs):
            return None

        monkeypatch.setattr(client, "complete", dead_complete)
        result = await suggestions.icebreakers("Coding Partner", [])
        assert result == suggestions.static_icebreakers("Coding Partner")
        assert len(result) == 3

    async def test_cached_lookup_never_calls_the_api(self, monkeypatch):
        called = False

        async def tracker(*args, **kwargs):
            nonlocal called
            called = True
            return "Q1\nQ2\nQ3"

        monkeypatch.setattr(client, "complete", tracker)
        # This is the match-announcement path — it must never touch HTTP.
        result = await suggestions.icebreakers_cached("Study Buddy", ["math"])
        assert called is False, "the match path made an API call"
        assert len(result) == 3

    async def test_category_specific_statics(self):
        coding = suggestions.static_icebreakers("Coding Partner")
        generic = suggestions.static_icebreakers("Some Unknown Category")
        assert coding != generic
        assert len(coding) == 3 and len(generic) == 3
