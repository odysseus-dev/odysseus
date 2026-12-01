from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDITOR_CHROME = (ROOT / "static" / "js" / "editor" / "editor-chrome.js").read_text()
QUICK_EDIT = (ROOT / "static" / "js" / "editor" / "quick-edit" / "quick-edit.js").read_text()
CSS = (ROOT / "static" / "css" / "13-image-editor.css").read_text()


def test_toolbar_is_wrapped_for_an_overlay_chevron():
    assert "toolbarWrap.className = 'ge-toolbar-wrap';" in EDITOR_CHROME
    assert "toolbarMore.className = 'ge-tool-more';" in EDITOR_CHROME
    assert "toolbarMore.textContent = '\\u203A';" in EDITOR_CHROME
    assert "toolbarWrap.appendChild(toolbar);" in EDITOR_CHROME
    assert "toolbarWrap.appendChild(toolbarMore);" in EDITOR_CHROME
    assert "toolbar.scrollBy(" in EDITOR_CHROME


def test_chevron_visibility_is_synced_to_scroll():
    assert "const syncMore = () => {" in EDITOR_CHROME
    assert "toolbarMore.classList.toggle('is-visible'" in EDITOR_CHROME
    assert "toolbar.addEventListener('scroll', syncMore" in EDITOR_CHROME


def test_chevron_css():
    assert ".ge-toolbar-wrap { display: contents; }" in CSS
    assert ".ge-tool-more { display: none; }" in CSS
    assert ".ge-tool-more.is-visible { display: flex; }" in CSS
    assert "flex: 1 1 auto; min-width: 0;" in CSS


def test_quick_edit_bar_is_clamped_off_the_tool_rail():
    assert "wrap.offsetHeight || 0" in QUICK_EDIT
    assert "rail.getBoundingClientRect().bottom" in QUICK_EDIT
    assert "const maxLift = Math.round(hostTop - 14 - barH" in QUICK_EDIT
    assert "_settleMobileChrome" in QUICK_EDIT
    assert "new MutationObserver(_settleMobileChrome)" in QUICK_EDIT



def test_blanket_button_inflation_is_gone():
    # The 44px rule must not apply to every editor button (it inflated the top
    # menu row and clipped labels); it is scoped to the sheet footers instead.
    assert "body.ge-editor-open .ge-btn," not in CSS
    assert "body.ge-editor-open .ge-btn-sm {" not in CSS
    assert ".ge-layers-footer .ge-btn," in CSS
    assert ".ge-editor-footer .ge-btn," in CSS


def test_panels_button_is_last_in_the_header():
    assert "order: 1;" in CSS
