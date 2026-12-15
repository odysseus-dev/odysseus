from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_delete_shortcut_delegates_to_guarded_layer_deletion_after_selection_paths():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    panel = (ROOT / "static/js/editor/layer-panel.js").read_text(encoding="utf-8")

    assert "deleteSelectedLayers" in keyboard
    assert "duplicateActiveLayer" in keyboard
    assert "state.wandMask" in keyboard
    assert "state.lassoPoints.length >= 3" in keyboard
    assert "state.transformActive || state.cropping || state.cropMoving" in keyboard
    assert "activeGroupMask" in keyboard
    assert "deleteSelectedLayers: () => deleteLayers(selectedLayers(state))" in panel
    assert "duplicateActiveLayer: () =>" in panel


def test_deleting_the_last_layer_is_allowed():
    panel = (ROOT / "static/js/editor/layer-panel.js").read_text(encoding="utf-8")
    # Every layer (including the final one) can be deleted; the document is then
    # an empty canvas rather than a blocked action.
    assert "Keep at least one layer" not in panel
    assert "if (fallback) selectOnlyLayer(state, fallback.id);" in panel
    assert "else { state.activeLayerId = null; state.selectedLayerIds = []; state.activeGroupId = null; }" in panel


def test_enter_confirms_the_transform_even_from_a_transform_field():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    # A form field would normally swallow Enter; an active transform must still
    # accept when Enter is pressed from one of its number inputs.
    assert "!(state.transformActive && e.key === 'Enter')) return;" in keyboard
    assert "if (e.key === 'Enter' && state.transformActive) {" in keyboard
    assert "confirmTransform();" in keyboard


def test_ctrl_zoom_shortcuts_drive_the_toolbar_and_override_the_browser():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    # Ctrl/Cmd +/-/0 zoom the canvas (they call the toolbar zoom buttons and
    # preventDefault so they win over the browser's page zoom).
    assert "document.getElementById('ge-zoom-in')?.click();" in keyboard
    assert "document.getElementById('ge-zoom-out')?.click();" in keyboard
    assert "document.getElementById('ge-zoom-100')?.click();" in keyboard
    assert "e.code === 'NumpadAdd'" in keyboard
    assert "e.code === 'NumpadSubtract'" in keyboard


def test_ctrl_alt_l_opens_the_levels_adjustment():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    # Open layer-local controls without creating/committing a new adjustment layer.
    assert "e.altKey && e.code === 'KeyL'" in keyboard
    assert "openLayerAdjustment?.('levels');" in keyboard


def test_ctrl_alt_shift_e_stamps_the_visible_layers():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    # Photoshop's Stamp Visible reuses the layer footer's "Flatten Copy", which
    # merges every visible layer into a new layer on top and keeps the originals.
    assert "e.altKey && e.shiftKey && e.code === 'KeyE'" in keyboard
    assert "document.getElementById('ge-flatten')" in keyboard


def test_ctrl_i_inverts_the_active_layer():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    editor = (ROOT / "static/js/galleryEditor.js").read_text(encoding="utf-8")
    # Photoshop Ctrl/Cmd+I inverts the active layer; Ctrl+Alt+Shift+I stays the
    # selection inverse.
    assert "invertLayer," in keyboard
    assert "if (!e.altKey && !e.shiftKey && e.code === 'KeyI') {" in keyboard
    assert "invertLayer?.();" in keyboard
    assert "invertLayer: () => {" in editor
    assert "'adjustments.apply', { type: 'invert' }" in editor
    assert "Select an image layer first" in editor


def test_ctrl_b_opens_color_balance():
    keyboard = (ROOT / "static/js/editor/keyboard-shortcuts.js").read_text(encoding="utf-8")
    # Photoshop Ctrl/Cmd+B opens Color Balance on the active layer.
    assert "if (!e.altKey && !e.shiftKey && e.code === 'KeyB') {" in keyboard
    assert "openLayerAdjustment?.('color-balance');" in keyboard


def test_adjustment_hotkeys_fall_back_to_a_real_layer_on_empty_layers():
    src = (ROOT / "static/js/galleryEditor.js").read_text(encoding="utf-8")
    assert "if (_isLayerEmpty(layer)) {" in src
    assert "_addAdjustmentLayer(type, document.getElementById('ge-image-menu-btn'));" in src
