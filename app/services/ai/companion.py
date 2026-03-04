"""The AI practice partner.

Two decisions shape this module:

*Honest, but not cold.* The partner has a name and a texting voice, and it is
disclosed as AI once when it joins and whenever asked — but it does not stamp
"🤖 AI:" on every line, which is what made it feel like a consolation prize.

*Finite.* Open-ended AI chat is a commodity and, on a free quota, every turn is
an uncached call. A session runs for a fixed number of messages and then wraps
up with something useful (corrections, a closing thought) and hands the user
back to the human queue rather than substituting for it.

History lives in Redis keyed by conversation id. Openers come from a small
cached pool; replies are conversational and therefore never cached.
"""

import json
import logging
import random
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings
from app.core.cache import get_redis
from app.services.ai import gateway
from app.services.ai.client import BUDGET_INTERACTIVE, BUDGET_WARM

log = logging.getLogger(__name__)

HISTORY_KEY = "ai:history:"
HISTORY_TTL = 12 * 3600
MAX_HISTORY_MESSAGES = 40   # rolling window sent to the model
OPENER_VARIANTS = 5         # a small pool keeps variety without burning quota
TTL_OPENER = 12 * 3600
DEFAULT_NAME = "Nova"

FALLBACK_OPENERS = [
    "Hey! So — what got you into {category} in the first place?",
    "Hi! Tell me where you're at with {category} right now.",
    "Hey there. What would make this a good {category} chat for you?",
    "Hi! What's the last thing you did with {category}?",
    "Hey! What are you hoping to work on today?",
]

FALLBACK_WRAPUP = (
    "That's a good place to pause — I enjoyed this. "
    "I'll hand you back to the search for a human partner. 💙"
)

DEFAULT_WRAPUP_PROMPT = (
    "The practice session is ending. Write a short, warm goodbye (max 4 lines). If you "
    "noticed language mistakes, give at most 3 gentle corrections as 'you said → better'. "
    "Otherwise name one specific thing they said that you liked. Reply in their language."
)


class Config(NamedTuple):
    prompt: str
    turn_cap: int
    name: str
    brief: str
    wrapup: str


class Reply(NamedTuple):
    text: str
    finished: bool   # session is over; the caller should close it out


class _Safe(dict):
    """Leaves unknown placeholders untouched instead of raising."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


async def _history(conversation_id: int) -> list[dict]:
    raw = await get_redis().lrange(f"{HISTORY_KEY}{conversation_id}", 0, -1)
    return [json.loads(x) for x in raw]


async def _append(conversation_id: int, role: str, content: str) -> None:
    r = get_redis()
    key = f"{HISTORY_KEY}{conversation_id}"
    pipe = r.pipeline()
    pipe.rpush(key, json.dumps({"role": role, "content": content}, ensure_ascii=False))
    pipe.ltrim(key, -MAX_HISTORY_MESSAGES, -1)
    pipe.expire(key, HISTORY_TTL)
    await pipe.execute()


async def clear_history(conversation_id: int) -> None:
    await get_redis().delete(f"{HISTORY_KEY}{conversation_id}")


def format_prompt(
    template: str, category_name: str, *, name: str = DEFAULT_NAME, brief: str = ""
) -> str:
    try:
        return str(template).format_map(
            _Safe(category=category_name, name=name, brief=brief)
        )
    except (IndexError, ValueError):
        return str(template)


async def resolve_config(session: AsyncSession, category_slug: str = "") -> Config:
    """Read admin-tunable settings up front, so the caller can release the DB
    session before any network work."""
    template = await runtime_settings.get_setting(
        session,
        "ai.companion_prompt",
        "You are {name}, a friendly practice partner. Topic: {category}. {brief}",
    )
    turn_cap = int(await runtime_settings.get_setting(session, "ai.max_companion_turns", 16))
    name = str(
        await runtime_settings.get_setting(session, "ai.companion_name", DEFAULT_NAME)
    ).strip() or DEFAULT_NAME
    briefs = await runtime_settings.get_setting(session, "ai.practice_briefs", {}) or {}
    brief = str(briefs.get(category_slug, "")) if isinstance(briefs, dict) else ""
    wrapup = str(
        await runtime_settings.get_setting(session, "ai.wrapup_prompt", DEFAULT_WRAPUP_PROMPT)
    )
    return Config(str(template), turn_cap, name, brief, wrapup)


async def practice_categories(session: AsyncSession) -> set[str]:
    """Categories where AI practice is a first-class choice, not a fallback."""
    value = await runtime_settings.get_setting(session, "ai.practice_categories", [])
    return {str(s) for s in value} if isinstance(value, list) else set()


def _opener_key(category_name: str, variant: int) -> str:
    return f"opener:{gateway.slug(category_name)}:{variant}"


async def opener_fast(conversation_id: int, category_name: str, system_prompt: str) -> str:
    """Instant opener: cached variant if we have one, static line otherwise."""
    variant = random.randrange(OPENER_VARIANTS)
    text = await gateway.cache_lookup(_opener_key(category_name, variant))
    if not text:
        text = FALLBACK_OPENERS[variant % len(FALLBACK_OPENERS)].format(category=category_name)
    await _append(conversation_id, "assistant", text)
    return text


async def warm_opener(category_name: str, system_prompt: str) -> None:
    """Fire-and-forget: fill one opener variant for future AI chats."""
    variant = random.randrange(OPENER_VARIANTS)
    try:
        await gateway.cached_complete(
            system_prompt,
            [{
                "role": "user",
                "content": "Send the first message of the conversation. One or two short "
                           "sentences, like a text. No greeting boilerplate.",
            }],
            max_tokens=200,
            budget=BUDGET_WARM,
            cache_key=_opener_key(category_name, variant),
            ttl=TTL_OPENER,
        )
    except Exception:
        log.debug("opener warm failed", exc_info=True)


async def reply(
    conversation_id: int,
    category_name: str,
    user_message: str,
    *,
    config: Config,
) -> Reply:
    """One conversational turn, or the closing wrap-up when the session is spent."""
    system = format_prompt(
        config.prompt, category_name, name=config.name, brief=config.brief
    )
    await _append(conversation_id, "user", user_message)
    history = await _history(conversation_id)

    if config.turn_cap > 0 and len(history) >= config.turn_cap:
        return Reply(await _wrap_up(system, history, config.wrapup), finished=True)

    text = await gateway.cached_complete(
        system,
        history,
        max_tokens=400,
        budget=BUDGET_INTERACTIVE,
        cache_key=None,     # conversational — caching would be wrong
        ttl=0,
    )
    if not text:
        text = "Sorry — lost my train of thought there. Say that again?"
    await _append(conversation_id, "assistant", text)
    return Reply(text, finished=False)


async def _wrap_up(system_prompt: str, history: list[dict], instruction: str) -> str:
    """Closing message: corrections if there are any, otherwise a warm goodbye."""
    text = await gateway.cached_complete(
        system_prompt,
        [*history[-12:], {"role": "user", "content": instruction or DEFAULT_WRAPUP_PROMPT}],
        max_tokens=400,
        budget=BUDGET_INTERACTIVE,
        cache_key=None,
        ttl=0,
    )
    return text or FALLBACK_WRAPUP
