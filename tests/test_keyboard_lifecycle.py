"""Taking inline keyboards back when the state they describe changes.

A keyboard lives forever on its message, so the failure mode is a button that
still looks live but does nothing — or worse, does the wrong thing.
"""

import pytest
from aiogram.exceptions import TelegramBadRequest

from app.bot import keyboards
from app.services import keyboard_lifecycle as kb


class ExplodingBot:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def edit_message_reply_markup(self, **kwargs):
        self.calls += 1
        raise self.exc

    async def edit_message_text(self, *args, **kwargs):
        self.calls += 1
        raise self.exc


@pytest.mark.asyncio
async def test_a_remembered_keyboard_is_retired(redis_client, fake_bot):
    await kb.remember(kb.queue_scope(7), 555, 42, kb.QUEUE_TTL)
    assert await kb.retire(fake_bot, kb.queue_scope(7)) is True
    assert fake_bot.edited == [
        {"chat_id": 555, "message_id": 42, "reply_markup": None, "text": None}
    ]


@pytest.mark.asyncio
async def test_retiring_an_unknown_scope_is_a_silent_no_op(redis_client, fake_bot):
    assert await kb.retire(fake_bot, kb.queue_scope(999)) is False
    assert fake_bot.edited == []


@pytest.mark.asyncio
async def test_a_second_retire_does_not_call_telegram_again(redis_client, fake_bot):
    """Delete-before-edit is what makes a concurrent double-retire harmless."""
    await kb.remember(kb.queue_scope(7), 555, 42, kb.QUEUE_TTL)
    await kb.retire(fake_bot, kb.queue_scope(7))
    await kb.retire(fake_bot, kb.queue_scope(7))
    assert len(fake_bot.edited) == 1


@pytest.mark.asyncio
async def test_the_text_can_be_replaced_not_just_the_buttons(redis_client, fake_bot):
    await kb.remember(kb.queue_scope(7), 555, 42, kb.QUEUE_TTL)
    await kb.retire(fake_bot, kb.queue_scope(7), text="✅ Matched!")
    assert fake_bot.edited[0]["text"] == "✅ Matched!"


@pytest.mark.asyncio
async def test_a_keyboard_can_be_swapped_for_a_smaller_one(redis_client, fake_bot):
    await kb.remember(kb.queue_scope(7), 555, 42, kb.QUEUE_TTL)
    await kb.retire(
        fake_bot, kb.queue_scope(7), reply_markup=keyboards.searching_keyboard(None)
    )
    rows = fake_bot.edited[0]["reply_markup"].inline_keyboard
    assert [b.callback_data for row in rows for b in row] == ["q:cancel"]


@pytest.mark.asyncio
async def test_a_telegram_error_while_retiring_is_swallowed(redis_client):
    """Deleted, unchanged, too old, or the user blocked us — all expected."""
    bot = ExplodingBot(TelegramBadRequest(method=None, message="message to edit not found"))
    await kb.remember(kb.chat_scope(1, 2), 555, 42, kb.CHAT_TTL)
    assert await kb.retire(bot, kb.chat_scope(1, 2)) is True
    assert bot.calls == 1


@pytest.mark.asyncio
async def test_retire_many_keeps_going_after_one_failure(redis_client, fake_bot):
    await kb.remember(kb.chat_scope(1, 2), 555, 42, kb.CHAT_TTL)
    await kb.remember(kb.chat_scope(1, 3), 556, 43, kb.CHAT_TTL)
    await kb.retire_many(fake_bot, kb.chat_scope(1, 99), kb.chat_scope(1, 2), kb.chat_scope(1, 3))
    assert len(fake_bot.edited) == 2


@pytest.mark.asyncio
async def test_a_chat_keyboard_expires_inside_telegrams_edit_window(redis_client):
    """Past 48h an edit is a guaranteed error, so the key must be gone first."""
    await kb.remember(kb.chat_scope(1, 2), 555, 42, kb.CHAT_TTL)
    ttl = await redis_client.ttl(f"{kb.KB_KEY}{kb.chat_scope(1, 2)}")
    assert 0 < ttl <= 48 * 3600
