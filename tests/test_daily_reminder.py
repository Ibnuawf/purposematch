"""The daily "come back" reminder.

This message makes a factual claim about the queue, so it has to be either true
or unsent — a ping saying people are searching when the queue is empty teaches
users to ignore every future ping.
"""

from datetime import UTC, datetime

import pytest
import pytest_asyncio

from app.db.models import Category, NotificationTemplate
from app.services import queue as queue_service
from app.workers import scheduler

TEXT = "👋 <b>{count}</b> {people} searching in <b>{category}</b> right now. Jump back in?"


@pytest_asyncio.fixture
async def world(db, monkeypatch):
    db.add(Category(slug="coding-partner", name="Coding Partner", icon="💻", sort_order=1))
    db.add(Category(slug="book-club", name="Book Club", icon="📚", sort_order=2))
    db.add(NotificationTemplate(key="daily_reminder", text=TEXT))
    await db.flush()
    # The job only runs in its scheduled hour; pin that to now.
    monkeypatch.setattr(scheduler, "DAILY_REMINDER_HOUR_UTC", datetime.now(UTC).hour)


async def queue_up(make_user, slug: str, count: int) -> None:
    for _ in range(count):
        user = await make_user()
        await queue_service.enqueue(slug, {"user_id": user.id, "tg_id": user.tg_id})


@pytest.mark.asyncio
async def test_stays_quiet_when_nobody_is_searching(
    db, world, redis_client, make_user, fake_bot
):
    await make_user(onboarded=True, last_active_at=datetime.now(UTC))
    await scheduler._daily_reminders(fake_bot, db)
    assert fake_bot.sent == []


@pytest.mark.asyncio
async def test_reports_the_real_count_and_category(
    db, world, redis_client, make_user, fake_bot
):
    await queue_up(make_user, "coding-partner", 3)
    await queue_up(make_user, "book-club", 1)
    idle = await make_user(onboarded=True, last_active_at=datetime.now(UTC))

    await scheduler._daily_reminders(fake_bot, db)

    text = fake_bot.texts_to(idle.tg_id)[0]
    assert "<b>3</b> people searching in <b>Coding Partner</b>" in text


@pytest.mark.asyncio
async def test_a_single_waiter_is_not_pluralised(
    db, world, redis_client, make_user, fake_bot
):
    await queue_up(make_user, "book-club", 1)
    idle = await make_user(onboarded=True, last_active_at=datetime.now(UTC))

    await scheduler._daily_reminders(fake_bot, db)

    assert "<b>1</b> person searching in <b>Book Club</b>" in fake_bot.texts_to(idle.tg_id)[0]


@pytest.mark.asyncio
async def test_the_ping_carries_a_button_back_into_that_category(
    db, world, redis_client, make_user, fake_bot
):
    await queue_up(make_user, "coding-partner", 2)
    idle = await make_user(onboarded=True, last_active_at=datetime.now(UTC))

    await scheduler._daily_reminders(fake_bot, db)

    markup = fake_bot.sent[-1]["reply_markup"]
    button = markup.inline_keyboard[0][0]
    assert button.callback_data == "cat:coding-partner"


@pytest.mark.asyncio
async def test_people_already_searching_are_not_told_to_search(
    db, world, redis_client, make_user, fake_bot
):
    """They are one of the waiters, so the count would be wrong for them too."""
    waiter = await make_user(onboarded=True, last_active_at=datetime.now(UTC))
    await queue_service.enqueue(
        "coding-partner", {"user_id": waiter.id, "tg_id": waiter.tg_id}
    )

    await scheduler._daily_reminders(fake_bot, db)

    assert fake_bot.texts_to(waiter.tg_id) == []


@pytest.mark.asyncio
async def test_an_empty_queue_does_not_burn_the_daily_slot(
    db, world, redis_client, make_user, fake_bot
):
    """Silence at 18:00 must not stop the reminder going out at 18:20."""
    idle = await make_user(onboarded=True, last_active_at=datetime.now(UTC))
    await scheduler._daily_reminders(fake_bot, db)
    assert fake_bot.sent == []

    await queue_up(make_user, "coding-partner", 2)
    await scheduler._daily_reminders(fake_bot, db)
    assert fake_bot.texts_to(idle.tg_id)

    # ...but it still only goes out once a day.
    fake_bot.sent.clear()
    await scheduler._daily_reminders(fake_bot, db)
    assert fake_bot.sent == []
