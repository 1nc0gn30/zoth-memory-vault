"""Tests for Shareable Archive View Links (memory-vault workbench).

Pins the ?view= contract between the copy control, the one-shot applier, the
view allowlist, the boot-load guard, the real view/nav IDs in the workbench,
and the zero-new-innerHTML rule.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HTML = (REPO / "public" / "index.html").read_text()
JS = (REPO / "public" / "app.js").read_text()


def test_share_button_present_and_delegated():
    assert 'id="btn-share-view"' in HTML
    assert 'title="Copy shareable link to this archive view"' in HTML
    assert 'getElementById("btn-share-view").addEventListener("click", copyViewLink)' in JS


def test_oneshot_applier():
    assert "function applyViewFromURL()" in JS
    assert "function copyViewLink()" in JS
    assert "__viewLinkConsumed" in JS
    assert "var __bootView = applyViewFromURL();" in JS


def test_view_allowlisted_not_freeform():
    assert "ARCHIVE_VIEWS.includes(v)" in JS
    assert "ARCHIVE_VIEWS.includes(state.view)" in JS


def test_deep_link_skips_redundant_boot_load():
    # A linked non-overview view loads once via switchView, not twice.
    assert 'if (!__bootView || __bootView === "overview") loadOverview();' in JS


def test_serialized_ids_exist():
    for vid in ("overview", "continuity", "patterns", "watchlist",
                "conversations", "rules", "sources", "playbook"):
        assert f'id="view-{vid}"' in HTML, f"missing view {vid}"
        assert f'data-view="{vid}"' in HTML, f"missing nav {vid}"


def test_no_new_innerhtml_sinks():
    # Workbench link code uses value/textContent/switchView only; the 42
    # pre-existing app.js sinks are untouched.
    assert JS.count("innerHTML") == 42
    assert HTML.count("innerHTML") == 0
