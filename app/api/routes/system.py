"""Health, readiness, and lightweight metrics."""

import time

from fastapi import APIRouter, Response
from sqlalchemy import text

from app.core import background, supervisor
from app.core.cache import get_redis
from app.db.session import get_engine
from app.services import queue as queue_service

router = APIRouter(tags=["system"])
_started = time.time()


@router.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "uptime_seconds": round(time.time() - _started, 1)}


@router.get("/readyz")
async def readyz(response: Response) -> dict:
    checks = {}
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {exc.__class__.__name__}"
    try:
        await get_redis().ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {exc.__class__.__name__}"
    # A process that answers HTTP while the matchmaker is dead is the worst
    # kind of green: nobody gets matched and no alarm fires. Workers count.
    workers = supervisor.status()
    for name, state in workers.items():
        checks[name] = "ok" if state["running"] else (state["last_error"] or "stopped")
    healthy = all(v == "ok" for v in checks.values())
    response.status_code = 200 if healthy else 503
    return {"status": "ok" if healthy else "degraded", "checks": checks}


@router.get("/metrics")
async def metrics() -> dict:
    return {
        "uptime_seconds": round(time.time() - _started, 1),
        "queues": await queue_service.queue_sizes(),
        "workers": supervisor.status(),
        "background_tasks": background.pending(),
    }
