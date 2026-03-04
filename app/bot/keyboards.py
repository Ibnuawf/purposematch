from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

from app.bot import links
from app.db.models import Category


def webapp_keyboard(tab: str, label: str) -> InlineKeyboardMarkup:
    """A single button that opens the Mini App on a specific tab."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, web_app=WebAppInfo(url=links.miniapp_url(tab)))]
        ]
    )


def find_partner_keyboard(text: str = "🔍 Find a partner") -> InlineKeyboardMarkup:
    """One way out of a dead end — used where the full menu would be noise."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data="menu:match")]]
    )


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Find a partner", callback_data="menu:match")],
            [
                InlineKeyboardButton(
                    text="👤 My profile",
                    web_app=WebAppInfo(url=links.miniapp_url("profile")),
                ),
                InlineKeyboardButton(text="🎁 Invite friends", callback_data="menu:invite"),
            ],
            [InlineKeyboardButton(text="💎 Premium", callback_data="menu:premium")],
        ]
    )


def categories_keyboard(
    categories: list[Category],
    page: int = 0,
    per_page: int = 8,
    counts: dict[str, int] | None = None,
) -> InlineKeyboardMarkup:
    """Category picker. `counts` adds a live "people searching" badge per row."""
    counts = counts or {}
    start = page * per_page
    chunk = categories[start : start + per_page]
    rows = []
    for c in chunk:
        waiting = counts.get(c.slug, 0)
        label = f"{c.icon} {c.name}"
        if waiting:
            label += f" · 🟢 {waiting}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"cat:{c.slug}")])
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"catpage:{page - 1}"))
    if start + per_page < len(categories):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"catpage:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def searching_keyboard(practice_with: str | None = None) -> InlineKeyboardMarkup:
    """Cancel, plus — in practice categories — an immediate AI warm-up.

    Offering this up front matters: waiting for the fallback timer to fire tells
    the user the app is empty, whereas a practice partner is a real choice.
    """
    rows = []
    if practice_with:
        rows.append(
            [InlineKeyboardButton(text=f"✨ Warm up with {practice_with}", callback_data="ai:now")]
        )
    rows.append([InlineKeyboardButton(text="❌ Cancel search", callback_data="q:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def ai_offer_keyboard(practice_with: str = "our AI partner") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"✨ Warm up with {practice_with}", callback_data="ai:accept")],
            [InlineKeyboardButton(text="⏳ Keep waiting quietly", callback_data="ai:decline")],
        ]
    )


def switch_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✨ Switch to human match", callback_data="sw:accept")],
            [
                InlineKeyboardButton(text="🤖 Stay with AI", callback_data="sw:stay"),
                InlineKeyboardButton(text="🕐 Later", callback_data="sw:later"),
            ],
        ]
    )


def chat_actions_keyboard(
    timer_enabled: bool = True,
    *,
    conversation_id: int | None = None,
    icebreaker_count: int = 0,
    translate: bool = False,
) -> InlineKeyboardMarkup:
    """Actions for a live chat.

    The optional rows are keyword-only and default off, so a bare call still
    renders exactly what it always did.

    `icebreaker_count` adds "💡 Send N" buttons that fire the numbered question
    from the message body straight to the partner — the questions themselves are
    far too long to fit on a button.
    """
    rows = []
    if conversation_id is not None and icebreaker_count > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"💡 Send {n}", callback_data=f"ice:s:{conversation_id}:{n - 1}"
                )
                for n in range(1, icebreaker_count + 1)
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="💡 Icebreaker", callback_data="chat:ice"),
            InlineKeyboardButton(text="🧭 Topic idea", callback_data="chat:topic"),
        ]
    )
    if translate:
        rows.append(
            [InlineKeyboardButton(text="🌐 Translate their last message",
                                  callback_data="chat:tr")]
        )
    rows.append(
        [
            InlineKeyboardButton(text="🚪 End chat", callback_data="chat:end"),
            InlineKeyboardButton(text="🚩 Report", callback_data="chat:report"),
        ]
    )
    if timer_enabled:
        rows.insert(-1, [InlineKeyboardButton(text="⏱️ Timer", callback_data="chat:timer")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rating_keyboard(conversation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⭐" * n, callback_data=f"rate:{conversation_id}:{n}"
                )
                for n in range(1, 6)
            ],
            [
                InlineKeyboardButton(
                    text="⭐ Favourite partner", callback_data=f"fav:{conversation_id}"
                ),
                InlineKeyboardButton(
                    text="🔁 Reconnect later", callback_data=f"reconnect:{conversation_id}"
                ),
            ],
            # Offered while the good feeling is still fresh — the cheapest moment
            # to turn one conversation into a second one.
            [InlineKeyboardButton(text="🔍 Find another partner", callback_data="menu:match")],
        ]
    )


def practice_keyboard(categories: list[Category]) -> InlineKeyboardMarkup:
    """Topics for a straight-to-AI practice session (no queue)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{c.icon} {c.name}", callback_data=f"prac:{c.slug}")]
            for c in categories
        ]
    )


def jump_to_category(slug: str, text: str = "🔍 Search now") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=f"cat:{slug}")]]
    )


def share_keyboard(url: str, text: str = "📣 Invite a friend") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, url=url)]]
    )


def search_and_share_keyboard(slug: str, share_link: str | None) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="🔍 Search again", callback_data=f"cat:{slug}")]]
    if share_link:
        rows.append([InlineKeyboardButton(text="📣 Invite a friend", url=share_link)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def edit_profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Add my interests", callback_data="profile:edit")]
        ]
    )


def post_reveal_keyboard(conversation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🤝 Ask to exchange usernames", callback_data=f"pr:{conversation_id}"
                )
            ]
        ]
    )


def post_reveal_answer_keyboard(conversation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Yes, share mine", callback_data=f"pra:{conversation_id}:yes"
                ),
                InlineKeyboardButton(
                    text="❌ No thanks", callback_data=f"pra:{conversation_id}:no"
                ),
            ]
        ]
    )


def favourites_keyboard(entries: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """[(partner_id, alias)] → one "invite to chat" button each."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"💬 Invite {alias}", callback_data=f"favchat:{partner_id}"
                )
            ]
            for partner_id, alias in entries
        ]
    )


def report_reason_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📧 Spam", callback_data="rep:spam")],
            [InlineKeyboardButton(text="💸 Scam", callback_data="rep:scam")],
            [InlineKeyboardButton(text="😡 Harassment", callback_data="rep:harassment")],
            [InlineKeyboardButton(text="❓ Other", callback_data="rep:other")],
            [InlineKeyboardButton(text="◀️ Back", callback_data="rep:cancel")],
        ]
    )


def reveal_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Yes, reveal mine too", callback_data="reveal:yes"),
                InlineKeyboardButton(text="❌ No thanks", callback_data="reveal:no"),
            ]
        ]
    )
