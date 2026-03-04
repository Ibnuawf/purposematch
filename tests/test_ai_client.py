"""The AI client must fail fast and stop spending quota on things it knows are down."""

import asyncio
import time

import httpx
import pytest

from app.services.ai import client, health


class FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str | None = None, headers=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text if text is not None else str(self._payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


def ok_response(content: str = "hello") -> FakeResponse:
    return FakeResponse(200, {"choices": [{"message": {"content": content}}]})


def upstream_429() -> FakeResponse:
    return FakeResponse(
        429,
        {"error": {"message": "Provider returned error"}},
        text='{"error":{"raw":"model is temporarily rate-limited upstream"}}',
    )


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    health.reset()
    monkeypatch.setattr(client, "_keys", lambda: ["key-a", "key-b"])
    monkeypatch.setattr(
        client, "_models", lambda explicit=None: ["model-one", "model-two", "model-three"]
    )
    yield
    health.reset()


def patch_post(monkeypatch, handler):
    calls = []

    async def _post(self, url, **kwargs):
        calls.append(kwargs)
        return await handler(kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return calls


class TestBudget:
    async def test_returns_within_budget_when_upstream_hangs(self, monkeypatch):
        """A stalled provider must not outlive the budget.

        The fake models what httpx does: block until the caller's read timeout,
        then raise ReadTimeout. If the client passed an unbounded timeout, this
        test would hang — which is exactly the old behaviour.
        """
        async def hang(kwargs):
            timeout = kwargs["timeout"]
            await asyncio.sleep(min(timeout.read, 30))
            raise httpx.ReadTimeout("simulated stall")

        calls = patch_post(monkeypatch, hang)
        started = time.monotonic()
        result = await client.complete("sys", [{"role": "user", "content": "hi"}], budget=6.0)
        elapsed = time.monotonic() - started

        assert result is None
        # The real guarantee, asserted deterministically rather than by stopwatch:
        # every attempt's read timeout is clamped to the budget that remains, and
        # a 6s budget therefore affords exactly one stalled attempt.
        assert len(calls) == 1, f"budget allowed {len(calls)} attempts"
        assert calls[0]["timeout"].read <= 6.0

        # Wall-clock backstop only. Dropping the deadline would give three
        # attempts at the 12s timeout floor (~36s), so this still fails loudly —
        # it is deliberately slack because the assertion above is the real test
        # and a busy machine should not be able to turn it red.
        assert elapsed < 20.0, f"took {elapsed:.1f}s — budget was not enforced"

    async def test_attempt_count_is_capped(self, monkeypatch):
        async def always_429(_kwargs):
            return upstream_429()

        calls = patch_post(monkeypatch, always_429)
        await client.complete("sys", [{"role": "user", "content": "hi"}], budget=30.0)
        # 3 models x 2 keys = 6 possible combinations, but we stop at MAX_ATTEMPTS.
        assert len(calls) <= client.MAX_ATTEMPTS


class TestQuotaProtection:
    async def test_rate_limited_model_is_skipped_next_time(self, monkeypatch):
        async def handler(kwargs):
            if kwargs["json"]["model"] == "model-one":
                return upstream_429()
            return ok_response()

        calls = patch_post(monkeypatch, handler)
        assert await client.complete("sys", [{"role": "user", "content": "hi"}]) == "hello"

        calls.clear()
        await client.complete("sys", [{"role": "user", "content": "hi"}])
        used = {c["json"]["model"] for c in calls}
        assert "model-one" not in used, "a cooling model was retried"

    async def test_dead_key_is_skipped_once_seen(self, monkeypatch):
        async def handler(kwargs):
            if kwargs["headers"]["Authorization"].endswith("key-a"):
                return FakeResponse(401, {"error": "no credit"})
            return ok_response()

        calls = patch_post(monkeypatch, handler)
        # Keys rotate per call, so run enough calls that key-a is definitely tried.
        for _ in range(3):
            await client.complete("sys", [{"role": "user", "content": "hi"}])
        assert any(c["headers"]["Authorization"].endswith("key-a") for c in calls)

        calls.clear()
        for _ in range(3):
            await client.complete("sys", [{"role": "user", "content": "hi"}])
        used = {c["headers"]["Authorization"] for c in calls}
        assert not any(a.endswith("key-a") for a in used), "a dead key was reused"

    async def test_all_models_cooling_means_zero_http(self, monkeypatch):
        """The main quota guard: once every model is known-down, stop calling out."""
        async def always_429(_kwargs):
            return upstream_429()

        calls = patch_post(monkeypatch, always_429)
        await client.complete("sys", [{"role": "user", "content": "hi"}], budget=20.0)
        assert calls, "the first call should have tried"

        calls.clear()
        started = time.monotonic()
        result = await client.complete("sys", [{"role": "user", "content": "hi"}])

        assert result is None
        assert calls == [], "every model was cooling but requests were still sent"
        assert time.monotonic() - started < 0.5, "fast-reject path was not fast"

    async def test_open_breaker_blocks_http_entirely(self, monkeypatch):
        calls = patch_post(monkeypatch, lambda _k: ok_response())
        for _ in range(health.BREAKER_TRIP_AFTER):
            health.record_total_failure()
        assert health.breaker_open(), "breaker did not trip"

        result = await client.complete("sys", [{"role": "user", "content": "hi"}])
        assert result is None
        assert calls == [], "breaker was open but HTTP requests were still made"

    async def test_success_resets_the_breaker(self, monkeypatch):
        async def handler(_kwargs):
            return ok_response()

        patch_post(monkeypatch, handler)
        health.record_total_failure()
        health.record_total_failure()
        await client.complete("sys", [{"role": "user", "content": "hi"}])
        assert not health.breaker_open()
        assert health.snapshot()["breaker_strikes"] == 0


class TestNoKeys:
    async def test_missing_keys_short_circuits(self, monkeypatch):
        monkeypatch.setattr(client, "_keys", lambda: [])
        calls = patch_post(monkeypatch, lambda _k: ok_response())
        assert await client.complete("sys", [{"role": "user", "content": "hi"}]) is None
        assert calls == []
