"""Light-weight AI assists: icebreakers, translation, topic ideas, profile tips.

Everything here is optional garnish, so every function has a static fallback and
none of them may ever block a user-facing flow. Results are cached aggressively —
these prompts repeat constantly across users, which on a free quota is the
difference between one call per category per 6h and one call per match.
"""

import logging

from app.services.ai import gateway
from app.services.ai.client import BUDGET_BACKGROUND, BUDGET_INTERACTIVE, BUDGET_WARM

log = logging.getLogger(__name__)

TTL_ICEBREAKERS = 6 * 3600
TTL_TRANSLATE = 24 * 3600
TTL_TOPIC = 30 * 60
TTL_TIPS = 24 * 3600

GENERIC_ICEBREAKERS = [
    "What's something you learned recently that surprised you?",
    "What are you hoping to get out of this chat?",
    "If you had a free afternoon today, how would you spend it?",
]

# Keeping these purpose-specific matters: they are what users actually see the
# first time a category is used, before any AI result is cached.
STATIC_BY_CATEGORY: dict[str, list[str]] = {
    "coding-partner": [
        "What are you building at the moment?",
        "Which language do you reach for first, and why?",
        "What's the last bug that really cost you an evening?",
    ],
    "english-practice": [
        "What made you start practising English?",
        "Would you rather chat about daily life or something technical today?",
        "What's a word you've learned recently that you like?",
    ],
    "language-exchange": [
        "Which language are you learning, and how far along are you?",
        "Shall we split the time between both languages?",
        "What's the hardest sound for you to pronounce?",
    ],
    "study-buddy": [
        "What are you studying right now?",
        "Do you prefer short focused sprints or long sessions?",
        "What's your goal for this week?",
    ],
    "accountability-partner": [
        "What's the one thing you want to finish today?",
        "What usually gets in your way?",
        "How would you like to be nudged — gently or bluntly?",
    ],
    "interview-practice": [
        "What role are you preparing for?",
        "Want to start with behavioural questions or technical ones?",
        "What part of interviewing makes you most nervous?",
    ],
    "fitness-partner": [
        "What does your training look like right now?",
        "Are you chasing a specific goal or just staying consistent?",
        "Morning or evening workouts?",
    ],
    "daily-conversation": [
        "How has your day been so far?",
        "What's something small that went well recently?",
        "What are you looking forward to this week?",
    ],
}

# Backwards-compatible alias (older imports).
STATIC_ICEBREAKERS = GENERIC_ICEBREAKERS


def static_icebreakers(category_name: str) -> list[str]:
    """Always three lines, always instant, never a network call."""
    key = gateway.slug(category_name)
    return STATIC_BY_CATEGORY.get(key, GENERIC_ICEBREAKERS)


def _ice_key(category_name: str, shared_interests: list[str]) -> str:
    bucket = ",".join(sorted({str(i).lower() for i in (shared_interests or [])})[:5]) or "none"
    return f"ice:{gateway.slug(category_name)}:{gateway.h(bucket, n=12)}"


# Phrases that mean the model is talking about the task instead of doing it.
# Seen in the wild: a reasoning model restated our own system prompt and three
# strangers were shown "So we need to provide three short questions…".
_META_MARKERS = (
    "the user want", "we need to", "we should", "i need to", "let me",
    "as an ai", "language model", "system prompt", "instruction",
    "one per line", "no numbering", "exactly 3", "exactly three",
    "here are", "sure,", "certainly,", "e.g.", "for example",
)


def _is_icebreaker(line: str) -> bool:
    """Does this line look like something a person would actually be asked?"""
    if not (12 <= len(line) <= 160):
        return False
    if not line.endswith("?") or line.count("?") > 1:
        return False
    lowered = line.lower()
    if any(marker in lowered for marker in _META_MARKERS):
        return False
    # Quotes and braces mean it is quoting the prompt or leaking a template.
    return not any(ch in line for ch in '"{}')


def _parse_lines(text: str, fallback: list[str]) -> list[str]:
    """Harvest icebreakers, or hand back the static set.

    Deliberately all-or-nothing below two survivors: a model that went off-script
    produces *plausible* stray lines, and a half-scavenged reply reads worse to a
    stranger than three plain questions that always work.
    """
    lines = [ln.strip("•-– 0123456789.").strip() for ln in (text or "").splitlines() if ln.strip()]
    good = [ln for ln in lines if _is_icebreaker(ln)]
    if len(good) < 2:
        return fallback
    return good[:3]


async def icebreakers(category_name: str, shared_interests: list[str]) -> list[str]:
    """Cached AI icebreakers, falling back to the static set."""
    fallback = static_icebreakers(category_name)
    interests = ", ".join(shared_interests[:5]) or "none listed"
    text = await gateway.cached_complete(
        "You suggest conversation icebreakers for two anonymous strangers matched on a "
        "shared purpose. Return exactly 3 short questions, one per line, no numbering.",
        [{"role": "user", "content": f"Topic: {category_name}. Shared interests: {interests}."}],
        max_tokens=200,
        budget=BUDGET_WARM,
        cache_key=_ice_key(category_name, shared_interests),
        ttl=TTL_ICEBREAKERS,
    )
    return _parse_lines(text, fallback) if text else fallback


async def icebreakers_cached(category_name: str, shared_interests: list[str]) -> list[str]:
    """Cache-or-static. Exactly one Redis GET, never HTTP — safe on the match path."""
    hit = await gateway.cache_lookup(_ice_key(category_name, shared_interests))
    if hit:
        return _parse_lines(hit, static_icebreakers(category_name))
    return static_icebreakers(category_name)


async def warm_icebreakers(category_name: str, shared_interests: list[str]) -> None:
    """Fire-and-forget: populate the cache so the *next* match gets AI lines."""
    try:
        await icebreakers(category_name, shared_interests)
    except Exception:
        log.debug("icebreaker warm failed", exc_info=True)


async def shared_spark(category_name: str, shared_interests: list[str]) -> str | None:
    """One question built around what two people actually have in common.

    This is the highest-value place to spend quota: the thirty seconds after
    "Match found" decide whether the conversation happens at all. Keyed on the
    interest bucket, so pairs with the same overlap reuse one call.
    """
    interests = [str(i) for i in (shared_interests or []) if str(i).strip()][:5]
    if not interests:
        return None
    key = f"spark:{_ice_key(category_name, interests)}"
    return await gateway.cached_complete(
        "Two strangers just matched anonymously because they want the same thing right now. "
        "Given their shared interests, write ONE specific opening question they'd both enjoy "
        "answering. Reference the shared interest directly. One sentence, no preamble.",
        [{
            "role": "user",
            "content": f"Topic: {category_name}. Both are into: {', '.join(interests)}.",
        }],
        max_tokens=120,
        budget=BUDGET_WARM,
        cache_key=key,
        ttl=TTL_ICEBREAKERS,
    )


async def translate(text: str, target_language: str) -> str | None:
    if not text or len(text.strip()) < 2:
        return None
    key = f"tr:{gateway.slug(target_language)}:{gateway.h(text[:2000], n=24)}"
    return await gateway.cached_complete(
        "You are a translator inside a chat app. Translate the user's message into "
        f"{target_language}. Output only the translation, nothing else.",
        [{"role": "user", "content": text[:2000]}],
        max_tokens=600,
        budget=BUDGET_INTERACTIVE,
        cache_key=key,
        ttl=TTL_TRANSLATE,
    )


async def topic_suggestions(category_name: str, recent_messages: list[str]) -> str | None:
    recent = [m for m in (recent_messages or []) if m][-3:]
    context = "\n".join(recent) or "(conversation just started)"
    key = f"topic:{gateway.slug(category_name)}:{gateway.h(gateway.canon(recent), n=12)}"
    return await gateway.cached_complete(
        "Suggest one natural next topic or question to keep an anonymous chat going. "
        "One short sentence only.",
        [{"role": "user", "content": f"Topic: {category_name}\nRecent messages:\n{context}"}],
        max_tokens=100,
        budget=BUDGET_INTERACTIVE,
        cache_key=key,
        ttl=TTL_TOPIC,
    )


async def profile_tips(profile_summary: dict) -> str | None:
    # Keyed on content, so editing the profile naturally invalidates the entry.
    key = f"tips:{gateway.h(gateway.canon(profile_summary), n=20)}"
    return await gateway.cached_complete(
        "You review anonymous chat-matching profiles. Give 2-3 concrete, kind suggestions to "
        "improve match quality (e.g. add interests, availability, goals). Never suggest "
        "sharing personal identity, contacts, or location beyond country/city.",
        [{"role": "user", "content": f"Profile: {profile_summary}"}],
        max_tokens=300,
        budget=BUDGET_BACKGROUND,
        cache_key=key,
        ttl=TTL_TIPS,
    )


async def category_recommendation(profile_summary: dict, categories: list[str]) -> str | None:
    key = f"catrec:{gateway.h(gateway.canon(profile_summary), ','.join(sorted(categories)), n=20)}"
    return await gateway.cached_complete(
        "Given a user profile and available match categories, name the 3 best-fit categories "
        "as a comma-separated list. Output only the list.",
        [{"role": "user", "content": f"Profile: {profile_summary}\nCategories: {', '.join(categories)}"}],
        max_tokens=100,
        budget=BUDGET_BACKGROUND,
        cache_key=key,
        ttl=TTL_TIPS,
    )
