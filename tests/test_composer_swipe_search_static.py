from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CHAT = (ROOT / "static/js/chat.js").read_text(encoding="utf-8")
SLASH = (ROOT / "static/js/slashCommands.js").read_text(encoding="utf-8")
APP = (ROOT / "static/app.js").read_text(encoding="utf-8")
CSS = (ROOT / "static/css/01-agent-chat.css").read_text(encoding="utf-8")


def test_swipe_right_toggles_search_mode_and_routes_typed_text_to_searxng():
    assert "function _isSearchMode(" in CHAT
    assert "function _setSearchMode(" in CHAT
    assert "function _toggleSearchMode(" in CHAT
    assert "Storage.getToggle('search_mode'" in CHAT
    assert "Storage.setToggle('search_mode'" in CHAT
    assert "document.body.classList.toggle(SEARCH_MODE_BODY_CLASS, on)" in CHAT
    assert "body.search-mode-active .chat-input-bar" in CSS
    assert "var(--color-accent, #00aaff)" in CSS
    assert "function _wireComposerSwipeSearch(" in CHAT
    assert "bar.addEventListener('touchstart'" in CHAT
    assert "bar.addEventListener('touchend'" in CHAT
    assert "bar.addEventListener('keydown'" in CHAT
    assert "if (e.key !== 'Tab'" in CHAT
    assert "dx < 64" in CHAT
    assert "Math.abs(dy) > 50" in CHAT
    assert "if (composer.selectionStart !== composer.selectionEnd) return;" in CHAT
    assert "_toggleSearchMode();" in CHAT
    assert "_runComposerSwipeSearch" not in CHAT
    assert "await slashCommands.runInlineSearch(searchQuery);" in CHAT
    assert "export async function runInlineSearch(" in SLASH
    assert "_wireComposerSwipeSearch(composer)" in CHAT
    assert "Swipe for search mode" in APP
    assert "Swipe to swap mode" in APP
    assert "Tab to swap mode" in APP
    assert "Search with SearXNG..." in APP
    assert "Search with SearXNG..." in CHAT
