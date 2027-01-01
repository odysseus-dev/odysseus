from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOPBAR = (ROOT / "static/js/editor/build/topbar.js").read_text(encoding="utf-8")
WIRE = (ROOT / "static/js/editor/wire-topbar-menus.js").read_text(encoding="utf-8")
EDITOR = (ROOT / "static/js/galleryEditor.js").read_text(encoding="utf-8")
KEYS = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
DIALOG = (ROOT / "static/js/editor/liquify-dialog.js").read_text(encoding="utf-8")
FIELD = (ROOT / "static/js/editor/liquify-field.js").read_text(encoding="utf-8")
CSS = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")


def test_filter_menu_has_liquify_entry():
    assert 'data-filter-action="liquify"' in TOPBAR
    assert "Liquify…" in TOPBAR


def test_filter_menu_wiring_opens_the_dialog():
    assert "openLiquify," in WIRE
    assert "else if (action === 'liquify') openLiquify?.();" in WIRE
    assert "import { createLiquifyDialog } from './editor/liquify-dialog.js';" in EDITOR
    assert "const _liquifyDialog = createLiquifyDialog({" in EDITOR
    assert "openLiquify: () => _openLiquifyDialog()," in EDITOR


def test_ctrl_shift_x_opens_liquify():
    assert "openLiquify" in KEYS
    assert "if (e.shiftKey && !e.altKey && e.code === 'KeyX') { e.preventDefault(); e.stopPropagation(); openLiquify?.(); return; }" in KEYS


def test_dialog_exposes_photoshop_tools_and_apply_cancel():
    for tool in [
        "forward", "smooth", "twirl", "pucker", "bloat", "pushleft",
        "mirror", "turbulence", "reconstruct", "freeze", "thaw",
    ]:
        assert f"id: '{tool}'" in DIALOG
    assert "data-liquify-tool" in DIALOG
    assert "export function createLiquifyDialog(" in DIALOG
    # OK applies one undoable step, Cancel leaves the layer untouched.
    assert "saveState('Liquify')" in DIALOG
    assert "warpLiquifyResampled(nativeData, sourceW, sourceH, field, rendered.data);" in DIALOG
    assert "#ge-liquify-cancel" in DIALOG
    assert "#ge-liquify-apply" in DIALOG
    assert "#ge-liquify-restore" in DIALOG


def test_field_engine_exports():
    for name in [
        "createLiquifyField", "resetLiquifyField", "liquifyFieldHasChanges",
        "dabLiquifyField", "strokeLiquifyField", "renderLiquifyField",
        "warpLiquifyResampled",
    ]:
        assert f"export function {name}(" in FIELD


def test_dialog_has_styles():
    assert ".ge-liquify {" in CSS
    assert ".ge-liquify[hidden]" in CSS
    assert ".ge-liquify-shell {" in CSS
    assert ".ge-liquify-tool[aria-pressed=\"true\"]" in CSS
    cursor_rule = CSS.split(".ge-liquify-cursor {", 1)[1].split("}", 1)[0]
    assert "display: none" not in cursor_rule
