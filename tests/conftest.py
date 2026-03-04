import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db import models  # noqa: F401 — register tables


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    """Domain tests never touch Redis: cache misses + empty chat buffers."""

    async def _none(*args, **kwargs):
        return None

    async def _noop(*args, **kwargs):
        return None

    async def _empty(*args, **kwargs):
        return []

    import app.core.runtime_settings as rs
    import app.services.chat as chat

    monkeypatch.setattr(rs, "cache_get_json", _none)
    monkeypatch.setattr(rs, "cache_set_json", _noop)
    monkeypatch.setattr(rs, "cache_delete", _noop)
    monkeypatch.setattr(chat, "read_buffer", _empty)
    yield


@pytest_asyncio.fixture
async def redis_client():
    """Real Redis semantics in-memory, without touching a server."""
    import fakeredis.aioredis

    from app.core import cache

    previous = cache._redis
    cache._redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield cache._redis
    await cache._redis.aclose()
    cache._redis = previous


class SentMessage:
    """What `bot.send_message` hands back — just enough to remember its id."""

    _next_id = 1000

    def __init__(self, chat_id):
        SentMessage._next_id += 1
        self.message_id = SentMessage._next_id
        self.chat = type("Chat", (), {"id": chat_id})()


class FakeBot:
    """Records outbound messages so tests can assert on what a user actually saw."""

    def __init__(self):
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SentMessage(chat_id)

    async def send_chat_action(self, chat_id, action, **kwargs):
        return True

    async def edit_message_reply_markup(self, *, chat_id, message_id, reply_markup=None):
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id,
             "reply_markup": reply_markup, "text": None}
        )

    async def edit_message_text(self, text, *, chat_id, message_id, reply_markup=None):
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id,
             "reply_markup": reply_markup, "text": text}
        )

    def texts_to(self, chat_id) -> list[str]:
        return [m["text"] for m in self.sent if m["chat_id"] == chat_id]


@pytest.fixture
def fake_bot():
    return FakeBot()


@pytest_asyncio.fixture
async def make_user(db):
    from app.db.models import Profile, User

    counter = {"n": 0}

    async def _make(**kwargs):
        counter["n"] += 1
        user = User(tg_id=100000 + counter["n"], referral_code=f"code{counter['n']}", **kwargs)
        db.add(user)
        await db.flush()
        db.add(Profile(user_id=user.id, display_name=f"user{counter['n']}"))
        await db.flush()
        return user

    return _make
