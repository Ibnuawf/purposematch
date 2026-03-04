"""Anonymous conversation lifecycle + privacy-first message buffering.

Active-chat state lives in Redis for the hot relay path:
  chat:active:{user_id} -> {"conversation_id", "partner_id", "is_ai", "category",
                            "partner_name", "started_at"}
Message contents are kept ONLY in a capped Redis buffer with a 24h TTL
(chat:buffer:{conversation_id}) and are persisted to the DB exclusively when a
report is filed — that buffer is the "conversation evidence" store.
"""

import json
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_redis
from app.db.models import Conversation, ConversationMessage

ACTIVE_KEY = "chat:active:"
BUFFER_KEY = "chat:buffer:"
BUFFER_LIMIT = 200
BUFFER_TTL = 24 * 3600

LAST_KEY = "chat:last:"
SPOKE_KEY = "chat:spoke:"     # {conv_id}:{user_id} — did this side ever say anything?
NUDGE_KEY = "chat:nudged:"    # one icebreaker nudge per conversation
GHOST_KEY = "chat:watch"      # hash conv_id -> JSON, watched for a silent start
ICE_OFFER_KEY = "chat:iceoffer:"  # {conv_id} — the questions both sides were shown
ICE_SENT_KEY = "chat:icesent:"    # {conv_id}:{user_id} — single-use send marker
SPOKE_TTL = 2 * 3600
NUDGE_TTL = 3600


# ── Redis state ─────────────────────────────────────────────────────────────

async def get_active(user_id: int) -> dict[str, Any] | None:
    raw = await get_redis().get(f"{ACTIVE_KEY}{user_id}")
    return json.loads(raw) if raw else None


async def set_active(user_id: int, state: dict[str, Any]) -> None:
    await get_redis().set(f"{ACTIVE_KEY}{user_id}", json.dumps(state))


async def clear_active(*user_ids: int) -> None:
    keys = [f"{ACTIVE_KEY}{uid}" for uid in user_ids if uid]
    if keys:
        await get_redis().delete(*keys)


async def touch_activity(conversation_id: int) -> None:
    await get_redis().set(f"{LAST_KEY}{conversation_id}", time.time())


async def last_activity(conversation_id: int) -> float | None:
    raw = await get_redis().get(f"{LAST_KEY}{conversation_id}")
    return float(raw) if raw else None


# ── Did anyone actually speak? (ghost detection) ────────────────────────────

async def mark_spoke(conversation_id: int, user_id: int) -> None:
    await get_redis().set(
        f"{SPOKE_KEY}{conversation_id}:{user_id}", "1", ex=SPOKE_TTL
    )


async def has_spoken(conversation_id: int, user_id: int) -> bool:
    return bool(await get_redis().exists(f"{SPOKE_KEY}{conversation_id}:{user_id}"))


async def watch_conversation(conversation_id: int, payload: dict[str, Any]) -> None:
    """Register a fresh human match for the silent-start check."""
    await get_redis().hset(GHOST_KEY, str(conversation_id), json.dumps(payload))


async def watched_conversations() -> dict[int, dict[str, Any]]:
    raw = await get_redis().hgetall(GHOST_KEY)
    out: dict[int, dict[str, Any]] = {}
    for conv_id, value in raw.items():
        try:
            out[int(conv_id)] = json.loads(value)
        except (ValueError, json.JSONDecodeError):
            continue
    return out


async def unwatch_conversation(conversation_id: int) -> None:
    await get_redis().hdel(GHOST_KEY, str(conversation_id))


async def nudge_once(conversation_id: int) -> bool:
    """True the first time only — used to send at most one freeze nudge."""
    return bool(
        await get_redis().set(f"{NUDGE_KEY}{conversation_id}", "1", nx=True, ex=NUDGE_TTL)
    )


async def buffer_message(
    conversation_id: int, sender_id: int | None, content_type: str, text: str | None
) -> None:
    r = get_redis()
    key = f"{BUFFER_KEY}{conversation_id}"
    entry = json.dumps(
        {"sender_id": sender_id, "type": content_type, "text": text, "ts": time.time()},
        ensure_ascii=False,
    )
    pipe = r.pipeline()
    pipe.rpush(key, entry)
    pipe.ltrim(key, -BUFFER_LIMIT, -1)
    pipe.expire(key, BUFFER_TTL)
    await pipe.execute()


async def read_buffer(conversation_id: int) -> list[dict[str, Any]]:
    raw = await get_redis().lrange(f"{BUFFER_KEY}{conversation_id}", 0, -1)
    return [json.loads(x) for x in raw]


# ── DB lifecycle ────────────────────────────────────────────────────────────

async def start_conversation(
    session: AsyncSession,
    user_a_id: int,
    user_b_id: int | None,
    category_id: int | None,
    *,
    is_ai: bool = False,
    score: float | None = None,
    reasons: list[str] | None = None,
) -> Conversation:
    conv = Conversation(
        user_a_id=user_a_id,
        user_b_id=user_b_id,
        is_ai=is_ai,
        category_id=category_id,
        compatibility_score=score,
        match_reasons=reasons or [],
        started_at=datetime.now(UTC),
    )
    session.add(conv)
    await session.flush()
    await touch_activity(conv.id)
    return conv


async def end_conversation(
    session: AsyncSession, conversation_id: int, reason: str, *, bot=None
) -> Conversation | None:
    """End a conversation and tear down everything that described it.

    Pass `bot` to also retire the match card's buttons — this is the single
    choke point every end path funnels through, so doing it here is what keeps
    "🚪 End chat" from staying tappable on a dead conversation.
    """
    conv = await session.get(Conversation, conversation_id)
    if conv is None or conv.ended_at is not None:
        return conv
    conv.ended_at = datetime.now(UTC)
    conv.end_reason = reason
    await session.flush()
    await clear_active(conv.user_a_id, conv.user_b_id or 0)

    # Drop the per-conversation scratch keys. `chat:last:` in particular used to
    # survive forever, leaking one key per conversation.
    r = get_redis()
    keys = [
        f"{LAST_KEY}{conversation_id}",
        f"{NUDGE_KEY}{conversation_id}",
        f"{ICE_OFFER_KEY}{conversation_id}",
    ]
    keys += [
        f"{SPOKE_KEY}{conversation_id}:{uid}"
        for uid in (conv.user_a_id, conv.user_b_id)
        if uid
    ]
    keys += [
        f"{ICE_SENT_KEY}{conversation_id}:{uid}"
        for uid in (conv.user_a_id, conv.user_b_id)
        if uid
    ]
    pipe = r.pipeline()
    pipe.delete(*keys)
    pipe.hdel(GHOST_KEY, str(conversation_id))
    await pipe.execute()

    if bot is not None:
        # Spawned, not awaited: a Telegram failure must never abort teardown
        # halfway and leave chat:active:* populated, which would make the
        # scheduler re-process that key on every tick forever.
        from app.core import background
        from app.services import keyboard_lifecycle

        background.spawn(
            keyboard_lifecycle.retire_many(
                bot,
                *(
                    keyboard_lifecycle.chat_scope(conversation_id, uid)
                    for uid in (conv.user_a_id, conv.user_b_id)
                    if uid
                ),
            ),
            name=f"retire-kb-{conversation_id}",
        )
    return conv


async def offer_icebreakers(conversation_id: int, questions: list[str]) -> None:
    """Remember what we offered, so a button tap can send the exact same text."""
    await get_redis().set(
        f"{ICE_OFFER_KEY}{conversation_id}",
        json.dumps(questions, ensure_ascii=False),
        ex=BUFFER_TTL,
    )


async def offered_icebreakers(conversation_id: int) -> list[str]:
    raw = await get_redis().get(f"{ICE_OFFER_KEY}{conversation_id}")
    if not raw:
        return []
    try:
        return list(json.loads(raw))
    except (ValueError, TypeError):
        return []


async def claim_icebreaker(conversation_id: int, user_id: int) -> bool:
    """One icebreaker send per person per conversation.

    `nx` is the point: a double-tap arrives with the second callback already in
    flight, so editing the buttons away is not a guard.
    """
    return bool(
        await get_redis().set(
            f"{ICE_SENT_KEY}{conversation_id}:{user_id}", "1", nx=True, ex=BUFFER_TTL
        )
    )


async def bump_message_count(session: AsyncSession, conversation_id: int, sender_id: int) -> None:
    conv = await session.get(Conversation, conversation_id)
    if conv is None:
        return
    if sender_id == conv.user_a_id:
        conv.messages_a += 1
    else:
        conv.messages_b += 1
    await session.flush()


async def persist_evidence(session: AsyncSession, conversation_id: int) -> int:
    """Copy the Redis buffer into conversation_messages (called on report)."""
    existing = (
        await session.execute(
            select(ConversationMessage.id).where(
                ConversationMessage.conversation_id == conversation_id
            )
        )
    ).first()
    if existing:
        return 0
    buffered = await read_buffer(conversation_id)
    for msg in buffered:
        session.add(
            ConversationMessage(
                conversation_id=conversation_id,
                sender_id=msg.get("sender_id"),
                content_type=msg.get("type", "text"),
                content_text=msg.get("text"),
                sent_at=datetime.fromtimestamp(msg.get("ts", time.time()), tz=UTC),
            )
        )
    await session.flush()
    return len(buffered)


async def user_history(
    session: AsyncSession, user_id: int, limit: int = 50
) -> list[Conversation]:
    stmt = (
        select(Conversation)
        .where((Conversation.user_a_id == user_id) | (Conversation.user_b_id == user_id))
        .order_by(Conversation.started_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())
