"""The three cards a user meets when they are *not* in a conversation:
the search card, the picker, and the idle-close notice.
"""

import pytest
import pytest_asyncio

from app.bot import keyboards
from app.bot.handlers import match as match_handlers
from app.db.models import Category
from app.services import keyboard_lifecycle as kb

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def category(db):
    cat = Category(slug="daily", name="Daily Conversation", icon="☕", sort_order=1)
    db.add(cat)
    await db.flush()
    return cat


class FakeTarget:
    """Stands in for the Message a handler answers or edits."""

    _next_id = 500

    def __init__(self, chat_id=1):
        FakeTarget._next_id += 1
        self.message_id = FakeTarget._next_id
        self.chat = type("Chat", (), {"id": chat_id})()
        self.answers: list[dict] = []
        self.edits: list[dict] = []
        self.edit_fails = False
        self.reply_markup = None

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})
        return FakeTarget(self.chat.id)

    async def edit_text(self, text, **kwargs):
        if self.edit_fails:
            raise RuntimeError("message is too old to edit")
        self.edits.append({"text": text, **kwargs})
        return self


async def start_search(db, user, category, target, *, edit=False):
    from app.db.models import Profile

    profile = await db.get(Profile, user.id)
    user.onboarded = True
    return await match_handlers.begin_search(
        db, user, profile, category, target=target, edit=edit
    )


class TestSearchCard:
    async def test_the_search_is_one_message_not_two(
        self, db, category, redis_client, make_user
    ):
        """The buttons must sit on the card whose text explains them."""
        target = FakeTarget()
        assert await start_search(db, await make_user(), category, target) is None
        assert len(target.answers) == 1

    async def test_it_says_what_it_does_and_carries_the_buttons(
        self, db, category, redis_client, make_user
    ):
        target = FakeTarget()
        await start_search(db, await make_user(), category, target)
        card = target.answers[0]
        assert "Searching for your ☕ Daily Conversation partner" in card["text"]
        assert "You're in the queue" in card["text"]
        assert "/cancel" in card["text"]
        # The promise that makes waiting bearable — losing it is a regression.
        assert "ping you" in card["text"]
        assert card["reply_markup"] is not None

    async def test_the_remembered_card_is_the_one_with_the_buttons(
        self, db, category, redis_client, make_user
    ):
        """Otherwise the match retires the wrong message and the ❌ stays live."""
        user = await make_user()
        target = FakeTarget()
        await start_search(db, user, category, target)
        stored = await redis_client.get(f"{kb.KB_KEY}{kb.queue_scope(user.id)}")
        assert stored is not None
        _, _, message_id = stored.rpartition(":")
        assert int(message_id) != target.message_id  # the answer, not the target

    async def test_the_deep_link_path_edits_instead_of_stacking(
        self, db, category, redis_client, make_user
    ):
        target = FakeTarget()
        await start_search(db, await make_user(), category, target, edit=True)
        assert len(target.edits) == 1
        assert target.answers == []

    async def test_a_failed_edit_still_shows_the_user_their_search(
        self, db, category, redis_client, make_user
    ):
        user = await make_user()
        target = FakeTarget()
        target.edit_fails = True
        await start_search(db, user, category, target, edit=True)
        assert len(target.answers) == 1
        # …and the fallback message is the one we remember.
        assert await redis_client.get(f"{kb.KB_KEY}{kb.queue_scope(user.id)}") is not None


class TestPicker:
    async def test_tapping_find_a_partner_replaces_the_card(
        self, db, category, redis_client, make_user
    ):
        target = FakeTarget()
        user = await make_user()
        user.onboarded = True
        await match_handlers.show_categories(target, db, user, edit=True)
        assert len(target.edits) == 1
        assert target.answers == []
        assert "What are you looking for" in target.edits[0]["text"]

    async def test_a_command_still_posts_a_new_message(
        self, db, category, redis_client, make_user
    ):
        target = FakeTarget()
        user = await make_user()
        user.onboarded = True
        await match_handlers.show_categories(target, db, user)
        assert len(target.answers) == 1
        assert target.edits == []

    async def test_an_unappable_edit_falls_back_to_a_new_message(
        self, db, category, redis_client, make_user
    ):
        target = FakeTarget()
        target.edit_fails = True
        user = await make_user()
        user.onboarded = True
        await match_handlers.show_categories(target, db, user, edit=True)
        assert len(target.answers) == 1

    async def test_the_rating_card_is_never_overwritten(self):
        """Editing it away would cost the user their chance to rate."""
        assert match_handlers._is_rating_card(
            type("M", (), {"reply_markup": keyboards.rating_keyboard(7)})()
        )

    async def test_an_ordinary_card_is_fair_game(self):
        assert not match_handlers._is_rating_card(
            type("M", (), {"reply_markup": keyboards.main_menu()})()
        )

    async def test_a_message_with_no_keyboard_is_fair_game(self):
        assert not match_handlers._is_rating_card(type("M", (), {"reply_markup": None})())


class TestIdleClose:
    async def test_the_notice_offers_a_way_back(self, redis_client):
        """A dead end with no button is where people leave."""
        markup = keyboards.jump_to_category("daily", "🔍 Find a new partner")
        assert markup.inline_keyboard[0][0].callback_data == "cat:daily"

    async def test_without_a_category_it_still_offers_the_picker(self):
        markup = keyboards.find_partner_keyboard()
        assert markup.inline_keyboard[0][0].callback_data == "menu:match"
