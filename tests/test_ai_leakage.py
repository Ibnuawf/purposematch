"""Nothing the model says about its own task may reach a stranger.

These are transcript-driven: every string here was actually delivered to a real
user's chat before the guards existed.
"""

import pytest

from app.services.ai import suggestions
from app.services.ai.client import _visible

pytestmark = pytest.mark.asyncio

STATIC = ["Static one?", "Static two?", "Static three?"]


class TestReasoningNeverReachesTheUser:
    async def test_the_leak_from_the_transcript_is_rejected(self):
        """Verbatim from a live Daily Conversation match."""
        leaked = (
            'The user wants: "Topic: Daily Conversation. Shared interests: none listed." '
            "They want conversation icebreakers for two anonymous strangers.\n"
            "So we need to provide three short questions, each on its own line, no numbering\n"
            "E.g.:"
        )
        assert suggestions._parse_lines(leaked, STATIC) == STATIC

    async def test_a_trailing_model_artifact_disqualifies_the_line(self):
        """'…back-end work?MODEL TO EDIT' shipped as an icebreaker."""
        text = (
            "What's the most exciting project you've coded recently?\n"
            "Do you prefer front-end or back-end work?MODEL TO EDIT\n"
            "Which language will dominate the next decade?"
        )
        out = suggestions._parse_lines(text, STATIC)
        assert out == [
            "What's the most exciting project you've coded recently?",
            "Which language will dominate the next decade?",
        ]

    async def test_a_clean_reply_still_passes_through(self):
        text = (
            "1. What made you start learning?\n"
            "2. Do you prefer reading or speaking practice?\n"
            "3. What is the hardest part for you?"
        )
        assert suggestions._parse_lines(text, STATIC) == [
            "What made you start learning?",
            "Do you prefer reading or speaking practice?",
            "What is the hardest part for you?",
        ]

    async def test_one_survivor_is_not_enough(self):
        """A half-scavenged reply reads worse than three that always work."""
        text = "Here are three questions:\nWhat brings you here today?\nLet me know."
        assert suggestions._parse_lines(text, STATIC) == STATIC

    async def test_empty_and_none_fall_back(self):
        assert suggestions._parse_lines("", STATIC) == STATIC
        assert suggestions._parse_lines(None, STATIC) == STATIC

    async def test_a_poisoned_cache_entry_self_heals(self, redis_client):
        """The bad text is already in Redis; reads must not serve it."""
        from app.services.ai import gateway

        key = suggestions._ice_key("Daily Conversation", [])
        await gateway.cache_set_json(
            gateway._full(key), "So we need to provide three short questions", ttl=60
        )
        out = await suggestions.icebreakers_cached("Daily Conversation", [])
        assert out == suggestions.static_icebreakers("Daily Conversation")


class TestVisible:
    async def test_a_think_block_is_removed(self):
        assert _visible("<think>plotting</think>Hello there") == "Hello there"

    async def test_case_and_spacing_do_not_help_it_escape(self):
        assert _visible("<Thinking >secret</ thinking >Hi") == "Hi"

    async def test_an_unclosed_opening_tag_takes_everything_with_it(self):
        assert _visible("<think>secret reasoning") == ""

    async def test_a_stray_closing_tag_drops_the_prefix(self):
        """Some providers omit the opening tag entirely."""
        assert _visible("secret reasoning</think>The answer") == "The answer"

    async def test_ordinary_text_is_untouched(self):
        assert _visible("  What's your favourite word?  ") == "What's your favourite word?"
