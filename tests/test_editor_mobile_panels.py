from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RIGHT_PANEL = (ROOT / "static" / "js" / "editor" / "build" / "right-panel.js").read_text()
CSS = (ROOT / "static" / "css" / "13-image-editor.css").read_text()


def test_mobile_panel_overlay_mounted():
    assert "'ge-mobile-panels'" in RIGHT_PANEL
    assert "compact: true" in RIGHT_PANEL
    assert "ge-layers-panels-btn" in RIGHT_PANEL
    assert "overlay.hidden = !overlay.hidden;" in RIGHT_PANEL


def test_mobile_panel_overlay_is_phone_scoped():
    # Asserted against the whole stylesheet: the file now has several
    # `@media (max-width: 700px)` blocks, so index-based scoping is brittle.
    assert "@media (max-width: 700px)" in CSS
    assert ".ge-mobile-panels {" in CSS
    assert ".ge-layers-panels-btn {" in CSS
    assert ".ge-mobile-panels .ge-dock-select {" in CSS


def test_panels_move_to_the_layout_in_use():
    # Both docks are built from the same elements, and the last one built
    # holds them, so each layout switch has to claim them.
    editor = (ROOT / "static" / "js" / "galleryEditor.js").read_text()
    sync = editor.split("const _syncResponsiveLayout", 1)[1].split("_syncResponsiveLayout(true);", 1)[0]
    desktop, phone = sync.split("    } else {\n", 1)
    assert "dock?.mount();" in desktop
    assert "mobileDock?.mount();" in phone
    # The layers sheet has a transform, which would position the overlay off screen.
    assert "container.appendChild(mobilePanels);" in phone
