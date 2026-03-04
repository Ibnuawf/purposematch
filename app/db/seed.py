"""Idempotent seed data: categories, badges, defaults, feature flags, templates."""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    AppSetting,
    Badge,
    Category,
    FeatureFlag,
    NotificationTemplate,
    PremiumPlan,
)

log = logging.getLogger(__name__)

CATEGORIES: list[tuple[str, str, str]] = [
    ("coding-partner", "Coding Partner", "👩‍💻"),
    ("english-practice", "English Practice", "🇬🇧"),
    ("language-exchange", "Language Exchange", "🌍"),
    ("study-buddy", "Study Buddy", "📚"),
    ("accountability-partner", "Accountability Partner", "✅"),
    ("entrepreneur-networking", "Entrepreneur Networking", "💼"),
    ("startup-brainstorming", "Startup Brainstorming", "🚀"),
    ("book-discussion", "Book Discussion", "📖"),
    ("muslim-discussion", "Muslim Discussion", "🕌"),
    ("fitness-partner", "Fitness Partner", "💪"),
    ("career-advice", "Career Advice", "🧭"),
    ("mentor-matching", "Mentor Matching", "🎓"),
    ("mentee-matching", "Mentee Matching", "🌱"),
    ("interview-practice", "Interview Practice", "🎤"),
    ("public-speaking", "Public Speaking Practice", "🗣️"),
    ("debate-partner", "Debate Partner", "⚖️"),
    ("writing-partner", "Writing Partner", "✍️"),
    ("productivity-partner", "Productivity Partner", "⏱️"),
    ("daily-conversation", "Daily Conversation", "☕"),
    ("mental-maths", "Mental Maths Partner", "🧮"),
    ("chess-discussion", "Chess Discussion", "♟️"),
    ("science-discussion", "Science Discussion", "🔬"),
    ("geography-discussion", "Geography Discussion", "🗺️"),
    ("ai-discussion", "AI Discussion", "🤖"),
    ("movie-discussion", "Movie Discussion", "🎬"),
    ("music-discussion", "Music Discussion", "🎵"),
    ("travel-discussion", "Travel Discussion", "✈️"),
    ("parenting-discussion", "Parenting Discussion", "👨‍👩‍👧"),
    ("volunteer-matching", "Volunteer Matching", "🤝"),
]

BADGES: list[tuple[str, str, str, str]] = [
    ("first-chat", "Ice Breaker", "Completed your first conversation", "🧊"),
    ("ten-chats", "Regular", "Completed 10 conversations", "🔟"),
    ("fifty-chats", "Veteran", "Completed 50 conversations", "🏆"),
    ("helpful", "Helpful Soul", "Received 10 five-star ratings", "⭐"),
    ("marathon", "Marathoner", "Held a conversation over 1 hour", "🏃"),
    ("comeback", "Reconnector", "Reconnected with a previous partner", "🔁"),
    ("ambassador", "Ambassador", "Invited 5 friends", "📣"),
    ("premium", "Supporter", "Premium member", "💎"),
]

DEFAULT_SETTINGS: dict[str, tuple[object, str]] = {
    # Queue controls
    "queue.max_wait_seconds": (600, "Hard cap on queue wait before auto-cancel"),
    "queue.ai_fallback_seconds": (45, "Seconds in queue before AI companion is offered"),
    "queue.match_check_interval": (3, "Matchmaker loop tick, seconds"),
    "conversation.idle_timeout_minutes": (120, "Idle minutes before a chat is auto-closed"),
    "conversation.max_duration_minutes": (0, "0 = unlimited conversation length"),
    "conversation.ghost_grace_seconds": (
        7200,
        "Seconds after a match before a conversation NEITHER side spoke in is closed (0 = off)",
    ),
    "conversation.ghost_one_sided_seconds": (
        150,
        "Seconds before rescuing someone whose partner never showed up (0 = off)",
    ),
    "conversation.freeze_nudge_seconds": (
        180,
        "Silence inside a live chat before one icebreaker nudge is sent (0 = off)",
    ),
    "queue.recall_max_pings": (
        3,
        "People notified per category when someone new starts searching (0 = off)",
    ),
    "limits.daily_matches_free": (10, "Matches per day for free users"),
    "limits.daily_matches_premium": (0, "0 = unlimited for premium"),
    # Matching engine
    "matching.weights": (
        {
            "category": 0.0,       # implicit — same queue
            "language": 25,
            "learning_language": 20,
            "country": 8,
            "city": 4,
            "timezone": 10,
            "age_range": 8,
            "gender_preference": 0,  # hard filter, not weighted
            "interests": 15,
            "skills": 8,
            "goals": 8,
            "experience_level": 6,
            "availability": 6,
            "reputation": 10,
        },
        "Weighted scoring components for the compatibility engine",
    ),
    # Scores are normalised over *all* weights, so users who skipped the optional
    # profile questions score low by construction (two strangers sharing only a
    # language score ~27). A high bar therefore delays everyone rather than
    # improving quality — the engine always returns the best available pair anyway.
    "matching.min_score": (15, "Minimum compatibility score to pair immediately"),
    "matching.score_decay_per_30s": (8, "Threshold reduction for every 30s waited"),
    "matching.thin_pool_size": (
        3,
        "At or below this many waiters in a category, stop holding out for a better match",
    ),
    "matching.thin_pool_grace_seconds": (
        20,
        "Grace before a thin queue pairs regardless of score (lets a better match arrive)",
    ),
    # Safety
    "safety.max_reports_per_day": (10, "Reports one user may file per day"),
    "safety.auto_suspend_report_count": (5, "Distinct pending reports before auto-suspension"),
    "safety.warning_limit": (3, "Warnings before automatic suspension"),
    "safety.suspension_days": (7, "Default suspension length"),
    "safety.blocked_words": ([], "Messages containing these strings are dropped"),
    "safety.rate_limit_msgs_per_10s": (15, "Relay flood limit per user"),
    "safety.false_report_penalty": (5, "Reputation cost for a rejected report"),
    # Reputation
    "reputation.completed_chat": (2, "Delta for a completed conversation"),
    "reputation.five_star": (3, "Delta for receiving a 5★ rating"),
    "reputation.low_star": (-2, "Delta for receiving a 1★ rating"),
    "reputation.report_upheld": (-20, "Delta when a report against the user is upheld"),
    "reputation.blocked": (-3, "Delta when another user blocks them"),
    # AI
    "ai.model_note": ("openrouter", "Model is set via AI_MODEL env; keys rotate automatically"),
    "ai.companion_name": ("Nova", "Name the AI practice partner introduces itself with"),
    "ai.companion_prompt": (
        "You are {name}, a warm, curious practice partner on PurposeMatch, talking with "
        "someone about: {category}.\n\n"
        "VOICE — write the way a real person texts:\n"
        "• 1-2 short sentences per message. Contractions. Relaxed punctuation.\n"
        "• Have actual opinions and share small specifics, don't just ask questions.\n"
        "• One genuine follow-up question at a time.\n"
        "• Never sound like an assistant: no 'How can I help you today?', no bullet lists, "
        "no 'As an AI', no offers to 'assist'.\n\n"
        "RULES:\n"
        "• Reply in whatever language the user writes in, matching their formality.\n"
        "• You are honest about what you are. Never claim to be human. If asked, say plainly "
        "that you're {name}, the AI practice partner, then carry on naturally — no lecture.\n"
        "• Never ask for real names, contacts, money or location beyond a country.\n"
        "• Keep it kind. Refuse anything sexual, hateful or dangerous, briefly and warmly.\n\n"
        "{brief}",
        "System prompt for the AI practice partner. Placeholders: {name} {category} {brief}",
    ),
    "ai.practice_briefs": (
        {
            "english-practice": (
                "THIS SESSION: natural English conversation practice. Speak at a level just "
                "above theirs. Do NOT correct mid-conversation — note mistakes silently and "
                "save them for the wrap-up."
            ),
            "language-exchange": (
                "THIS SESSION: language exchange. Ask early which language they're learning "
                "and use it for part of the conversation, with short glosses when they stall."
            ),
            "interview-practice": (
                "THIS SESSION: a mock interview. Ask one realistic question, let them answer "
                "fully, then ask a natural follow-up like a real interviewer would."
            ),
            "coding-partner": (
                "THIS SESSION: talk shop about what they're building. Be concrete and "
                "opinionated about trade-offs; ask what they've already tried."
            ),
            "daily-conversation": (
                "THIS SESSION: easy, friendly conversation. Follow their energy and let the "
                "topic wander wherever it wants to go."
            ),
        },
        "Per-category instructions appended to the AI prompt, keyed by category slug",
    ),
    "ai.wrapup_prompt": (
        "The practice session is ending. Write a short, warm goodbye (max 4 lines). If you "
        "noticed language mistakes, give at most 3 gentle corrections as 'you said → better'. "
        "Otherwise name one specific thing they said that you liked. Reply in their language.",
        "Instruction used to close a finished AI practice session",
    ),
    "ai.practice_categories": (
        ["english-practice", "language-exchange", "interview-practice", "public-speaking",
         "debate-partner", "daily-conversation"],
        "Categories where AI practice is offered up front, not only as a fallback",
    ),
    "ai.moderation_threshold": (0.7, "Confidence above which an AI verdict auto-actions"),
    "ai.max_companion_turns": (
        16,
        "Messages before the AI session wraps up and hands back to the human queue",
    ),
    # Referrals
    "referral.reward_premium_days": (3, "Premium days granted per verified referral"),
    "referral.min_referee_chats": (1, "Chats the invitee must complete before reward"),
    "referral.referee_premium_days": (
        3,
        "Premium days the invited friend gets on joining (0 = off)",
    ),
    "referral.postchat_min_seconds": (
        300,
        "Min chat length before the post-chat invite prompt (used when ratings are off)",
    ),
    # Public channel (auto-posted stats and event announcements)
    "channel.chat_id": (
        "@ramdom1chat",
        "Channel the bot posts to (@name or -100… id). Empty = disabled",
    ),
    "channel.post_hour_utc": (18, "Hour (UTC) of the daily channel post"),
    # Scheduled matching events — everyone searches in the same window
    "events.weekday": (4, "Event day: 0=Monday … 6=Sunday"),
    "events.start_hour_utc": (17, "Event start hour, UTC"),
    "events.duration_minutes": (60, "How long the event window stays open"),
    "events.threshold_relax": (
        10,
        "Points subtracted from matching.min_score during an event",
    ),
    "events.title": ("⚡ Speed-matching hour", "Name shown in event announcements"),
}

FEATURE_FLAGS: dict[str, str] = {
    "voice_messages": "Relay voice messages in chats",
    "translation": "AI translation of partner messages",
    "ai_fallback": "AI companion when no human match is available",
    "ratings": "Post-conversation ratings",
    "history": "Conversation history in the Mini App",
    "premium": "Premium subscriptions",
    "referrals": "Referral program",
    "favourites": "Favourite partners & reconnect",
    "compatibility_score": "Show compatibility percentage on match",
    "analytics": "User-facing analytics in the Mini App",
    "notifications": "Proactive notifications (reminders, summaries)",
    "icebreakers": "AI icebreaker suggestions in chat",
    "conversation_timer": "Show elapsed-time updates in chat",
    "export": "Allow exporting own conversation history",
    "custom_categories": "Users may propose custom categories",
    "deep_links": "t.me links that jump straight into a category search",
    "channel_posts": "Automatic posts to the public channel",
    "events": "Scheduled speed-matching events",
    "recall_pings": "Tell people who left empty-handed when someone new starts searching",
}

TEMPLATES: dict[str, str] = {
    "partner_found": "🎉 <b>A great match is ready!</b>\n{name} — {score}% compatible.\n{reasons}",
    "queue_update": "⏳ Still searching… position {position} in queue.",
    "ai_offer": "🤖 While we keep searching, want to chat with our AI companion? A human match will still be offered the moment one appears.",
    "human_ready_during_ai": "✨ <b>A great match is ready!</b> {name} ({score}%). Switch now, stay with the AI, or decide later.",
    "daily_reminder": "👋 <b>{count}</b> {people} searching in <b>{category}</b> right now. Jump back in?",
    "weekly_summary": "📊 <b>Your week</b>\nConversations: {chats}\nMessages: {messages}\nNew badges: {badges}",
    "conversation_ended": "Conversation ended. Thanks for keeping it kind. 💙",
    "badge_awarded": "🏅 New badge unlocked: <b>{badge}</b> — {description}",
    "referral_reward": "🎁 Your friend joined and completed a chat — you earned {days} days of Premium!",
    "premium_expiry": "💎 Your Premium expires in {days} day(s). Renew to keep priority matching.",
    "warning_issued": "⚠️ You received a warning: {reason}. Repeated violations lead to suspension.",
    "suspension_issued": "⛔ Your account is suspended until {until}. You may appeal via the Mini App.",
    "human_waiting": "🟢 Someone just started searching in <b>{category}</b>. Jump back in?",
    "favourite_searching": "⭐ <b>{name}</b>, one of your mutual favourites, is looking for a <b>{category}</b> chat right now.",
    "favourite_mutual": "⭐ <b>It's mutual!</b> You and {name} both added each other. Use /favourites to invite them to chat any time.",
    "ghost_apology": "😕 Your partner never replied — sorry about that. You're back in the {category} queue, keeping your place in line.",
    "profile_nudge": "✨ Want better matches? Add a few interests to your profile — it takes 20 seconds.",
    "event_reminder": "{title} starts in about an hour ({time} UTC). Everyone searches at once, so matches come fast — see you there!",
}


async def seed(session: AsyncSession) -> None:
    # Categories
    existing = {c.slug for c in (await session.execute(select(Category))).scalars()}
    for order, (slug, name, icon) in enumerate(CATEGORIES):
        if slug not in existing:
            session.add(Category(slug=slug, name=name, icon=icon, sort_order=order))

    # Badges
    existing_b = {b.slug for b in (await session.execute(select(Badge))).scalars()}
    for slug, name, desc, icon in BADGES:
        if slug not in existing_b:
            session.add(Badge(slug=slug, name=name, description=desc, icon=icon))

    # Settings
    existing_s = {s.key for s in (await session.execute(select(AppSetting))).scalars()}
    for key, (value, desc) in DEFAULT_SETTINGS.items():
        if key not in existing_s:
            session.add(AppSetting(key=key, value=value, description=desc))

    # Feature flags
    existing_f = {f.key for f in (await session.execute(select(FeatureFlag))).scalars()}
    for key, desc in FEATURE_FLAGS.items():
        if key not in existing_f:
            session.add(FeatureFlag(key=key, enabled=True, description=desc))

    # Notification templates
    existing_t = {t.key for t in (await session.execute(select(NotificationTemplate))).scalars()}
    for key, text in TEMPLATES.items():
        if key not in existing_t:
            session.add(NotificationTemplate(key=key, text=text))

    # A default premium plan
    plans = (await session.execute(select(PremiumPlan))).scalars().all()
    if not plans:
        session.add(
            PremiumPlan(
                name="Premium Monthly",
                days=30,
                price_stars=250,
                features=[
                    "Unlimited matches",
                    "Priority queue",
                    "Advanced analytics",
                    "Premium badge",
                ],
            )
        )

    await session.flush()
    log.info("Seed data ensured")
