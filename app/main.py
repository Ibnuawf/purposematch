"""Application entrypoint.

One process serves everything: FastAPI (Mini App API + Admin API + static
frontends + Telegram webhook) plus the bot (polling in dev) and the two
background workers. Graceful shutdown drains workers before closing pools.

Run:  uvicorn app.main:app --host 0.0.0.0 --port 8080
  or: python -m app.main
"""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.api.routes import admin as admin_routes
from app.api.routes import miniapp as miniapp_routes
from app.api.routes import system as system_routes
from app.bot.loader import get_bot, get_dispatcher
from app.config import get_settings
from app.core import background, supervisor
from app.core.cache import close_redis
from app.services import conversation_backup, queue_backup
from app.services.ai.client import close_ai_client
from app.db.base import Base
from app.db.session import db_session, dispose_engine, get_engine
from app.logging_setup import setup_logging
from app.workers.matchmaker import run_matchmaker
from app.workers.scheduler import run_scheduler

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent

_stop_event = asyncio.Event()
_tasks: list[asyncio.Task] = []


async def _init_database() -> None:
    """Create schema if missing (Alembic owns real migrations) and seed."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all won't add an index to an already-existing table, and this
        # one backs an aggregate run on every Home screen load.
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_ratings_rated_id ON ratings (rated_id)")
        )
    from app.db.seed import seed

    async with db_session() as session:
        await seed(session)


# Only the verbs. Every other handler still responds when typed — /profile,
# /invite, /premium, /cancel, /report, /block, /mute, /appeal, /translate,
# /reveal — but the menu is for the things you do in the moment. Everything
# else is one tap away in the Mini App.
BOT_COMMANDS = [
    ("match", "Find a partner by purpose"),
    ("practice", "Warm up with an AI partner"),
    ("end", "Leave the current conversation"),
    ("favourites", "Invite a favourite partner to chat"),
    ("help", "All commands"),
]


async def _publish_commands(bot) -> None:
    """Populate Telegram's command menu — the bot's main discovery surface."""
    from aiogram.types import BotCommand

    try:
        await bot.set_my_commands(
            [BotCommand(command=c, description=d) for c, d in BOT_COMMANDS]
        )
    except Exception:
        log.warning("could not publish bot commands", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level, settings.env)
    await _init_database()

    bot = get_bot()
    dp = get_dispatcher()

    if settings.bot_mode == "webhook":
        await bot.set_webhook(
            settings.webhook_url,
            secret_token=settings.webhook_secret,
            drop_pending_updates=False,
            allowed_updates=dp.resolve_used_update_types(),
        )
        log.info("webhook set to %s", settings.webhook_url)
    else:
        await bot.delete_webhook(drop_pending_updates=False)
        _tasks.append(
            asyncio.create_task(
                supervisor.supervise(
                    "polling",
                    lambda: dp.start_polling(bot, handle_signals=False),
                    _stop_event,
                )
            )
        )
        log.info("bot polling started")

    await _publish_commands(bot)

    # Redis is in-process here, so neither the queue nor the live conversation
    # state survives a restart on its own. Settle both before the matchmaker
    # starts ticking.
    #
    # Conversations first: an orphaned row bars its two users from matching, and
    # the matchmaker does not re-check that when it pairs from the queue. Restore
    # anyone into the queue before closing those rows and the very first tick
    # could match someone who is still, on paper, mid-conversation.
    async with db_session() as session:
        await conversation_backup.reconcile(session, bot)
        await queue_backup.restore(session)

    _tasks.append(
        asyncio.create_task(
            supervisor.supervise("matchmaker", lambda: run_matchmaker(bot, _stop_event), _stop_event)
        )
    )
    _tasks.append(
        asyncio.create_task(
            supervisor.supervise("scheduler", lambda: run_scheduler(bot, _stop_event), _stop_event)
        )
    )

    yield

    log.info("shutting down…")
    _stop_event.set()
    if settings.bot_mode != "webhook":
        await dp.stop_polling()
    for task in _tasks:
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    await background.drain()          # background tasks touch Redis — drain first

    # Last chance to save whoever is still waiting, while Redis is still alive.
    try:
        async with db_session() as session:
            saved = await queue_backup.save(session)
        log.info("queue snapshot on shutdown: %s waiting", saved)
    except Exception:
        log.exception("could not persist the queue on shutdown")
    await close_ai_client()
    await bot.session.close()
    await close_redis()
    await dispose_engine()
    log.info("bye")


app = FastAPI(
    title="PurposeMatch API",
    version="1.0.0",
    description="Anonymous purpose-based human matching platform on Telegram.",
    lifespan=lifespan,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.public_base_url, "https://web.telegram.org"],
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def secure_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self' https://telegram.org; "
        "script-src 'self' 'unsafe-inline' https://telegram.org; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'",
    )
    return response


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# Telegram webhook (used when BOT_MODE=webhook)
@app.post(settings.webhook_path, include_in_schema=False)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if x_telegram_bot_api_secret_token != get_settings().webhook_secret:
        raise HTTPException(403, "Bad secret")

    # Telegram redelivers any update we do not 2xx, and it will not send the
    # next update for a chat until this one is answered. So never let handler
    # work decide the response: a slow handler must not stall the stream, and
    # a raising one must not cause a redelivery that runs its side effects
    # twice (two matches, two charges, two messages).
    try:
        update = Update.model_validate(await request.json())
    except Exception:
        log.warning("undecodable update on the webhook", exc_info=True)
        return {"ok": True}  # a retry cannot fix malformed input

    if not background.spawn(
        get_dispatcher().feed_update(get_bot(), update),
        name=f"update:{update.update_id}",
    ):
        # Over the in-flight cap. 503 is honest backpressure: Telegram holds
        # the update and retries it rather than us dropping it on the floor.
        raise HTTPException(503, "Overloaded")
    return {"ok": True}


app.include_router(system_routes.router)
app.include_router(miniapp_routes.router)
app.include_router(admin_routes.router)

# Static frontends
webapp_dir = ROOT / "webapp"
admin_dir = ROOT / "admin"
if webapp_dir.exists():
    app.mount("/webapp", StaticFiles(directory=str(webapp_dir), html=True), name="webapp")
if admin_dir.exists():
    app.mount("/admin", StaticFiles(directory=str(admin_dir), html=True), name="admin")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.api_host,
        port=settings.api_port,
        log_level=settings.log_level.lower(),
    )
