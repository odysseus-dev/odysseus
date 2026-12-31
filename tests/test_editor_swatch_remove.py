from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANELS = ROOT / "static/js/editor/panels/panels.js"
PICKER = ROOT / "static/js/colorPicker.js"
CSS = ROOT / "static/css/13-image-editor.css"


def test_swatch_panel_can_remove_individual_swatches():
    src = PANELS.read_text(encoding="utf-8")
    assert "removeRecentColor" in src
    assert "clearRecentColors" in src
    assert "swatchBody.addEventListener('contextmenu'" in src
    assert "openSwatchMenu(e, row === favRow ? 'fav' : row === recentRow ? 'rec' : 'sug', btn.dataset.hex);" in src
    assert "['Remove from Favorites'" in src
    assert "['Remove from Recent'" in src
    assert "['Save to Favorites'" in src


def test_swatch_rows_have_clear_buttons():
    src = PANELS.read_text(encoding="utf-8")
    assert "const makeClearButton = (label, onClick) => {" in src
    assert "const recClear = makeClearButton('Clear recent colours'" in src
    assert "const favClear = makeClearButton('Clear favorite colours'" in src
    assert "recClear.hidden = !recs.length;" in src
    assert "favClear.hidden = !favs.length;" in src


def test_color_picker_exports_remove_helpers():
    src = PICKER.read_text(encoding="utf-8")
    assert "export function removeRecentColor(hex) {" in src
    assert "export function clearRecentColors() {" in src


def test_swatch_menu_styles():
    css = CSS.read_text(encoding="utf-8")
    assert ".ge-swatch-menu {" in css
    assert ".ge-swatch-menu-item {" in css
    assert ".ge-swatch-clear {" in css
