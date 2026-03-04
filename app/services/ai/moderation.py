"""AI review of reported conversations.

Runs ONLY on reported conversations, over the persisted evidence — never on
live traffic. Produces a structured verdict that moderators see next to the
report; high-confidence violations auto-apply a warning.
"""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import runtime_settings
from app.db.models import ConversationMessage, Report, SanctionType
from app.services import moderation as mod_service
from app.services.ai import gateway
from app.services.ai.client import BUDGET_MODERATION

log = logging.getLogger(__name__)

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "violation": {"type": "boolean"},
        "category": {
            "type": "string",
            "enum": ["spam", "scam", "harassment", "hate", "sexual", "other", "none"],
        },
        "confidence": {"type": "number"},
        "summary": {"type": "string"},
        "recommended_action": {
            "type": "string",
            "enum": ["none", "warning", "mute", "suspension", "ban"],
        },
    },
    "required": ["violation", "category", "confidence", "summary", "recommended_action"],
    "additionalProperties": False,
}

SYSTEM = (
    "You are a trust & safety reviewer for an anonymous chat platform. You receive a report "
    "and the transcript of the reported conversation. Assess whether the REPORTED user "
    "violated the rules (spam, scams, harassment, hate speech, sexual content toward an "
    "unwilling partner). Judge only what is in the transcript; a report alone is not evidence. "
    "Confidence is 0..1. Recommend the mildest action that addresses the behaviour."
)


async def review_report(session: AsyncSession, report_id: int) -> dict | None:
    report = await session.get(Report, report_id)
    if report is None:
        return None

    transcript_lines: list[str] = []
    if report.conversation_id:
        messages = (
            await session.execute(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == report.conversation_id)
                .order_by(ConversationMessage.id)
            )
        ).scalars()
        for msg in messages:
            who = "REPORTED" if msg.sender_id == report.reported_id else "REPORTER"
            body = msg.content_text or f"[{msg.content_type} message]"
            transcript_lines.append(f"{who}: {body}")

    prompt = (
        f"Report reason: {report.reason}\n"
        f"Reporter details: {report.details or '(none)'}\n\n"
        "Transcript (chronological):\n"
        + ("\n".join(transcript_lines) if transcript_lines else "(no transcript captured)")
    )

    # The transcript is frozen once reported, so a verdict is cacheable — this is
    # what stops an admin re-clicking "Run AI review" from spending quota again.
    verdict = await gateway.cached_complete_json(
        SYSTEM,
        [{"role": "user", "content": prompt}],
        VERDICT_SCHEMA,
        max_tokens=1024,
        budget=BUDGET_MODERATION,
        cache_key=f"verdict:{report.id}",
        ttl=3600,
    )
    if verdict is None:
        return None

    report.ai_verdict = verdict
    await session.flush()

    threshold = float(await runtime_settings.get_setting(session, "ai.moderation_threshold", 0.7))
    if (
        verdict["violation"]
        and verdict["confidence"] >= threshold
        and verdict["recommended_action"] == "warning"
    ):
        # Only warnings auto-apply; anything heavier waits for a human moderator.
        await mod_service.apply_sanction(
            session,
            report.reported_id,
            SanctionType.WARNING,
            reason=f"AI-reviewed report #{report.id}: {verdict['summary'][:200]}",
            issued_by=None,
        )
    return verdict
