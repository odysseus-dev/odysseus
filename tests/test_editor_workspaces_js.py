from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


WORKSPACES = read("static/js/editor/workspaces.js")
TOPBAR = read("static/js/editor/build/topbar.js")
WIRE = read("static/js/editor/wire-extra-menus.js")
GALLERY = read("static/js/galleryEditor.js")
SW = read("static/sw.js")


def test_workspaces_module_shape():
    assert "export const WORKSPACES" in WORKSPACES
    assert "export function applyWorkspace(" in WORKSPACES
    for name in ("essentials", "photography", "painting", "graphic"):
        assert name in WORKSPACES
    assert "localStorage" in WORKSPACES


def test_window_menu_exposes_workspaces_and_panels():
    for action in (
        "workspace-essentials",
        "workspace-photography",
        "workspace-painting",
        "workspace-graphic",
        "swatches",
        "gradients",
        "channels",
        "histogram",
        "info",
        "navigator",
    ):
        assert f'data-window-action="{action}"' in TOPBAR


def test_wire_extra_menus_dispatches_workspaces():
    assert "workspace" in WIRE
    assert "action.startsWith('workspace-')" in WIRE


def test_gallery_wires_workspaces():
    assert "from './editor/workspaces.js';" in GALLERY
    assert "_applyWorkspace(" in GALLERY
    assert "workspace: (name) =>" in GALLERY


def test_workspaces_module_is_precached():
    assert "/static/js/editor/workspaces.js" in SW


def test_restoring_the_saved_workspace_keeps_manual_panel_visibility():
    # Reopening the editor restores the saved tab/width but must not re-show
    # panels the user hid with the View menu or a section's close button.
    restore = GALLERY[GALLERY.index("const restoreWorkspace = () => _applyWorkspace(savedWorkspace, {"):]
    restore = restore[:restore.index("requestAnimationFrame")]
    assert "setPanelVisible" not in restore
    # Choosing a workspace from the Window menu still applies its full layout.
    menu = GALLERY[GALLERY.index("workspace: (name) => _applyWorkspace(name, {"):]
    menu = menu[:menu.index("\n")]
    assert "setPanelVisible" in menu
