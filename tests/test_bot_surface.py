"""What the bot advertises versus what it still answers.

Trimming the published command menu is only safe if every handler survives the
trim — the menu is discovery, not capability.
"""

import re
from pathlib import Path

import pytest

from app.bot import keyboards, links
from app.main import BOT_COMMANDS

HANDLERS = Path(__file__).resolve().parents[1] / "app" / "bot" / "handlers"


def registered_commands() -> set[str]:
    """Every Command("x") filter across the handler modules."""
    found: set[str] = set()
    for path in HANDLERS.glob("*.py"):
        found |= set(re.findall(r'Command\("([a-z]+)"\)', path.read_text(encoding="utf-8")))
    return found


class TestPublishedMenu:
    def test_the_menu_is_five_verbs(self):
        assert [c for c, _ in BOT_COMMANDS] == [
            "match", "practice", "end", "favourites", "help",
        ]

    def test_every_published_command_has_a_handler(self):
        assert {c for c, _ in BOT_COMMANDS} <= registered_commands()

    def test_the_unpublished_commands_still_answer(self):
        """They left the menu, not the bot."""
        hidden = {"profile", "invite", "premium", "cancel", "report", "block",
                  "mute", "appeal", "translate", "reveal"}
        assert hidden <= registered_commands()
        assert not hidden & {c for c, _ in BOT_COMMANDS}


class TestMiniAppLinks:
    def test_a_known_tab_is_appended(self):
        assert links.miniapp_url("settings").endswith("?tab=settings")

    def test_an_unknown_tab_is_ignored_rather_than_shipped(self):
        """A typo must not produce a URL that boots to a blank screen."""
        assert "tab=" not in links.miniapp_url("privacy")

    def test_no_tab_gives_the_plain_app(self):
        assert "?" not in links.miniapp_url()

    @pytest.mark.parametrize(
        "tab,label", [("profile", "✏️ Edit full profile"), ("settings", "🛡️ Open appeals")]
    )
    def test_the_webapp_button_targets_its_tab(self, tab, label):
        button = keyboards.webapp_keyboard(tab, label).inline_keyboard[0][0]
        assert button.text == label
        assert button.web_app.url.endswith(f"?tab={tab}")

    def test_the_main_menu_opens_the_profile_tab(self):
        button = keyboards.main_menu().inline_keyboard[1][0]
        assert button.web_app.url.endswith("?tab=profile")
