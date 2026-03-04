"""The post-chat referral invite: shown once, only after a genuinely good chat.

Two entry points share one cooldown key. With ratings on, a 4★+ rating is the
trigger (`_offer_after_great_chat`); with ratings off, a long-enough two-sided
chat at `_finish_conversation` is the fallback. Referrals off → the old generic
share card (rating path) or silence (finish path).
"""

import time
from datetime import UTC, datetime

import pytest

from app.bot.handlers import chat as chat_handlers
from app.bot.handlers import misc
from app.core import runtime_settings
from app.db.models import Conversation
from app.services import chat as chat_service


@pytest.fixture(autouse=True)
def bot_username(monkeypatch):
    async def _name():
        return "testbot"

    import app.bot.loader as loader

    monkeypatch.setattr(misc, "get_bot_username", _name)
    monkeypatch.setattr(loader, "get_bot_username", _name)


class FakeCallback:
    def __init__(self, data=""):
        self.data = data
        self.answers: list[dict] = []
        self.message = FakeCallbackMessage()

    async def answer(self, text="", **kwargs):
        self.answers.append({"text": text, **kwargs})


class FakeCallbackMessage:
    def __init__(self):
        self.answers: list[dict] = []

    async def answer(self, text, **kwargs):
        self.answers.append({"text": text, **kwargs})

    def texts(self) -> list[str]:
        return [a["text"] for a in self.answers]


async def _conversation(db, a, b, *, messages=(5, 5), ended=False):
    now = datetime.now(UTC)
    conv = Conversation(
        user_a_id=a.id,
        user_b_id=b.id,
        started_at=now,
        ended_at=now if ended else None,
        messages_a=messages[0],
        messages_b=messages[1],
    )
    db.add(conv)
    await db.flush()
    return conv


def _state(conv, a, b, *, seconds_ago=400, is_ai=False):
    return {
        "conversation_id": conv.id,
        "started_at": time.time() - seconds_ago,
        "partner_id": b.id,
        "partner_tg_id": b.tg_id,
        "partner_name": "partner",
        "is_ai": is_ai,
    }


class TestRatingPath:
    async def test_a_high_rating_sends_the_referral_invite(
        self, db, redis_client, make_user
    ):
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b, ended=True)
        call = FakeCallback()
        await chat_handlers._offer_after_great_chat(call, db, a, conv, 4)
        texts = call.message.texts()
        assert any(a.referral_code in t for t in texts), texts
        invite = next(m for m in call.message.answers if a.referral_code in m["text"])
        assert invite["reply_markup"] is not None

    async def test_referrals_off_falls_back_to_the_generic_share_card(
        self, db, redis_client, make_user
    ):
        await runtime_settings.set_flag(db, "referrals", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b, ended=True)
        call = FakeCallback()
        await chat_handlers._offer_after_great_chat(call, db, a, conv, 4)
        texts = call.message.texts()
        assert texts, "generic share card expected"
        assert not any(a.referral_code in t for t in texts)
        assert any("match!" in t for t in texts)

    async def test_the_invite_respects_the_cooldown(self, db, redis_client, make_user):
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b, ended=True)
        await redis_client.set(f"{chat_handlers.SHARE_CARD_KEY}{a.id}", "1")
        call = FakeCallback()
        await chat_handlers._offer_after_great_chat(call, db, a, conv, 4)
        assert call.message.answers == []

    async def test_no_bot_username_stays_silent(
        self, db, redis_client, make_user, monkeypatch
    ):
        async def _none():
            return None

        monkeypatch.setattr(misc, "get_bot_username", _none)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b, ended=True)
        call = FakeCallback()
        await chat_handlers._offer_after_great_chat(call, db, a, conv, 4)
        # Generic card also needs the username, so nothing is sent — but no crash.
        assert not any(a.referral_code in t for t in call.message.texts())


class TestFinishPath:
    async def _finish(self, db, fake_bot, a, b, state):
        await chat_handlers._finish_conversation(db, fake_bot, a, state, "user_left")

    async def test_ratings_off_a_good_chat_gets_the_invite(
        self, db, redis_client, fake_bot, make_user
    ):
        await runtime_settings.set_flag(db, "ratings", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b)
        await self._finish(db, fake_bot, a, b, _state(conv, a, b))
        assert any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))

    async def test_ratings_on_the_finish_hook_does_not_prompt(
        self, db, redis_client, fake_bot, make_user
    ):
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b)
        await self._finish(db, fake_bot, a, b, _state(conv, a, b))
        assert not any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))

    async def test_a_short_chat_does_not_prompt(
        self, db, redis_client, fake_bot, make_user
    ):
        await runtime_settings.set_flag(db, "ratings", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b)
        await self._finish(db, fake_bot, a, b, _state(conv, a, b, seconds_ago=60))
        assert not any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))

    async def test_a_one_sided_chat_does_not_prompt(
        self, db, redis_client, fake_bot, make_user
    ):
        await runtime_settings.set_flag(db, "ratings", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b, messages=(7, 0))
        await self._finish(db, fake_bot, a, b, _state(conv, a, b))
        assert not any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))

    async def test_an_ai_chat_never_prompts(
        self, db, redis_client, fake_bot, make_user
    ):
        await runtime_settings.set_flag(db, "ratings", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b)
        await self._finish(db, fake_bot, a, b, _state(conv, a, b, is_ai=True))
        assert not any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))

    async def test_the_two_paths_share_the_cooldown(
        self, db, redis_client, fake_bot, make_user
    ):
        await runtime_settings.set_flag(db, "ratings", False)
        a, b = await make_user(), await make_user()
        conv = await _conversation(db, a, b)
        await self._finish(db, fake_bot, a, b, _state(conv, a, b))
        assert any(a.referral_code in t for t in fake_bot.texts_to(a.tg_id))
        # The rating path must now stay silent for the same user.
        conv2 = await _conversation(db, a, b, ended=True)
        call = FakeCallback()
        await chat_handlers._offer_after_great_chat(call, db, a, conv2, 5)
        assert not any(a.referral_code in t for t in call.message.texts())
