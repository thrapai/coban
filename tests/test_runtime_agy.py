"""Tests for Antigravity menus that require owner input."""

from pathlib import Path

import pytest

from coban.runtimes.agy import AgyRuntime

_FILE_ACCESS = Path(__file__).parent / "fixtures/prompts/agy-file-access.txt"


@pytest.mark.parametrize("heading", [
    "File access outside workspace\n   /shared/settings.json",
    "File access to /shared/settings.json is outside the workspace",
])
@pytest.mark.parametrize("option", [
    "Always allow",
    "Always allow access to files in /shared for this\nconversation",
])
def test_file_access_menu_requires_owner(heading: str, option: str) -> None:
    """Keep the visible path in a permission menu for the owner."""
    screen = _FILE_ACCESS.read_text().replace("File access outside workspace\n   /shared/settings.json", heading)
    screen = screen.replace("Always allow", option)
    runtime = AgyRuntime()
    menu = runtime.pending_prompt(screen)
    assert menu is not None and menu.kind == "permission"
    assert "/shared/settings.json" in menu.text
    assert option in menu.text
    assert menu.command is None and not menu.approve_keys
    assert runtime.pending_prompt(screen.replace("> 1.", "  1.").replace("  2.", "> 2.")) == menu


def test_file_access_heading_above_divider() -> None:
    """Keep the path when the menu puts its heading above the divider."""
    screen = _FILE_ACCESS.read_text().replace("File access outside workspace\n", "")
    menu = AgyRuntime().pending_prompt(screen)
    assert menu is not None and menu.kind == "permission"
    assert "/shared/settings.json" in menu.text
    assert menu.command is None and not menu.approve_keys


@pytest.mark.parametrize("footer", ["", "\n↑/↓ Navigate · enter Confirm\nesc to cancel"])
@pytest.mark.parametrize("option", ["Personal", "Personal account for this\nconversation"])
def test_unknown_numbered_menu_requires_owner(footer: str, option: str) -> None:
    """Report an unfamiliar menu and keep its choice highlight out of the prompt identity."""
    runtime = AgyRuntime()
    screen = f"Choose an account\n> 1. {option}\n  2. Work"
    menu = runtime.pending_prompt(screen + footer)
    assert menu is not None and menu.kind == "unknown"
    assert option in menu.text
    assert menu.command is None and not menu.approve_keys
    assert runtime.pending_prompt(screen.replace("> 1.", "  1.").replace("  2.", "> 2.") + footer) == menu
    assert runtime.pending_prompt(screen.replace("> ", "  ") + footer) == (menu if footer else None)


def test_unknown_numbered_menu_after_old_command_menu() -> None:
    """Use the final menu when an older command heading is still on screen."""
    screen = "Run this command?\n1. Yes, run command\n2. No, cancel\n─────\n> 1. Personal\n  2. Work\nesc to cancel"
    menu = AgyRuntime().pending_prompt(screen)
    assert menu is not None and menu.kind == "unknown"
    assert menu.command is None and not menu.approve_keys


@pytest.mark.parametrize("tail", [
    "\n⠋ Thinking... (4s)\nesc to cancel",
    "\n─────\n>\n─────\n? for shortcuts   accept-edits · Gemini 4 Hydrogen · low",
])
def test_numbered_menu_in_scrollback_is_ignored(tail: str) -> None:
    """Ignore a menu above active output or a live composer."""
    assert AgyRuntime().pending_prompt("Choose an account\n> 1. Personal\n  2. Work" + tail) is None
