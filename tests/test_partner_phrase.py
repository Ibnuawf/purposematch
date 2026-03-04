"""Category names that already name a person must not get a second noun."""

import pytest

from app.bot.handlers.match import partner_phrase
from app.db.seed import CATEGORIES

pytestmark = pytest.mark.asyncio


class TestPartnerPhrase:
    async def test_the_bug_from_the_transcript(self):
        assert partner_phrase("Coding Partner") == "Coding Partner"

    async def test_a_plain_topic_still_gets_the_noun(self):
        assert partner_phrase("English Practice") == "English Practice partner"
        assert partner_phrase("Daily Conversation") == "Daily Conversation partner"

    async def test_the_other_person_nouns(self):
        for name in ("Study Buddy", "Gym Mate", "Reading Companion", "Pen Friend"):
            assert partner_phrase(name) == name

    async def test_a_plural_is_still_recognised(self):
        assert partner_phrase("Debate Partners") == "Debate Partners"

    async def test_no_shipped_category_doubles_up(self):
        """The catalogue is the real input — check every one of them."""
        for _slug, name, _icon in CATEGORIES:
            phrase = partner_phrase(name)
            assert "partner partner" not in phrase.lower()
            assert "buddy partner" not in phrase.lower()
