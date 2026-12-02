"""Tests for archive-view keyboard hotkeys (memory-vault workbench).

Pins the digit-hotkey contract: a single document-level keydown handler maps
1-8 onto ARCHIVE_VIEWS order via switchView, stays silent while typing or
with modifier keys held, annotates rail buttons with shortcut titles, and
adds no new innerHTML sinks.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
JS = (REPO / "public" / "app.js").read_text()


def test_handler_defined_and_registered():
    assert "function handleViewHotkey(e)" in JS
    assert 'document.addEventListener("keydown", handleViewHotkey)' in JS


def test_digits_map_to_allowlisted_views():
    assert "ARCHIVE_VIEWS[n - 1]" in JS
    assert "switchView(ARCHIVE_VIEWS[n - 1])" in JS


def test_typing_and_modifier_guards():
    assert 't.tagName === "INPUT"' in JS
    assert 't.tagName === "TEXTAREA"' in JS
    assert 't.tagName === "SELECT"' in JS
    assert "t.isContentEditable" in JS
    assert "e.ctrlKey || e.metaKey || e.altKey" in JS


def test_nav_buttons_advertise_shortcuts():
    assert "Keyboard shortcut: press ${n}" in JS
    assert "ARCHIVE_VIEWS.indexOf(b.dataset.view)" in JS


def test_no_new_innerhtml_sinks():
    assert JS.count("innerHTML") == 42
