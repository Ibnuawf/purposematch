"""Tapping a suggested question sends it, exactly as if it had been typed.

The two failures that matter: sending twice from a double-tap, and a stale card
from an old chat firing its question into whatever conversation is live now.
"""

import pytest
import pytest_asyncio

from app.bot import keyboards
from app.bot.handlers import chat as chat_handlers
from app.core import background
from app.db.models import Category, Conversation
from app.services import chat as chat_service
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


class FakeCallback:
    """A CallbackQuery stand-in that records what the user was told."""

    def __init__(self, data, bot):
        self.data = data
        self.bot = bot
        self.answers: list[dict] = []
        self.message = FakeCallbackMessage(bot)

    async def answer(self, text="", **kwargs):
        self.answers.append({"text": text, **kwargs})

    @property
    def last_answer(self) -> str:
        return self.answers[-1]["text"] if self.answers else ""


class FakeCallbackMessage:
    def __init__(self, bot, reply_markup=None):
        self.bot = bot
        self.reply_markup = reply_markup
        self.answers: list[str] = []
        self.markup_edits: list = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)

    async def edit_reply_markup(self, reply_markup=None):
        self.markup_edits.append(reply_markup)
        self.reply_markup = reply_markup


@pytest_asyncio.fixture
async def matched(db, category, redis_client, fake_bot, make_user):
    a, b = await make_user(), await make_user()
    conv_id = await pairing.connect_pair(
        db, fake_bot, candidate(a), candidate(b), "coding-partner", 80.0, []
    )
    await background.drain()
    fake_bot.sent.clear()
    return a, b, conv_id


class TestOffer:
    @pytest.mark.asyncio
    async def test_the_questions_are_numbered_to_match_their_buttons(self, matched, fake_bot):
        _, _, conv_id = matched
        # The announcement was cleared by the fixture; rebuild what it showed.
        questions = await chat_service.offered_icebreakers(conv_id)
        assert questions, "the match card must remember what it offered"
        markup = keyboards.chat_actions_keyboard(
            conversation_id=conv_id, icebreaker_count=len(questions)
        )
        labels = [b.text for b in markup.inline_keyboard[0]]
        assert labels == [f"💡 Send {n}" for n in range(1, len(questions) + 1)]

    @pytest.mark.asyncio
    async def test_a_bare_keyboard_is_unchanged_by_the_new_options(self):
        """Existing callers must render byte-identically."""
        plain = keyboards.chat_actions_keyboard()
        data = [b.callback_data for row in plain.inline_keyboard for b in row]
        assert data == ["chat:ice", "chat:topic", "chat:timer", "chat:end", "chat:report"]


class TestSending:
    @pytest.mark.asyncio
    async def test_tapping_send_relays_the_question_to_the_partner(
        self, db, matched, fake_bot, redis_client
    ):
        a, b, conv_id = matched
        questions = await chat_service.offered_icebreakers(conv_id)
        call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
        profile = await db.get(__import__("app.db.models", fromlist=["Profile"]).Profile, a.id)

        await chat_handlers.cb_send_icebreaker(call, db, a, profile)

        delivered = [m for m in fake_bot.sent if m["chat_id"] == b.tg_id]
        assert len(delivered) == 1
        assert questions[0] in delivered[0]["text"]

    @pytest.mark.asyncio
    async def test_a_sent_icebreaker_counts_as_having_spoken(
        self, db, matched, fake_bot, redis_client
    ):
        """Otherwise the ghost check would close the match as a no-show."""
        from app.db.models import Profile

        a, _, conv_id = matched
        assert not await chat_service.has_spoken(conv_id, a.id)
        call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, a, await db.get(Profile, a.id))
        assert await chat_service.has_spoken(conv_id, a.id)

    @pytest.mark.asyncio
    async def test_it_counts_towards_the_conversation_message_total(
        self, db, matched, fake_bot, redis_client
    ):
        from app.db.models import Profile

        a, _, conv_id = matched
        call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, a, await db.get(Profile, a.id))
        conv = await db.get(Conversation, conv_id)
        assert (conv.messages_a or 0) + (conv.messages_b or 0) == 1

    @pytest.mark.asyncio
    async def test_the_same_button_tapped_twice_only_sends_once(
        self, db, matched, fake_bot, redis_client
    ):
        """The keyboard edit is not the guard — the second tap is already in flight."""
        from app.db.models import Profile

        a, b, conv_id = matched
        profile = await db.get(Profile, a.id)
        for _ in range(2):
            call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
            await chat_handlers.cb_send_icebreaker(call, db, a, profile)
        assert len([m for m in fake_bot.sent if m["chat_id"] == b.tg_id]) == 1

    @pytest.mark.asyncio
    async def test_both_send_buttons_disappear_after_one_is_used(
        self, db, matched, fake_bot, redis_client
    ):
        from app.db.models import Profile

        a, _, conv_id = matched
        call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, a, await db.get(Profile, a.id))
        markup = call.message.markup_edits[-1]
        assert not any(
            b.callback_data.startswith("ice:s:")
            for row in markup.inline_keyboard
            for b in row
        )


class TestRefusals:
    @pytest.mark.asyncio
    async def test_a_button_from_a_previous_conversation_is_refused(
        self, db, matched, fake_bot, redis_client
    ):
        """Without the conversation id in the callback this would fire an old
        question into whoever the user is talking to now."""
        from app.db.models import Profile

        a, b, conv_id = matched
        call = FakeCallback(f"ice:s:{conv_id + 999}:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, a, await db.get(Profile, a.id))
        assert "ended" in call.last_answer
        assert [m for m in fake_bot.sent if m["chat_id"] == b.tg_id] == []

    @pytest.mark.asyncio
    async def test_an_ai_chat_is_never_offered_send_buttons(
        self, db, category, redis_client, fake_bot, make_user
    ):
        from app.db.models import Profile

        user = await make_user()
        conv_id = await pairing.start_ai_chat(
            db, fake_bot, candidate(user), "coding-partner"
        )
        await background.drain()
        call = FakeCallback(f"ice:s:{conv_id}:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, user, await db.get(Profile, user.id))
        assert "type" in call.last_answer.lower()

    @pytest.mark.asyncio
    async def test_a_tap_with_no_active_chat_is_refused(
        self, db, redis_client, fake_bot, make_user
    ):
        from app.db.models import Profile

        user = await make_user()
        call = FakeCallback("ice:s:1:0", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, user, await db.get(Profile, user.id))
        assert "ended" in call.last_answer

    @pytest.mark.asyncio
    async def test_a_malformed_callback_is_ignored_quietly(
        self, db, redis_client, fake_bot, make_user
    ):
        from app.db.models import Profile

        user = await make_user()
        call = FakeCallback("ice:s:notanumber:x", fake_bot)
        await chat_handlers.cb_send_icebreaker(call, db, user, await db.get(Profile, user.id))
        assert call.last_answer == ""
