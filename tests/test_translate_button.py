"""Translation as a contextual button.

Turning a command into a one-tap button changes its cost profile: the
translation cache keys on a hash of the message text, so hit rate is near zero
and every call is real paid HTTP. The rate limit is the point of this file.
"""

import pytest
import pytest_asyncio

from app.bot import keyboards
from app.bot.handlers import chat as chat_handlers
from app.db.models import Profile
from app.services import chat as chat_service


@pytest_asyncio.fixture
async def speaker(db, make_user):
    user = await make_user()
    profile = await db.get(Profile, user.id)
    profile.languages_spoken = ["amharic"]
    await db.flush()
    return user, profile


@pytest.fixture
def no_ai(monkeypatch):
    """Count translation calls without touching the network."""
    calls = []

    async def fake_translate(text, target):
        calls.append({"text": text, "target": target})
        return f"[{target}] {text}"

    from app.services.ai import suggestions

    monkeypatch.setattr(suggestions, "translate", fake_translate)
    return calls


class TestButtonPlacement:
    def test_the_button_appears_only_when_asked_for(self):
        with_it = keyboards.chat_actions_keyboard(translate=True)
        without = keyboards.chat_actions_keyboard()
        data = lambda m: [b.callback_data for row in m.inline_keyboard for b in row]  # noqa: E731
        assert "chat:tr" in data(with_it)
        assert "chat:tr" not in data(without)


class TestSharedPath:
    @pytest.mark.asyncio
    async def test_it_translates_the_partners_last_message(
        self, db, speaker, redis_client, no_ai
    ):
        user, profile = speaker
        await redis_client.set(f"{chat_handlers.LAST_MSG_KEY}{user.id}", "hello there")
        out = await chat_handlers._translate_last(db, user, profile)
        assert "hello there" in out
        assert no_ai[0]["target"] == "amharic"

    @pytest.mark.asyncio
    async def test_no_partner_message_yet_says_so(self, db, speaker, redis_client, no_ai):
        user, profile = speaker
        out = await chat_handlers._translate_last(db, user, profile)
        assert "No partner message" in out
        assert no_ai == []

    @pytest.mark.asyncio
    async def test_the_button_and_the_command_share_one_code_path(
        self, db, speaker, redis_client, no_ai, fake_bot
    ):
        """Two entry points, one behaviour — that is why the body was extracted."""
        user, profile = speaker
        await redis_client.set(f"{chat_handlers.LAST_MSG_KEY}{user.id}", "salve")

        class FakeMessage:
            def __init__(self):
                self.answers = []

            async def answer(self, text, **kwargs):
                self.answers.append(text)

        message = FakeMessage()
        await chat_handlers.cmd_translate(message, db, user, profile)
        first = message.answers[-1]

        # Same user, same source text — the rate limit still has room for one more.
        message2 = FakeMessage()
        await chat_handlers.cmd_translate(message2, db, user, profile)
        assert message2.answers[-1] == first


class TestCost:
    @pytest.mark.asyncio
    async def test_a_sixth_translation_in_a_minute_is_refused(
        self, db, speaker, redis_client, no_ai
    ):
        user, profile = speaker
        await redis_client.set(f"{chat_handlers.LAST_MSG_KEY}{user.id}", "text to translate")
        for _ in range(5):
            await chat_handlers._translate_last(db, user, profile)
        out = await chat_handlers._translate_last(db, user, profile)
        assert "Give it a moment" in out
        assert len(no_ai) == 5   # the sixth never reached the AI

    @pytest.mark.asyncio
    async def test_having_nothing_to_translate_does_not_burn_the_limit(
        self, db, speaker, redis_client, no_ai
    ):
        """The limit sits after the lookup, so an empty inbox costs nothing."""
        user, profile = speaker
        for _ in range(10):
            await chat_handlers._translate_last(db, user, profile)

        await redis_client.set(f"{chat_handlers.LAST_MSG_KEY}{user.id}", "now there is one")
        out = await chat_handlers._translate_last(db, user, profile)
        assert "now there is one" in out


class TestHint:
    @pytest.mark.asyncio
    async def test_the_hint_points_at_the_button_not_the_command(
        self, db, redis_client, fake_bot, make_user
    ):
        from app.core import background
        from app.db.models import Category
        from app.services import pairing

        db.add(Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1))
        await db.flush()
        a, b = await make_user(), await make_user()

        def candidate(user, langs):
            return {
                "user_id": user.id, "tg_id": user.tg_id, "display_name": f"user{user.id}",
                "reputation": 100, "premium": False, "interests": [],
                "languages_spoken": langs, "blocked": [],
            }

        await pairing.connect_pair(
            db, fake_bot,
            candidate(a, ["amharic"]), candidate(b, ["english"]),
            "coding-partner", 80.0, [],
        )
        await background.drain()

        announcement = [m for m in fake_bot.sent if m["chat_id"] == a.tg_id][0]
        assert "tap below" in announcement["text"]
        assert "/translate" not in announcement["text"]
        data = [
            btn.callback_data
            for row in announcement["reply_markup"].inline_keyboard
            for btn in row
        ]
        assert "chat:tr" in data

    @pytest.mark.asyncio
    async def test_a_shared_language_means_no_translate_button(
        self, db, redis_client, fake_bot, make_user
    ):
        from app.core import background
        from app.db.models import Category
        from app.services import pairing

        db.add(Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1))
        await db.flush()
        a, b = await make_user(), await make_user()

        def candidate(user):
            return {
                "user_id": user.id, "tg_id": user.tg_id, "display_name": f"user{user.id}",
                "reputation": 100, "premium": False, "interests": [],
                "languages_spoken": ["english"], "blocked": [],
            }

        await pairing.connect_pair(
            db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()

        announcement = [m for m in fake_bot.sent if m["chat_id"] == a.tg_id][0]
        data = [
            btn.callback_data
            for row in announcement["reply_markup"].inline_keyboard
            for btn in row
        ]
        assert "chat:tr" not in data
