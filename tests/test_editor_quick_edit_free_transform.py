import re
from pathlib import Path

GALLERY = Path(__file__).resolve().parents[1] / "static" / "js" / "galleryEditor.js"
CONTROL_COMMANDS = GALLERY.parent / "editor" / "control-commands.js"
QUICK_EDIT = Path(__file__).resolve().parents[1] / "static" / "js" / "editor" / "quick-edit" / "quick-edit.js"
DOC = Path(__file__).resolve().parents[1] / "docs" / "QUICKEDIT_COVERAGE.md"


def _src():
    return GALLERY.read_text(encoding="utf-8")


def _quick_edit_src():
    return QUICK_EDIT.read_text(encoding="utf-8")


def test_free_transform_block_routes_transform_start():
    src = _quick_edit_src()
    assert "// --- Edit ▸ Free Transform (deterministic) ---" in src
    assert "if (/\\bfree[-\\s]*transform\\b/.test(p)" in src
    assert "|| (/\\btransform\\b/.test(p) && /\\b(?:selection|selected|marquee)\\b/.test(p))) {" in src
    assert "await _runQuickControlOp('transform.start', {});" in src
    assert "'Started a free transform. Drag the handles, then press Enter.'" in src


def test_free_transform_selection_branch():
    src = _quick_edit_src()
    assert "state.wandMask && typeof _startSelectionTransform === 'function'" in src
    assert "_startSelectionTransform();" in src
    assert "'Transforming the selection. Drag the handles, then press Enter.'" in src


def test_free_transform_requires_explicit_phrase():
    src = _quick_edit_src()
    block = src[src.index("// --- Edit ▸ Free Transform (deterministic) ---"):]
    block = block[:block.index("// --- Rasterize")]
    # free-transform phrase OR transform + selection word; not a bare "transform"
    assert "free[-\\s]*transform" in block
    assert "selection|selected|marquee" in block


def test_free_transform_ordering_before_rasterize():
    src = _quick_edit_src()
    i_rotate = src.index("// \"rotate/flip the whole image/canvas/photo\"")
    i_transform = src.index("// --- Edit ▸ Free Transform (deterministic) ---")
    i_raster = src.index("// --- Rasterize (Layer ▸ Rasterize) ---")
    assert i_rotate < i_transform < i_raster


def test_transform_control_ops_registered():
    src = _src()
    control_commands = CONTROL_COMMANDS.read_text(encoding="utf-8")
    assert "'transform.start': { description: 'Begin a transform.'" in control_commands
    assert "'transform.apply': { description: 'Commit the active transform.'" in control_commands
    assert "'transform.cancel': { description: 'Cancel the active transform.'" in control_commands
    # _startSelectionTransform is the selection-content transform (from the session)
    assert "_startSelectionTransform" in src


def test_coverage_doc_has_free_transform_row():
    doc = DOC.read_text(encoding="utf-8")
    assert "Edit → Free Transform" in doc
    assert "`transform.start`" in doc
    assert re.search(r"Edit → Free Transform[^\n]*\|\s*OK\s*\|", doc)
