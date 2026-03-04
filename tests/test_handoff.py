"""The Mini App hands the user back to the bot rather than acting itself.

This endpoint makes the bot send a message on the caller's behalf, so the two
things that matter are: it can only ever message the caller, and it cannot be
used to spam them.
"""

import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.api import schemas
from app.api.routes import miniapp
from app.db.models import Category
from app.services import queue as queue_service


@pytest_asyncio.fixture
async def categories(db):
    db.add(Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1))
    await db.flush()


@pytest.fixture
def bot(monkeypatch, fake_bot):
    from app.bot import loader

    monkeypatch.setattr(loader, "get_bot", lambda: fake_bot)
    return fake_bot


class TestRouting:
    @pytest.mark.asyncio
    async def test_the_dm_goes_to_the_authenticated_user_only(
        self, db, categories, redis_client, bot, make_user
    ):
        user = await make_user()
        await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        assert [m["chat_id"] for m in bot.sent] == [user.tg_id]

    @pytest.mark.asyncio
    async def test_the_match_handoff_carries_the_category_picker(
        self, db, categories, redis_client, bot, make_user
    ):
        user = await make_user()
        await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        buttons = bot.sent[0]["reply_markup"].inline_keyboard
        assert any(b.callback_data == "cat:coding-partner" for row in buttons for b in row)

    @pytest.mark.asyncio
    async def test_a_queued_user_is_told_the_truth_not_handed_an_error(
        self, db, categories, redis_client, bot, make_user
    ):
        """Refusing here would just move the dead end somewhere new."""
        user = await make_user()
        await queue_service.enqueue(
            "coding-partner", {"user_id": user.id, "tg_id": user.tg_id}
        )
        await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        assert "already in the queue" in bot.sent[0]["text"]

    @pytest.mark.asyncio
    async def test_an_unknown_action_never_reaches_the_bot(self):
        with pytest.raises(ValidationError):
            schemas.HandoffIn(action="anything_else")


class TestAbuse:
    @pytest.mark.asyncio
    async def test_a_second_handoff_within_the_burst_window_is_refused(
        self, db, categories, redis_client, bot, make_user
    ):
        from fastapi import HTTPException

        user = await make_user()
        await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        with pytest.raises(HTTPException) as exc:
            await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        assert exc.value.status_code == 429
        assert len(bot.sent) == 1

    @pytest.mark.asyncio
    async def test_a_blocked_bot_is_a_conflict_not_a_crash(
        self, db, categories, redis_client, monkeypatch, make_user
    ):
        from aiogram.exceptions import TelegramForbiddenError
        from fastapi import HTTPException

        from app.bot import loader

        class DeadBot:
            async def send_message(self, *args, **kwargs):
                raise TelegramForbiddenError(method=None, message="bot was blocked")

        monkeypatch.setattr(loader, "get_bot", DeadBot)
        user = await make_user()
        with pytest.raises(HTTPException) as exc:
            await miniapp.handoff(schemas.HandoffIn(action="match"), db, user)
        assert exc.value.status_code == 409
