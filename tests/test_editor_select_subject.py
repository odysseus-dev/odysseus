"""Select Subject (offline one-click subject selection).

Static contract tests: the offline saliency engine, its wiring into the
`selection.subject` control op, the Select-menu entry and the sw cache bump.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "static" / "js" / "editor" / "select-subject.js"
CONTROL_COMMANDS = ROOT / "static" / "js" / "editor" / "control-commands.js"
COMMANDS = ROOT / "static" / "js" / "editor" / "selection-commands.js"
WAND_SELECTION = ROOT / "static" / "js" / "editor" / "wand-selection.js"
TOPBAR = ROOT / "static" / "js" / "editor" / "build" / "topbar.js"
WIRE = ROOT / "static" / "js" / "editor" / "wire-topbar-menus.js"


def test_module_exists_and_is_offline():
    src = MODULE.read_text()
    assert "export function computeSubjectMask(" in src
    assert "fetch(" not in src
    assert "XMLHttpRequest" not in src


def test_engine_uses_border_background_otsu_and_largest_blob():
    src = MODULE.read_text()
    # background estimated from the border cells
    assert "Background colour = average of the border cells" in src
    assert "addCell(sx, 0);" in src
    assert "addCell(sx, sh - 1);" in src
    assert "addCell(0, sy);" in src
    assert "addCell(sw - 1, sy);" in src
    # Otsu threshold helper
    assert "function otsuThreshold(hist, total) {" in src
    assert "const threshold = (otsuThreshold(hist, sal.length) / 255) * maxSal;" in src
    # largest connected component (4-neighbour flood fill)
    assert "Keep the largest connected component (4-neighbour flood fill)." in src
    assert "if (!best || group.length > best.length) best = group;" in src
    assert "if (!best || best.length < 0.005 * sw * sh) return null;" in src
    # guard when there is no distinct subject
    assert "if (maxSal < 0.12) return null;" in src
    # smooth upsample into a full-size mask
    assert "mctx.imageSmoothingQuality = 'high';" in src
    assert "mctx.drawImage(small, 0, 0, width, height);" in src


def test_editor_imports_and_helper():
    src = COMMANDS.read_text()
    assert "import { computeSubjectMask as _computeSubjectMask } from './select-subject.js';" in src
    assert "function _applyOfflineSubjectSelection(layer, mode = 'replace') {" in src
    assert "_computeSubjectMask(data, w, h, {});" in src
    assert "_commitSelectionMask(mask, layer, mode, 'subject');" in src


def test_control_op_prefers_offline_saliency():
    control_commands = CONTROL_COMMANDS.read_text()
    assert "'selection.subject':" in control_commands
    assert "const offline = _applyOfflineSubjectSelection(layer, mode);" in control_commands
    assert "if (offline) return { mode, method: 'saliency', width: offline.width, height: offline.height };" in control_commands
    # still has the SAM + approximate fallbacks
    assert "method: 'sam'" in control_commands
    assert "method: 'approx'" in control_commands
    assert "_samWithRetry(layer, { text }, mode, null);" in control_commands


def test_select_menu_entry_and_wiring():
    topbar = TOPBAR.read_text()
    assert 'data-selection-action="subject"' in topbar
    assert '<button class="dropdown-item-compact" data-selection-action="subject"><span>Subject</span></button>' in topbar
    wire = WIRE.read_text()
    assert "else if (action === 'subject') { window.geEditorControl?.invoke?.('selection.subject', {}); handled = true; }" in wire

def test_document_sized_selection_is_already_in_document_space():
    src = WAND_SELECTION.read_text()
    block = src[src.index("const documentSized = mask.width === state.imgWidth"):]
    block = block[:block.index("state.wandMask = result;")]
    # A document-sized mask (marquee, select-all) must not be shifted by the
    # active layer's offset — doing so moves the selection and every copy/paste
    # made from it. Only layer-space masks get converted.
    assert "const incoming = documentSized\n    ? mask\n    : _selectionMaskToDocument(mask, 'layer', incomingOffset, state.imgWidth, state.imgHeight);" in block
    assert "incomingOffset.x === 0" not in block


def test_sw_cache_name_bumped():
    sw = (ROOT / "static" / "sw.js").read_text()
    assert re.search(r"CACHE_NAME = 'odysseus-v[^']+'", sw)
