"""Keep the long-running tasks running, and tell the truth about them.

The matchmaker, the scheduler and the polling loop are the product. Each one
already guards its own tick, but a failure *outside* the tick — the loop coro
itself raising, or returning early — kills the task silently: `asyncio` holds
the exception on a Task nobody awaits, `/healthz` keeps answering 200 because
the web server is fine, and the bot simply stops matching people. Nobody finds
out until a user complains.

So every such task is restarted here with backoff, and its state is published
so health checks can see it.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)

FIRST_DELAY = 1.0
MAX_DELAY = 60.0

_status: dict[str, dict] = {}


def status() -> dict[str, dict]:
    """Snapshot for /readyz and /metrics."""
    return {name: dict(state) for name, state in _status.items()}


def healthy() -> bool:
    return all(state["running"] for state in _status.values())


def reset() -> None:
    """Test hook — the registry is process-global."""
    _status.clear()


async def supervise(
    name: str,
    factory: Callable[[], Awaitable[None]],
    stop_event: asyncio.Event,
    *,
    first_delay: float = FIRST_DELAY,
    max_delay: float = MAX_DELAY,
) -> None:
    """Run `factory()` until `stop_event`, restarting it if it ever stops early."""
    state = _status.setdefault(
        name, {"running": False, "restarts": 0, "last_error": None, "started_at": None}
    )
    delay = first_delay
    while not stop_event.is_set():
        state["running"] = True
        state["started_at"] = time.time()
        try:
            await factory()
        except asyncio.CancelledError:
            # Shutdown, or the parent cancelling us. Never a restart.
            state["running"] = False
            raise
        except Exception as exc:
            state["last_error"] = f"{exc.__class__.__name__}: {exc}"
            log.exception("%s crashed", name)
        else:
            if stop_event.is_set():
                break
            # A worker loop only returns when stop_event is set. Returning
            # otherwise means it lost its loop, which is as fatal as raising.
            state["last_error"] = "returned unexpectedly"
            log.error("%s returned before shutdown was requested", name)

        state["running"] = False
        if stop_event.is_set():
            break
        state["restarts"] += 1
        log.warning("restarting %s in %.0fs (restart #%s)", name, delay, state["restarts"])
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except (TimeoutError, asyncio.TimeoutError):
            pass
        # Back off so a permanently broken dependency (bad token, dead Redis)
        # costs one attempt a minute instead of a hot loop against Telegram.
        delay = min(delay * 2, max_delay)

    state["running"] = False
    log.info("%s supervisor stopped", name)
