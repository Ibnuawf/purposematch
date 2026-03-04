"""The (text, markup) builders shared by the bot and the hand-off endpoint.

Splitting these out of the handlers is what makes the user-facing copy testable
without stubbing a Telegram Message.
"""

import pytest
import pytest_asyncio

from app.bot.handlers.match import categories_message
from app.db.models import Category
from app.services import chat as chat_service
from app.services import queue as queue_service


@pytest_asyncio.fixture
async def categories(db):
    db.add(Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1))
    db.add(Category(slug="book-club", name="Book Club", icon="📚", sort_order=2))
    await db.flush()


async def queue_up(make_user, slug, count):
    for _ in range(count):
        user = await make_user()
        await queue_service.enqueue(slug, {"user_id": user.id, "tg_id": user.tg_id})


class TestCategoryPicker:
    @pytest.mark.asyncio
    async def test_an_empty_queue_makes_no_claim_about_who_is_waiting(
        self, db, categories, redis_client, make_user
    ):
        text, markup = await categories_message(db, await make_user())
        assert "searching right now" not in text
        assert markup is not None

    @pytest.mark.asyncio
    async def test_it_counts_everyone_searching_across_categories(
        self, db, categories, redis_client, make_user
    ):
        await queue_up(make_user, "coding-partner", 2)
        await queue_up(make_user, "book-club", 1)
        text, _ = await categories_message(db, await make_user())
        assert "<b>3</b> people are searching" in text

    @pytest.mark.asyncio
    async def test_a_single_waiter_is_not_pluralised(
        self, db, categories, redis_client, make_user
    ):
        await queue_up(make_user, "book-club", 1)
        text, _ = await categories_message(db, await make_user())
        assert "<b>1</b> person is searching" in text

    @pytest.mark.asyncio
    async def test_a_user_in_a_conversation_is_told_to_end_it_first(
        self, db, categories, redis_client, make_user
    ):
        user = await make_user()
        await chat_service.set_active(user.id, {"conversation_id": 1, "partner_id": 2})
        text, markup = await categories_message(db, user)
        assert "/end" in text
        assert markup is None

    @pytest.mark.asyncio
    async def test_a_queued_user_still_gets_a_way_out(
        self, db, categories, redis_client, make_user
    ):
        user = await make_user()
        await queue_service.enqueue(
            "book-club", {"user_id": user.id, "tg_id": user.tg_id}
        )
        text, markup = await categories_message(db, user)
        assert "already in the queue" in text
        assert any(b.callback_data == "q:cancel" for row in markup.inline_keyboard for b in row)

    @pytest.mark.asyncio
    async def test_no_open_categories_is_stated_plainly(self, db, redis_client, make_user):
        text, markup = await categories_message(db, await make_user())
        assert "No categories are open" in text
        assert markup is None
