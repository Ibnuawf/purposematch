"""Which models and keys are currently usable — the quota saver.

Free OpenRouter models are frequently rate-limited. Without memory, every call
re-discovers that from scratch, burning both time and free quota. This module
remembers what just failed and for how long to avoid it.

State is process-local (plain dicts + ``time.monotonic()``): the deployment uses
fakeredis, which is itself per-process and dies on restart, so Redis would buy
nothing here — and keeping it synchronous means the fast-reject path does zero
I/O. If the app is ever run with multiple workers, promote ``_model_until`` and
``_key_until`` to Redis hashes; these signatures are designed not to change.
"""

import hashlib
import logging
import time

log = logging.getLogger(__name__)

# ── Cooldowns (seconds) ─────────────────────────────────────────────────────
MODEL_COOLDOWN_UPSTREAM_429 = 300    # ":free pool saturated" — everyone is hitting it
MODEL_COOLDOWN_GONE = 86_400         # 404 / no longer a valid model
MODEL_COOLDOWN_SERVER = 90           # 5xx / 529
MODEL_COOLDOWN_SLOW = 120            # read timeout
MODEL_COOLDOWN_EMPTY = 180           # HTTP 200 with blank content

KEY_COOLDOWN_DEAD = 3_600            # 401 / 402 — invalid key or no credit
KEY_COOLDOWN_RATE = 60               # 429 attributed to the key, not upstream
KEY_COOLDOWN_NETWORK = 30            # connect error / connect timeout

# ── Circuit breaker ─────────────────────────────────────────────────────────
BREAKER_TRIP_AFTER = 3               # consecutive total-exhaustion outcomes
BREAKER_STEPS = (120, 300, 600, 900)  # escalating open duration
PROBE_INTERVAL = 300                 # min seconds between half-open probes

_model_until: dict[str, float] = {}
_key_until: dict[str, float] = {}
_key_cursor = 0
_breaker_until = 0.0
_breaker_strikes = 0
_last_probe = 0.0
_rejected_since_probe = 0


def key_id(key: str) -> str:
    """Stable, non-reversible handle for a key — raw keys are never logged."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def healthy_models(all_models: list[str]) -> list[str]:
    now = time.monotonic()
    return [m for m in all_models if _model_until.get(m, 0.0) <= now]


def healthy_keys(all_keys: list[str]) -> list[str]:
    now = time.monotonic()
    return [k for k in all_keys if _key_until.get(key_id(k), 0.0) <= now]


def penalise_model(model_id: str, seconds: int, reason: str) -> None:
    _model_until[model_id] = time.monotonic() + seconds
    log.info("ai: model %s cooling %ss (%s)", model_id, seconds, reason)


def penalise_key(key: str, seconds: int, reason: str) -> None:
    _key_until[key_id(key)] = time.monotonic() + seconds
    log.info("ai: key %s cooling %ss (%s)", key_id(key), seconds, reason)


def next_key_offset() -> int:
    """Advance once per logical call — never on failure, so concurrent callers
    cannot skew each other's rotation (the old shared ``_key_index`` bug)."""
    global _key_cursor
    _key_cursor += 1
    return _key_cursor


def breaker_open() -> bool:
    return time.monotonic() < _breaker_until


def note_rejected() -> None:
    """Record that real demand was turned away while degraded."""
    global _rejected_since_probe
    _rejected_since_probe += 1


def probe_allowed() -> bool:
    """One recovery probe per PROBE_INTERVAL, and only if demand exists.

    Gating on real demand means an idle bot in a degraded state makes zero API
    calls — recovery costs at most one call per interval, and only when someone
    actually wanted an answer.
    """
    global _last_probe, _rejected_since_probe
    if _rejected_since_probe <= 0:
        return False
    if time.monotonic() - _last_probe < PROBE_INTERVAL:
        return False
    _last_probe = time.monotonic()
    _rejected_since_probe = 0
    return True


def soonest_model(all_models: list[str]) -> str | None:
    """The model whose cooldown expires first — the one worth probing."""
    if not all_models:
        return None
    return min(all_models, key=lambda m: _model_until.get(m, 0.0))


def record_success() -> None:
    global _breaker_strikes, _breaker_until
    _breaker_strikes = 0
    _breaker_until = 0.0


def record_total_failure() -> None:
    global _breaker_strikes, _breaker_until
    _breaker_strikes += 1
    if _breaker_strikes >= BREAKER_TRIP_AFTER:
        step = min(_breaker_strikes - BREAKER_TRIP_AFTER, len(BREAKER_STEPS) - 1)
        _breaker_until = time.monotonic() + BREAKER_STEPS[step]
        log.warning(
            "ai: circuit breaker open for %ss after %s consecutive failures",
            BREAKER_STEPS[step], _breaker_strikes,
        )


def snapshot() -> dict:
    """Admin diagnostics — why is the AI quiet right now?"""
    now = time.monotonic()
    return {
        "breaker_open": breaker_open(),
        "breaker_seconds_left": max(0, round(_breaker_until - now)),
        "breaker_strikes": _breaker_strikes,
        "cooling_models": {
            m: round(until - now) for m, until in _model_until.items() if until > now
        },
        "cooling_keys": {
            k: round(until - now) for k, until in _key_until.items() if until > now
        },
        "rejected_since_probe": _rejected_since_probe,
    }


def reset() -> None:
    """Test hook."""
    global _key_cursor, _breaker_until, _breaker_strikes, _last_probe, _rejected_since_probe
    _model_until.clear()
    _key_until.clear()
    _key_cursor = 0
    _breaker_until = 0.0
    _breaker_strikes = 0
    _last_probe = 0.0
    _rejected_since_probe = 0
