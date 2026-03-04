"""The AI practice partner: bounded sessions, persona, and honesty.

The session cap is the load-bearing piece — on a free quota, every companion
turn is an uncached API call, so an unbounded chat is what empties the budget.
"""

import pytest

from app.services.ai import companion, gateway


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    store: dict[str, object] = {}

    async def fake_get(key):
        return store.get(key)

    async def fake_set(key, value, ttl=None):
        store[key] = value

    monkeypatch.setattr(gateway, "cache_get_json", fake_get)
    monkeypatch.setattr(gateway, "cache_set_json", fake_set)
    gateway._inflight.clear()
    yield store
    gateway._inflight.clear()


def config(**overrides) -> companion.Config:
    base = {
        "prompt": "You are {name}. Topic: {category}. {brief}",
        "turn_cap": 6,
        "name": "Nova",
        "brief": "THIS SESSION: practice.",
        "wrapup": "Wrap up warmly.",
    }
    base.update(overrides)
    return companion.Config(**base)


@pytest.fixture
def calls(monkeypatch):
    """Record every model call instead of making one."""
    recorded: list[dict] = []

    async def fake_complete(system, messages, **kwargs):
        recorded.append({"system": system, "messages": messages, **kwargs})
        return "Sounds good, tell me more."

    monkeypatch.setattr(gateway, "cached_complete", fake_complete)
    return recorded


class TestPromptRendering:
    def test_placeholders_are_filled(self):
        out = companion.format_prompt(
            "I am {name}, here for {category}. {brief}",
            "Chess", name="Nova", brief="Be sharp.",
        )
        assert out == "I am Nova, here for Chess. Be sharp."

    def test_unknown_placeholders_survive_instead_of_crashing(self):
        """An admin editing the prompt must not be able to break the bot."""
        out = companion.format_prompt("{name} likes {unknown_thing}", "Chess", name="Nova")
        assert out == "Nova likes {unknown_thing}"

    def test_missing_brief_renders_empty(self):
        out = companion.format_prompt("{name}: {brief}", "Chess", name="Nova")
        assert out == "Nova: "


class TestSessionBounds:
    async def test_a_normal_turn_is_not_the_end(self, redis_client, calls):
        result = await companion.reply(1, "Chess", "hi", config=config(turn_cap=6))
        assert result.text == "Sounds good, tell me more."
        assert result.finished is False

    async def test_session_ends_once_the_cap_is_reached(self, redis_client, calls):
        cfg = config(turn_cap=4)
        finishes = []
        for i in range(4):
            finishes.append((await companion.reply(1, "Chess", f"msg {i}", config=cfg)).finished)
        # Each turn appends the user message and the reply, so the cap lands mid-way.
        assert finishes[-1] is True
        assert finishes[0] is False

    async def test_a_finished_session_still_produces_a_closing_message(
        self, redis_client, calls
    ):
        result = await companion.reply(1, "Chess", "hello", config=config(turn_cap=1))
        assert result.finished is True
        assert result.text.strip()

    async def test_the_wrapup_uses_the_configured_instruction(self, redis_client, calls):
        cfg = config(turn_cap=1, wrapup="GIVE THREE CORRECTIONS")
        await companion.reply(1, "English Practice", "i has a dog", config=cfg)
        assert "GIVE THREE CORRECTIONS" in calls[-1]["messages"][-1]["content"]

    async def test_the_cap_counts_messages_not_exchanges(self, redis_client, calls):
        """turn_cap counts history entries (user + reply), so the shipped cap of
        16 buys roughly 8 back-and-forths before the wrap-up."""
        cfg = config(turn_cap=16)
        exchanges = 0
        while exchanges < 20:
            exchanges += 1
            if (await companion.reply(1, "Chess", f"m{exchanges}", config=cfg)).finished:
                break
        assert exchanges == 9  # 8 full exchanges, wrap-up on the 9th

    async def test_zero_cap_means_unlimited(self, redis_client, calls):
        cfg = config(turn_cap=0)
        for i in range(6):
            assert (await companion.reply(1, "Chess", f"m{i}", config=cfg)).finished is False

    async def test_replies_are_never_cached(self, redis_client, calls):
        await companion.reply(1, "Chess", "hi", config=config())
        assert calls[-1]["cache_key"] is None

    async def test_a_model_failure_degrades_to_a_human_line(self, redis_client, monkeypatch):
        async def dead(*args, **kwargs):
            return None

        monkeypatch.setattr(gateway, "cached_complete", dead)
        result = await companion.reply(1, "Chess", "hi", config=config())
        assert result.text and "AI" not in result.text  # no robot-speak in the fallback


class TestPersona:
    async def test_the_brief_reaches_the_model(self, redis_client, calls):
        cfg = config(brief="THIS SESSION: mock interview.")
        await companion.reply(1, "Interview Practice", "ready", config=cfg)
        assert "mock interview" in calls[-1]["system"]

    async def test_the_name_reaches_the_model(self, redis_client, calls):
        await companion.reply(1, "Chess", "hi", config=config(name="Kai"))
        assert "Kai" in calls[-1]["system"]

    async def test_shipped_prompt_forbids_claiming_to_be_human(self):
        """The product promise is anonymity, not deception — keep this explicit."""
        from app.db.seed import DEFAULT_SETTINGS

        prompt = DEFAULT_SETTINGS["ai.companion_prompt"][0].lower()
        assert "never claim to be human" in prompt
        assert "reply in whatever language the user writes in" in prompt

    async def test_shipped_prompt_still_renders(self):
        from app.db.seed import DEFAULT_SETTINGS

        rendered = companion.format_prompt(
            DEFAULT_SETTINGS["ai.companion_prompt"][0],
            "English Practice", name="Nova", brief="Be kind.",
        )
        assert "{name}" not in rendered and "{category}" not in rendered
        assert "{brief}" not in rendered

    async def test_default_turn_cap_is_bounded(self):
        """A 200-turn cap is what emptied the free quota; keep it small."""
        from app.db.seed import DEFAULT_SETTINGS

        assert 0 < DEFAULT_SETTINGS["ai.max_companion_turns"][0] <= 30


class TestOpener:
    async def test_opener_is_instant_and_static_without_a_cache_hit(
        self, redis_client, monkeypatch
    ):
        async def explode(*args, **kwargs):
            raise AssertionError("the opener must never make a network call")

        monkeypatch.setattr(gateway, "cached_complete", explode)
        text = await companion.opener_fast(1, "Chess Discussion", "sys")
        assert text and "{category}" not in text

    async def test_opener_is_recorded_in_history(self, redis_client, monkeypatch):
        await companion.opener_fast(7, "Chess", "sys")
        history = await companion._history(7)
        assert history and history[0]["role"] == "assistant"

    async def test_clear_history_empties_the_session(self, redis_client):
        await companion.opener_fast(8, "Chess", "sys")
        await companion.clear_history(8)
        assert await companion._history(8) == []
