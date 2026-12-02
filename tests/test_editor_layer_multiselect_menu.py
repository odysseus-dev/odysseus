from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "static/js/editor/layer-panel.js"


def test_selected_layers_expand_collapsed_groups():
    src = PANEL.read_text(encoding="utf-8")
    assert "const selectedSet = new Set(Array.isArray(state.selectedLayerIds) ? state.selectedLayerIds : []);" in src
    assert "if (allLayerIdsInGroup(state, group).some(id => selectedSet.has(id))) group.collapsed = false;" in src


def test_right_click_layer_opens_multi_selection_menu():
    src = PANEL.read_text(encoding="utf-8")
    assert "import { mergeLayerDownAtIndex, mergeLayersByIds } from './wire-merge-buttons.js';" in src
    assert "item.addEventListener('contextmenu', (e) => {" in src
    assert "openLayerContextMenu(e.clientX, e.clientY);" in src
    assert "function openLayerContextMenu(clientX, clientY) {" in src
    # Merge/group/delete target exactly the selected layer ids.
    assert "const ids = selected.map(layer => layer.id);" in src
    assert "addItem(`Merge ${ids.length} Layers`" in src
    assert "const merged = mergeLayersByIds(ids, renderLayer);" in src
    assert "addItem(`Group ${ids.length} Layers`" in src
    assert "addItem(ids.length > 1 ? `Delete ${ids.length} Layers` : 'Delete Layer'" in src
    assert "addItem('Merge Down'" in src
    assert "addItem('Duplicate Layer'" in src
