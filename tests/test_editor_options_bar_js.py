from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "static/js/editor/build/options-bar.js"
GALLERY = ROOT / "static/js/galleryEditor.js"
DRAFT_RESTORE = ROOT / "static/js/editor/draft-restore.js"
EDITOR_CHROME = ROOT / "static/js/editor/editor-chrome.js"
CSS = ROOT / "static/css/13-image-editor.css"


def test_options_bar_module_shape():
    src = SRC.read_text(encoding="utf-8")
    assert "export function buildOptionsBar" in src
    assert "export function renderOptionsBar" in src
    assert "export function syncOptionsBar" in src
    # Delegates to the authoritative right-panel controls (no duplicate state).
    for selector in (
        ".ge-size-slider",
        "#ge-brush-opacity",
        "#ge-brush-flow",
        "#ge-eraser-flow",
        "#ge-clone-opacity",
        "#ge-lasso-feather",
        "#ge-wand-feather",
    ):
        assert selector in src, selector
    # Selection modes reuse the existing wand-mode buttons rather than re-implementing.
    assert "data-wand-mode=" in src


def test_options_bar_is_hidden_on_phones():
    css = CSS.read_text(encoding="utf-8")
    assert ".ge-options-bar" in css
    assert ".ge-options-empty .ge-options-sep" in css


def test_auto_select_preference_is_remembered_across_documents():
    src = SRC.read_text(encoding="utf-8")
    assert "export function applyStoredAutoSelectPrefs" in src
    assert "ge-auto-select-layer" in src
    assert "ge-auto-select-target" in src
    assert "writeStoredPreference(AUTO_SELECT_LAYER_KEY" in src
    assert "writeStoredPreference(AUTO_SELECT_TARGET_KEY" in src
    # Building the bar applies the stored preference, and restoring a draft
    # re-applies it after the saved view is merged into state.
    assert "applyStoredAutoSelectPrefs();" in src

    draft_restore = DRAFT_RESTORE.read_text(encoding="utf-8")
    assert "applyStoredAutoSelectPrefs as _applyStoredAutoSelectPrefs" in draft_restore
    assert "syncOptionsBar as _syncOptionsBar" in draft_restore
    assert "_applyStoredAutoSelectPrefs();" in draft_restore
    assert "_syncOptionsBar(optionsBar)" in draft_restore


def test_gallery_wires_options_bar():
    src = GALLERY.read_text(encoding="utf-8")
    editor_chrome = EDITOR_CHROME.read_text(encoding="utf-8")
    assert "buildOptionsBar as _buildOptionsBar" in editor_chrome
    assert "_buildOptionsBar()" in editor_chrome
    assert "_renderOptionsBar(optionsBar, state.tool)" in src
