"""The one-question profile editor.

The full form lives in the Mini App; the bot keeps only the field that moves
match quality. The dangerous part is the FSM state: while it is armed, it beats
the chat relay, so arming it at the wrong moment eats messages meant for a
partner.
"""

import pytest
import pytest_asyncio

from app.bot.handlers import start
from app.services import chat as chat_service


class FakeMessage:
    """Just enough Message for a handler: it records what it answered."""

    def __init__(self, text=""):
        self.text = text
        self.answers: list[dict] = []

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})

    @property
    def last(self) -> str:
        return self.answers[-1]["text"]


class FakeState:
    def __init__(self):
        self.state = None

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.state = None


@pytest_asyncio.fixture
async def actor(db, make_user):
    user = await make_user()
    from app.db.models import Profile

    profile = await db.get(Profile, user.id)
    return user, profile


class TestArming:
    @pytest.mark.asyncio
    async def test_profile_arms_the_editor_when_free(self, db, actor, redis_client):
        user, _ = actor
        message, state = FakeMessage(), FakeState()
        await start.cmd_profile(message, state, user)
        assert state.state == start.ProfileEdit.interests
        assert "comma-separated" in message.last

    @pytest.mark.asyncio
    async def test_profile_does_not_arm_the_editor_during_a_conversation(
        self, db, actor, redis_client
    ):
        """An armed state would swallow the user's next message to their partner."""
        user, _ = actor
        await chat_service.set_active(user.id, {"conversation_id": 1, "partner_id": 2})
        message, state = FakeMessage(), FakeState()
        await start.cmd_profile(message, state, user)
        assert state.state is None

    @pytest.mark.asyncio
    async def test_the_button_is_offered_either_way(self, db, actor, redis_client):
        user, _ = actor
        message, state = FakeMessage(), FakeState()
        await start.cmd_profile(message, state, user)
        button = message.answers[-1]["reply_markup"].inline_keyboard[0][0]
        assert button.web_app.url.endswith("?tab=profile")


class TestCapture:
    @pytest.mark.asyncio
    async def test_interests_are_lowercased_and_capped_at_fifteen(self, db, actor):
        user, profile = actor
        message = FakeMessage(", ".join(f"Thing{i}" for i in range(20)))
        await start.pe_interests(message, FakeState(), user, profile)
        assert len(profile.interests) == 15
        assert profile.interests[0] == "thing0"

    @pytest.mark.asyncio
    async def test_skip_leaves_existing_interests_untouched(self, db, actor):
        user, profile = actor
        profile.interests = ["chess"]
        await start.pe_interests(FakeMessage("skip"), FakeState(), user, profile)
        assert profile.interests == ["chess"]

    @pytest.mark.asyncio
    async def test_an_empty_list_keeps_the_user_in_the_state(self, db, actor):
        user, profile = actor
        profile.interests = ["chess"]
        state = FakeState()
        await state.set_state(start.ProfileEdit.interests)
        message = FakeMessage(" , , ")
        await start.pe_interests(message, state, user, profile)
        assert state.state == start.ProfileEdit.interests   # not cleared
        assert profile.interests == ["chess"]
        assert "at least one interest" in message.last

    @pytest.mark.asyncio
    async def test_a_successful_save_clears_the_state(self, db, actor):
        user, profile = actor
        state = FakeState()
        await state.set_state(start.ProfileEdit.interests)
        await start.pe_interests(FakeMessage("python, chess"), state, user, profile)
        assert state.state is None
        assert profile.interests == ["python", "chess"]

    @pytest.mark.asyncio
    async def test_a_non_text_message_does_not_fall_through_to_the_relay(self):
        message = FakeMessage()
        await start.pe_not_text(message)
        assert "as text" in message.last
