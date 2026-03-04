"""The bot's failure behaviour: nobody is left staring at a spinner, and a
dead worker is visible instead of silently green."""

import asyncio
import types

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.bot import errors
from app.core import supervisor

pytestmark = pytest.mark.asyncio


# ── fakes ───────────────────────────────────────────────────────────────────

class FakeCall:
    def __init__(self, user_id=7, chat_id=7, data="chat:end"):
        self.data = data
        self.from_user = types.SimpleNamespace(id=user_id)
        self.message = types.SimpleNamespace(chat=types.SimpleNamespace(id=chat_id))
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))


class FakeMessage:
    def __init__(self, user_id=7, chat_id=7, text="hello"):
        self.text = text
        self.from_user = types.SimpleNamespace(id=user_id)
        self.chat = types.SimpleNamespace(id=chat_id)


def event(*, call=None, message=None, exc=None, update_id=1):
    update = types.SimpleNamespace(
        update_id=update_id, callback_query=call, message=message
    )
    return types.SimpleNamespace(update=update, exception=exc or RuntimeError("boom"))


# ── the error handler ───────────────────────────────────────────────────────

class TestErrorHandler:
    async def test_a_failed_button_tap_gets_an_answer_not_a_spinner(self, fake_bot):
        call = FakeCall()
        assert await errors.on_error(event(call=call), fake_bot) is True
        assert call.answers == [(errors.APOLOGY, True)]
        # Answered on the callback itself — a second message would be noise.
        assert fake_bot.sent == []

    async def test_a_failed_command_gets_a_reply(self, fake_bot):
        await errors.on_error(event(message=FakeMessage(chat_id=42)), fake_bot)
        assert fake_bot.texts_to(42) == [errors.APOLOGY]

    async def test_the_handler_always_swallows_so_polling_survives(self, fake_bot):
        # No message and no callback: nothing to apologise to, still handled.
        assert await errors.on_error(event(), fake_bot) is True
        assert fake_bot.sent == []

    async def test_a_broken_apology_does_not_escape(self):
        class ExplodingBot:
            async def send_message(self, *a, **k):
                raise RuntimeError("telegram is down")

        assert await errors.on_error(event(message=FakeMessage()), ExplodingBot()) is True

    @pytest.mark.parametrize(
        "exc",
        [
            TelegramForbiddenError(method=None, message="bot was blocked by the user"),
            TelegramBadRequest(method=None, message="query is too old"),
            TelegramBadRequest(method=None, message="message is not modified"),
        ],
    )
    async def test_expected_races_are_not_apologised_for(self, fake_bot, exc):
        call = FakeCall()
        await errors.on_error(event(call=call, exc=exc), fake_bot)
        assert call.answers == []

    async def test_a_real_telegram_bug_is_still_reported(self, fake_bot):
        exc = TelegramBadRequest(method=None, message="can't parse entities")
        call = FakeCall()
        await errors.on_error(event(call=call, exc=exc), fake_bot)
        assert call.answers == [(errors.APOLOGY, True)]

    async def test_a_crash_loop_does_not_become_a_message_flood(self, fake_bot, redis_client):
        msg = FakeMessage(chat_id=99)
        for _ in range(10):
            await errors.on_error(event(message=msg), fake_bot)
        assert len(fake_bot.texts_to(99)) == errors.APOLOGY_LIMIT

    async def test_without_redis_the_user_is_still_told(self, fake_bot):
        """The limiter fails open — an outage must not also cost us the apology."""
        for _ in range(4):
            await errors.on_error(event(message=FakeMessage(chat_id=5)), fake_bot)
        assert len(fake_bot.texts_to(5)) == 4

    async def test_one_user_flooding_does_not_silence_another(self, fake_bot, redis_client):
        for _ in range(10):
            await errors.on_error(event(message=FakeMessage(user_id=1, chat_id=1)), fake_bot)
        await errors.on_error(event(message=FakeMessage(user_id=2, chat_id=2)), fake_bot)
        assert fake_bot.texts_to(2) == [errors.APOLOGY]


# ── the supervisor ──────────────────────────────────────────────────────────

class TestSupervisor:
    @pytest.fixture(autouse=True)
    def _clean(self):
        supervisor.reset()
        yield
        supervisor.reset()

    async def test_a_crashing_worker_is_restarted(self):
        stop = asyncio.Event()
        runs = {"n": 0}

        async def worker():
            runs["n"] += 1
            if runs["n"] < 3:
                raise RuntimeError("tick exploded")
            stop.set()

        await supervisor.supervise("w", worker, stop, first_delay=0, max_delay=0)
        assert runs["n"] == 3
        assert supervisor.status()["w"]["restarts"] == 2

    async def test_a_worker_that_returns_early_is_also_restarted(self):
        """Returning without a stop request means it lost its loop."""
        stop = asyncio.Event()
        runs = {"n": 0}

        async def worker():
            runs["n"] += 1
            if runs["n"] >= 2:
                stop.set()

        await supervisor.supervise("w", worker, stop, first_delay=0, max_delay=0)
        assert runs["n"] == 2
        assert supervisor.status()["w"]["last_error"] == "returned unexpectedly"

    async def test_a_clean_shutdown_is_not_a_restart(self):
        stop = asyncio.Event()

        async def worker():
            await stop.wait()

        task = asyncio.create_task(supervisor.supervise("w", worker, stop, first_delay=0))
        await asyncio.sleep(0)
        stop.set()
        await task
        assert supervisor.status()["w"]["restarts"] == 0
        assert supervisor.status()["w"]["last_error"] is None

    async def test_cancellation_is_never_treated_as_a_crash(self):
        stop = asyncio.Event()
        runs = {"n": 0}

        async def worker():
            runs["n"] += 1
            await asyncio.sleep(60)

        task = asyncio.create_task(supervisor.supervise("w", worker, stop, first_delay=0))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runs["n"] == 1
        assert supervisor.status()["w"]["running"] is False

    async def test_backoff_grows_so_a_broken_dependency_is_not_hammered(self):
        stop = asyncio.Event()
        waits: list[float] = []
        real_wait_for = asyncio.wait_for

        async def spy(aw, timeout):
            waits.append(timeout)
            if len(waits) >= 3:
                stop.set()
            return await real_wait_for(aw, 0.001)

        async def worker():
            raise RuntimeError("nope")

        import app.core.supervisor as mod

        original = mod.asyncio.wait_for
        mod.asyncio.wait_for = spy
        try:
            await supervisor.supervise("w", worker, stop, first_delay=1, max_delay=4)
        finally:
            mod.asyncio.wait_for = original
        assert waits == [1, 2, 4]

    async def test_health_reflects_a_dead_worker(self):
        stop = asyncio.Event()

        async def worker():
            await stop.wait()

        task = asyncio.create_task(supervisor.supervise("w", worker, stop, first_delay=0))
        await asyncio.sleep(0.01)
        assert supervisor.healthy() is True
        stop.set()
        await task
        assert supervisor.healthy() is False

    async def test_nothing_registered_is_healthy(self):
        assert supervisor.healthy() is True
