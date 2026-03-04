from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.redis import RedisStorage

from app.config import get_settings
from app.core.cache import get_redis

_bot: Bot | None = None
_dp: Dispatcher | None = None
_bot_username: str | None = None


def get_bot() -> Bot:
    global _bot
    if _bot is None:
        _bot = Bot(
            token=get_settings().bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
    return _bot


async def get_bot_username() -> str | None:
    """Bot @username, resolved once per process. None if Telegram is unreachable."""
    global _bot_username
    if _bot_username is None:
        try:
            _bot_username = (await get_bot().get_me()).username
        except Exception:  # network hiccup — callers fall back gracefully
            return None
    return _bot_username


def get_dispatcher() -> Dispatcher:
    global _dp
    if _dp is None:
        from app.bot import errors
        from app.bot.handlers import chat, match, misc, start
        from app.bot.middlewares import UserContextMiddleware

        _dp = Dispatcher(storage=RedisStorage(get_redis()))
        errors.register(_dp)
        _dp.message.middleware(UserContextMiddleware())
        _dp.callback_query.middleware(UserContextMiddleware())
        # Order matters: commands/flows first, plain-text relay last.
        _dp.include_router(start.router)
        _dp.include_router(match.router)
        _dp.include_router(misc.router)
        _dp.include_router(chat.router)
    return _dp
