"""First contact: what a brand-new user actually receives on /start.

Three notifications in a row, before the user has done anything, reads as spam
and buries the buttons. The count is the behaviour under test.
"""

import pytest
import pytest_asyncio

from app.bot.handlers import start as start_handlers
from app.db.models import Category, Profile

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="daily", name="Daily Conversation", icon="☕", sort_order=1)
    db.add(cat)
    await db.flush()
    return cat


class FakeState:
    def __init__(self):
        self.cleared = False

    async def clear(self):
        self.cleared = True


class FakeMessage:
    def __init__(self, first_name="Sam"):
        self.answers: list[dict] = []
        self.from_user = type("U", (), {"first_name": first_name})()

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})
        return type("M", (), {"message_id": 1, "chat": type("C", (), {"id": 1})()})()


def command(args=None):
    return type("Cmd", (), {"args": args})()


async def run_start(db, user, profile, *, args=None, first_name="Sam"):
    message = FakeMessage(first_name)
    await start_handlers.cmd_start(
        message, command(args), FakeState(), db, user, profile
    )
    return message


async def newcomer(db, make_user):
    user = await make_user()
    user.onboarded = False
    return user, await db.get(Profile, user.id)


class TestFirstStart:
    async def test_a_new_user_gets_exactly_one_message(
        self, db, category, redis_client, make_user
    ):
        user, profile = await newcomer(db, make_user)
        message = await run_start(db, user, profile)
        assert len(message.answers) == 1

    async def test_that_one_message_still_says_everything(
        self, db, category, redis_client, make_user
    ):
        user, profile = await newcomer(db, make_user)
        text = (await run_start(db, user, profile)).answers[0]["text"]
        assert "Welcome to PurposeMatch" in text        # the greeting
        assert "anonymous" in text                       # the privacy promise
        assert "chatting in seconds" in text             # the nudge
        assert "What are you looking for" in text        # the picker header

    async def test_the_buttons_ride_on_it(
        self, db, category, redis_client, make_user
    ):
        """A welcome with no categories attached is a dead end."""
        user, profile = await newcomer(db, make_user)
        message = await run_start(db, user, profile)
        markup = message.answers[0]["reply_markup"]
        assert markup is not None
        assert any(
            b.callback_data == "cat:daily" for row in markup.inline_keyboard for b in row
        )

    async def test_onboarding_completes(self, db, category, redis_client, make_user):
        user, profile = await newcomer(db, make_user)
        profile.display_name = None
        await run_start(db, user, profile, first_name="Sam")
        assert user.onboarded is True
        assert profile.display_name == "Sam"


class TestReturningUser:
    async def test_a_returning_user_is_not_re_onboarded(
        self, db, category, redis_client, make_user
    ):
        user = await make_user()
        user.onboarded = True
        profile = await db.get(Profile, user.id)
        profile.display_name = "Sam"
        message = await run_start(db, user, profile)
        assert len(message.answers) == 1
        assert "Welcome back" in message.answers[0]["text"]
        assert "Welcome to PurposeMatch" not in message.answers[0]["text"]
