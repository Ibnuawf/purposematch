"""Telegram deep-link and share-link builders.

Deep links carry a `start` payload the /start handler understands:
  ref_{code}   — referral attribution
  cat_{slug}   — jump straight into searching that category
"""

from urllib.parse import quote

from app.config import get_settings

BASE = "https://t.me/"

# The Mini App's tab bar. Whitelisted so a typo can't produce a URL that boots
# to a blank screen.
MINIAPP_TABS = frozenset({"home", "profile", "history", "premium", "settings"})


def miniapp_url(tab: str | None = None) -> str:
    """The Mini App, optionally opened straight onto one of its tabs.

    A query parameter rather than a fragment: Telegram appends its own
    `#tgWebAppData=…` to whatever fragment the URL already has, so a hash would
    have to be recovered by scanning `&`-segments. `?tab=` is left alone.
    """
    base = get_settings().miniapp_url
    if tab and tab in MINIAPP_TABS:
        joiner = "&" if "?" in base else "?"
        return f"{base}{joiner}tab={tab}"
    return base


def start_link(bot_username: str, payload: str = "") -> str:
    link = f"{BASE}{bot_username}"
    return f"{link}?start={payload}" if payload else link


def category_link(bot_username: str, slug: str) -> str:
    return start_link(bot_username, f"cat_{slug}")


def referral_link(bot_username: str, code: str) -> str:
    return start_link(bot_username, f"ref_{code}")


def share_url(link: str, text: str) -> str:
    """Telegram's native forward sheet — opens the user's chat picker."""
    return f"{BASE}share/url?url={quote(link, safe='')}&text={quote(text, safe='')}"
