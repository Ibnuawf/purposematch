"""Keyboards are retired at the moment the state they describe changes.

The bug this prevents: a matched user still holding a live "❌ Cancel search",
or a finished conversation still offering "🚪 End chat".
"""

import pytest
import pytest_asyncio

from app.core import background
from app.db.models import Category
from app.services import chat as chat_service
from app.services import keyboard_lifecycle as kb
from app.services import pairing


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1)
    db.add(cat)
    await db.flush()
    return cat


def candidate(user, **extra):
    base = {
        "user_id": user.id, "tg_id": user.tg_id, "display_name": f"user{user.id}",
        "reputation": 100, "premium": False, "interests": [],
        "languages_spoken": [], "blocked": [],
    }
    base.update(extra)
    return base


class TestOnMatch:
    @pytest.mark.asyncio
    async def test_the_queue_card_is_replaced_when_a_match_arrives(
        self, db, category, redis_client, fake_bot, make_user
    ):
        a, b = await make_user(), await make_user()
        for user in (a, b):
            await kb.remember(kb.queue_scope(user.id), user.tg_id, 500 + user.id, kb.QUEUE_TTL)

        await pairing.connect_pair(
            db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()

        edited = {e["chat_id"]: e for e in fake_bot.edited}
        assert set(edited) == {a.tg_id, b.tg_id}
        # The old wording ("you're in the queue") is now false, so it goes too.
        assert all(e["text"] == "✅ Matched!" for e in edited.values())
        assert all(e["reply_markup"] is None for e in edited.values())

    @pytest.mark.asyncio
    async def test_the_match_card_is_remembered_for_later_retirement(
        self, db, category, redis_client, fake_bot, make_user
    ):
        a, b = await make_user(), await make_user()
        conv_id = await pairing.connect_pair(
            db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()
        assert await redis_client.get(f"{kb.KB_KEY}{kb.chat_scope(conv_id, a.id)}")


class TestOnEnd:
    @pytest.mark.asyncio
    async def test_the_match_keyboard_is_retired_when_the_conversation_ends(
        self, db, category, redis_client, fake_bot, make_user
    ):
        a, b = await make_user(), await make_user()
        conv_id = await pairing.connect_pair(
            db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()
        fake_bot.edited.clear()

        await chat_service.end_conversation(db, conv_id, "timeout", bot=fake_bot)
        await background.drain()

        assert {e["chat_id"] for e in fake_bot.edited} == {a.tg_id, b.tg_id}
        assert all(e["reply_markup"] is None for e in fake_bot.edited)

    @pytest.mark.asyncio
    async def test_ending_without_a_bot_still_tears_down_state(
        self, db, category, redis_client, fake_bot, make_user
    ):
        """`bot` is optional so every existing caller keeps working untouched."""
        a, b = await make_user(), await make_user()
        conv_id = await pairing.connect_pair(
            db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()

        await chat_service.end_conversation(db, conv_id, "timeout")
        assert await chat_service.get_active(a.id) is None

    @pytest.mark.asyncio
    async def test_a_failed_edit_does_not_stop_the_conversation_ending(
        self, db, category, redis_client, make_user
    ):
        """Teardown must never abort: a half-cleared chat:active would be
        re-processed by the scheduler on every tick, forever."""
        from aiogram.exceptions import TelegramForbiddenError

        class BlockedBot:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat_id, text, **kwargs):
                from tests.conftest import SentMessage

                self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
                return SentMessage(chat_id)

            async def edit_message_reply_markup(self, **kwargs):
                raise TelegramForbiddenError(method=None, message="bot was blocked")

            async def edit_message_text(self, *args, **kwargs):
                raise TelegramForbiddenError(method=None, message="bot was blocked")

        bot = BlockedBot()
        a, b = await make_user(), await make_user()
        conv_id = await pairing.connect_pair(
            db, bot, candidate(a), candidate(b), "coding-partner", 80.0, []
        )
        await background.drain()

        conv = await chat_service.end_conversation(db, conv_id, "timeout", bot=bot)
        await background.drain()

        assert conv.ended_at is not None
        assert await chat_service.get_active(a.id) is None
        assert await chat_service.get_active(b.id) is None
