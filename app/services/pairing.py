"""Pairing orchestration: candidate building, connecting matches, AI fallback,
and the switch-to-human offer flow. Used by bot handlers and the matchmaker.

Pending-offer state (a human pair reserved while an AI-side user decides):
  pend:pairs            hash pair_id -> JSON {a, b, category, score, reasons,
                                              awaiting: [user_id...], created_at}
  pend:user:{user_id}   str pair_id
"""

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from html import escape as html_escape
from typing import Any

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards
from app.core import background
from app.core.cache import get_redis
from app.db.models import Category, Profile, User
from app.services import chat as chat_service
from app.services import keyboard_lifecycle
from app.services import moderation as mod_service
from app.services import premium as premium_service
from app.services import queue as queue_service
from app.services.ai import companion, suggestions
from app.services.ai.client import ai_degraded

log = logging.getLogger(__name__)

PAIRS_KEY = "pend:pairs"
PEND_USER_KEY = "pend:user:"
PENDING_TTL = 120  # seconds an offer stays open
SKIP_KEY = "pend:skip:"  # recently declined pairs — don't re-offer for a while
SKIP_TTL = 600


async def build_candidate(session: AsyncSession, user: User, profile: Profile) -> dict[str, Any]:
    return {
        "user_id": user.id,
        "tg_id": user.tg_id,
        "display_name": profile.display_name or "Anonymous",
        "reputation": user.reputation,
        "premium": await premium_service.is_premium(session, user.id),
        "country": profile.country,
        "city": profile.city,
        "timezone": profile.timezone,
        "languages_spoken": profile.languages_spoken or [],
        "languages_learning": profile.languages_learning or [],
        "age_range": profile.age_range,
        "gender": profile.gender,
        "gender_preference": profile.gender_preference or "any",
        "experience_level": profile.experience_level,
        "interests": profile.interests or [],
        "skills": profile.skills or [],
        "goals": profile.goals or [],
        "availability": profile.availability or {},
        "blocked": await mod_service.blocked_ids(session, user.id),
    }


async def category_by_slug(session: AsyncSession, slug: str) -> Category | None:
    return (
        await session.execute(select(Category).where(Category.slug == slug))
    ).scalar_one_or_none()


# ── Connecting two humans ───────────────────────────────────────────────────

async def connect_pair(
    session: AsyncSession,
    bot: Bot,
    a: dict,
    b: dict,
    category_slug: str,
    score: float,
    reasons: list[str],
) -> int:
    """Create the conversation, set relay state, announce to both sides."""
    # How long each side actually waited — the number to watch when tuning the
    # matching thresholds, and otherwise invisible once the queue entry is gone.
    now = time.time()
    waits = [round(now - e.get("joined_at", now), 1) for e in (a, b)]
    log.info(
        "matched %s+%s in '%s' after %ss/%ss (score %.1f)",
        a["user_id"], b["user_id"], category_slug, waits[0], waits[1], score,
    )

    category = await category_by_slug(session, category_slug)
    conv = await chat_service.start_conversation(
        session,
        a["user_id"],
        b["user_id"],
        category.id if category else None,
        score=score,
        reasons=reasons,
    )
    started = datetime.now(UTC).timestamp()
    for me, partner in ((a, b), (b, a)):
        await chat_service.set_active(
            me["user_id"],
            {
                "conversation_id": conv.id,
                "partner_id": partner["user_id"],
                "partner_tg_id": partner["tg_id"],
                "partner_name": partner["display_name"],
                "is_ai": False,
                "category": category_slug,
                "category_name": category.name if category else category_slug,
                "started_at": started,
            },
        )

    reason_lines = "\n".join(f"• {r}" for r in reasons) or "• Same goal, right now"
    category_name = category.name if category else category_slug
    shared = list(set(map(str, a.get("interests", []))) & set(map(str, b.get("interests", []))))

    # The announcement must never wait on the network: one cache read, else static.
    ice = (await suggestions.icebreakers_cached(category_name, shared))[:2]
    # Numbered, because the buttons below say "Send 1" / "Send 2" — a 60-character
    # question does not fit on a button, but a number does.
    ice_text = "\n".join(f"💡 {i}. {q}" for i, q in enumerate(ice, 1))
    if ice:
        await chat_service.offer_icebreakers(conv.id, ice)

    # No language in common? Offer translation before they discover the hard way.
    langs_a = {str(x).lower() for x in a.get("languages_spoken") or []}
    langs_b = {str(x).lower() for x in b.get("languages_spoken") or []}
    language_hint = (
        "\n\n🌐 You don't list a shared language — tap below any time to read "
        "their last message in yours."
        if langs_a and langs_b and not (langs_a & langs_b)
        else ""
    )

    # Release the DB connection before the Telegram fan-out.
    await session.commit()

    match_keyboard = keyboards.chat_actions_keyboard(
        conversation_id=conv.id,
        icebreaker_count=len(ice),
        translate=bool(language_hint),
    )
    for me, partner in ((a, b), (b, a)):
        try:
            sent = await bot.send_message(
                me["tg_id"],
                f"🎉 <b>Match found — {partner['display_name']}</b>\n"
                f"Compatibility: <b>{score:.0f}%</b>\n{reason_lines}\n\n"
                f"You're now connected anonymously. Just type to chat!\n\n{ice_text}"
                f"{language_hint}",
                reply_markup=match_keyboard,
            )
            await keyboard_lifecycle.remember(
                keyboard_lifecycle.chat_scope(conv.id, me["user_id"]),
                me["tg_id"],
                sent.message_id,
                keyboard_lifecycle.CHAT_TTL,
            )
        except Exception:
            log.warning("could not announce match to %s", me["user_id"])

    # The search is over: that "⏳ You're in the queue" card is now false in both
    # its wording and its buttons. Cosmetic, so it must not hold up the match.
    background.spawn(
        keyboard_lifecycle.retire_many(
            bot,
            keyboard_lifecycle.queue_scope(a["user_id"]),
            keyboard_lifecycle.queue_scope(b["user_id"]),
            text="✅ Matched!",
        ),
        name=f"retire-queue-{conv.id}",
    )

    # The announcement went out instantly; a question about what they actually
    # share can follow a beat later without anyone waiting on it.
    if shared:
        background.spawn(
            _send_shared_spark(bot, category_name, shared, a["tg_id"], b["tg_id"]),
            name=f"spark-{conv.id}",
        )

    # Watch the opening minutes: a match where nobody ever speaks is the single
    # worst first experience, so the scheduler rescues whoever did show up.
    await chat_service.watch_conversation(
        conv.id,
        {
            "a_id": a["user_id"], "a_tg": a["tg_id"],
            "b_id": b["user_id"], "b_tg": b["tg_id"],
            "category": category_slug,
            "started_at": started,
        },
    )

    # Warm the cache so the *next* pair in this category gets AI icebreakers
    # at zero latency and zero extra quota.
    background.spawn(
        suggestions.warm_icebreakers(category_name, shared),
        name=f"warm-ice-{category_slug}",
    )
    return conv.id


async def _send_shared_spark(
    bot: Bot, category_name: str, shared: list[str], *tg_ids: int
) -> None:
    """A question about the actual overlap, delivered just after the match."""
    if ai_degraded():
        return
    spark = await suggestions.shared_spark(category_name, shared)
    if not spark:
        return
    overlap = ", ".join(sorted(shared)[:3])
    for tg_id in tg_ids:
        try:
            await bot.send_message(
                tg_id, f"✨ You're both into <b>{overlap}</b> — {spark}"
            )
        except Exception:
            pass


# ── AI practice partner ─────────────────────────────────────────────────────

async def start_ai_chat(
    session: AsyncSession, bot: Bot, user_entry: dict, category_slug: str
) -> int:
    category = await category_by_slug(session, category_slug)
    category_name = category.name if category else category_slug
    config = await companion.resolve_config(session, category_slug)
    conv = await chat_service.start_conversation(
        session, user_entry["user_id"], None, category.id if category else None, is_ai=True
    )
    await chat_service.set_active(
        user_entry["user_id"],
        {
            "conversation_id": conv.id,
            "partner_id": None,
            "partner_tg_id": None,
            "partner_name": config.name,
            "is_ai": True,
            "category": category_slug,
            "category_name": category_name,
            "started_at": datetime.now(UTC).timestamp(),
        },
    )
    await queue_service.update_entry(category_slug, user_entry["user_id"], ai_active=True)

    # Config is read up front so the DB session can be released before any
    # network work; the opener itself is cache-or-static, so it is instant.
    system_prompt = companion.format_prompt(
        config.prompt, category_name, name=config.name, brief=config.brief
    )
    await session.commit()

    text = await companion.opener_fast(conv.id, category_name, system_prompt)
    # Disclosed once, plainly, and then we let it just talk.
    sent = await bot.send_message(
        user_entry["tg_id"],
        f"✨ <b>{html_escape(config.name)} joined</b> — your AI practice partner, "
        f"not a human. We're still looking for one in the background.\n\n{text}",
        reply_markup=keyboards.chat_actions_keyboard(),
    )
    await keyboard_lifecycle.remember(
        keyboard_lifecycle.chat_scope(conv.id, user_entry["user_id"]),
        user_entry["tg_id"],
        sent.message_id,
        keyboard_lifecycle.CHAT_TTL,
    )
    # Still queued for a human, so "❌ Cancel search" stays meaningful — it is
    # only the "✨ Warm up with…" offer that has just been taken up.
    await keyboard_lifecycle.retire(
        bot,
        keyboard_lifecycle.queue_scope(user_entry["user_id"]),
        reply_markup=keyboards.searching_keyboard(None),
    )
    background.spawn(
        companion.warm_opener(category_name, system_prompt),
        name=f"warm-opener-{category_slug}",
    )
    return conv.id


# ── Switch-to-human offers ──────────────────────────────────────────────────

def _pair_skip_key(a_id: int, b_id: int) -> str:
    lo, hi = sorted((a_id, b_id))
    return f"{SKIP_KEY}{lo}:{hi}"


async def pair_recently_declined(a_id: int, b_id: int) -> bool:
    return bool(await get_redis().exists(_pair_skip_key(a_id, b_id)))


async def create_pending_offer(
    bot: Bot,
    a: dict,
    b: dict,
    category_slug: str,
    score: float,
    reasons: list[str],
) -> str:
    """Reserve a human pair where ≥1 side is mid-AI-chat; ask them to switch."""
    r = get_redis()
    pair_id = uuid.uuid4().hex[:12]
    awaiting = [e["user_id"] for e in (a, b) if e.get("ai_active")]
    payload = {
        "a": a, "b": b, "category": category_slug, "score": score,
        "reasons": reasons, "awaiting": awaiting, "created_at": time.time(),
    }
    pipe = r.pipeline()
    pipe.hset(PAIRS_KEY, pair_id, json.dumps(payload))
    for e in (a, b):
        pipe.set(f"{PEND_USER_KEY}{e['user_id']}", pair_id, ex=PENDING_TTL + 60)
    await pipe.execute()

    reason_lines = "\n".join(f"• {x}" for x in reasons) or "• Same goal, right now"
    for entry in (a, b):
        try:
            if entry["user_id"] in awaiting:
                await bot.send_message(
                    entry["tg_id"],
                    f"✨ <b>A great match is ready!</b>\n"
                    f"{(b if entry is a else a)['display_name']} — {score:.0f}% compatible\n"
                    f"{reason_lines}",
                    reply_markup=keyboards.switch_keyboard(),
                )
            else:
                await bot.send_message(
                    entry["tg_id"],
                    "✨ Found you a great match — connecting as soon as they confirm…",
                )
        except Exception:
            log.warning("could not deliver offer to %s", entry["user_id"])
    return pair_id


async def get_pending_for_user(user_id: int) -> tuple[str, dict] | None:
    r = get_redis()
    pair_id = await r.get(f"{PEND_USER_KEY}{user_id}")
    if not pair_id:
        return None
    raw = await r.hget(PAIRS_KEY, pair_id)
    if not raw:
        await r.delete(f"{PEND_USER_KEY}{user_id}")
        return None
    return pair_id, json.loads(raw)


async def clear_pending(pair_id: str, payload: dict) -> None:
    r = get_redis()
    pipe = r.pipeline()
    pipe.hdel(PAIRS_KEY, pair_id)
    for e in (payload["a"], payload["b"]):
        pipe.delete(f"{PEND_USER_KEY}{e['user_id']}")
    await pipe.execute()


async def accept_switch(
    session: AsyncSession, bot: Bot, user_id: int
) -> bool:
    """AI-side user accepted. Connect when nobody else is still deciding."""
    found = await get_pending_for_user(user_id)
    if not found:
        return False
    pair_id, payload = found
    payload["awaiting"] = [uid for uid in payload["awaiting"] if uid != user_id]
    r = get_redis()
    if payload["awaiting"]:
        await r.hset(PAIRS_KEY, pair_id, json.dumps(payload))
        return True

    # Everyone confirmed: end any AI conversations, then connect.
    for entry in (payload["a"], payload["b"]):
        state = await chat_service.get_active(entry["user_id"])
        if state and state.get("is_ai"):
            await chat_service.end_conversation(
                session, state["conversation_id"], "switched_to_human", bot=bot
            )
            await companion.clear_history(state["conversation_id"])
    await clear_pending(pair_id, payload)
    await connect_pair(
        session, bot, payload["a"], payload["b"], payload["category"],
        payload["score"], payload["reasons"],
    )
    return True


async def decline_switch(
    session: AsyncSession, bot: Bot, user_id: int, *, keep_searching: bool
) -> None:
    """'Stay with AI' (keep_searching=False) or 'Later' (keep_searching=True)."""
    found = await get_pending_for_user(user_id)
    if not found:
        return
    pair_id, payload = found
    await clear_pending(pair_id, payload)
    me, other = (
        (payload["a"], payload["b"])
        if payload["a"]["user_id"] == user_id
        else (payload["b"], payload["a"])
    )
    await get_redis().set(_pair_skip_key(me["user_id"], other["user_id"]), "1", ex=SKIP_TTL)

    # The other person goes straight back to the front of the search.
    await queue_service.enqueue(payload["category"], other)
    if other.get("ai_active"):
        await queue_service.update_entry(payload["category"], other["user_id"], ai_active=True)
    else:
        try:
            await bot.send_message(
                other["tg_id"], "They stayed in their current chat — searching again for you…",
                reply_markup=keyboards.searching_keyboard(),
            )
        except Exception:
            pass

    if keep_searching:
        await queue_service.enqueue(payload["category"], me)
        await queue_service.update_entry(payload["category"], me["user_id"], ai_active=True)


async def expire_stale_offers(session: AsyncSession, bot: Bot) -> int:
    """Matchmaker hook: offers unanswered for PENDING_TTL are dissolved."""
    r = get_redis()
    stale = 0
    pairs = await r.hgetall(PAIRS_KEY)
    for pair_id, raw in pairs.items():
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            await r.hdel(PAIRS_KEY, pair_id)
            continue
        if time.time() - payload.get("created_at", 0) < PENDING_TTL:
            continue
        stale += 1
        await clear_pending(pair_id, payload)
        for entry in (payload["a"], payload["b"]):
            await queue_service.enqueue(payload["category"], entry)
            if entry.get("ai_active"):
                await queue_service.update_entry(
                    payload["category"], entry["user_id"], ai_active=True
                )
            elif entry["user_id"] not in payload["awaiting"]:
                try:
                    await bot.send_message(
                        entry["tg_id"],
                        "That match didn't confirm in time — back in the queue!",
                        reply_markup=keyboards.searching_keyboard(),
                    )
                except Exception:
                    pass
    return stale
