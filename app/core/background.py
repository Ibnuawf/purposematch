"""Safe fire-and-forget tasks.

`asyncio.create_task` alone is not enough: the event loop only keeps a weak
reference, so a task with no strong reference can be garbage-collected
mid-flight, and nothing drains it on shutdown. Everything spawned here is held
in a set, capped, logged on failure, and drained when the app stops.
"""

import asyncio
import logging
from collections.abc import Coroutine

log = logging.getLogger(__name__)

MAX_BACKGROUND_TASKS = 200
_tasks: set[asyncio.Task] = set()


def spawn(coro: Coroutine, *, name: str) -> bool:
    """Run `coro` detached. Returns False (and closes it) if we're over the cap."""
    if len(_tasks) >= MAX_BACKGROUND_TASKS:
        coro.close()
        log.warning("background task %s dropped — %s already running", name, len(_tasks))
        return False
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_reap)
    return True


def _reap(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("background task %s failed: %r", task.get_name(), exc)


async def drain(timeout: float = 5.0) -> None:
    """Give in-flight tasks a moment to finish, then cancel the stragglers."""
    if not _tasks:
        return
    pending = set(_tasks)
    done, still_running = await asyncio.wait(pending, timeout=timeout)
    for task in still_running:
        task.cancel()
    if still_running:
        await asyncio.gather(*still_running, return_exceptions=True)
    log.info("background: drained %s task(s), cancelled %s", len(done), len(still_running))


def pending() -> int:
    return len(_tasks)
