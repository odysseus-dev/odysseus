import pathlib

REPO = pathlib.Path(__file__).resolve().parent.parent
ZOOM_JS = (REPO / "static/js/editor/zoom.js").read_text(encoding="utf-8")
QUICK_EDIT = (REPO / "static/js/editor/quick-edit/quick-edit.js").read_text(encoding="utf-8")
CSS = (REPO / "static/css/13-image-editor.css").read_text(encoding="utf-8")


def test_footer_docks_to_the_sheet_top():
    # Footer bottom == sheet top (vh - sheetTop), no seam.
    assert "footer.style.bottom = Math.max(0, Math.round(vh - sheetTop)) + 'px';" in QUICK_EDIT
    assert "classList.toggle('ge-footer-docked', !sheet.classList.contains('minimized'));" in QUICK_EDIT


def test_canvas_region_sized_to_meet_the_footer():
    # The canvas region is resized so its bottom meets the footer top.
    assert "const desiredBottom = Math.round(sheetTop - footerH);" in QUICK_EDIT
    assert "area.style.height = want ? want + 'px' : '';" in QUICK_EDIT
    assert "state._footerDocked = true;" in QUICK_EDIT


def test_fit_zoom_drops_pad_when_docked():
    # When docked the fit uses no padding so the image fills the region flush.
    assert "const pad = state._footerDocked ? 0 : 20;" in ZOOM_JS


def test_css_squares_the_docked_footer_and_hides_the_grab():
    assert ".ge-editor-footer.ge-footer-floating {" in CSS
    assert "border-radius: 0;" in CSS
    assert "border-bottom: 0;" in CSS
    assert "body.ge-footer-docked .ge-right-panel .ge-layers-grab {" in CSS
    assert "display: none !important;" in CSS


def test_canvas_fills_the_space_a_closed_layers_sheet_leaves():
    # The upper edge of the two bottom sheets counts, and a minimized layers
    # sheet no longer puts the footer back into the middle of the screen.
    assert "const sheetTop = Math.min(_restingSheetTop(sheet), vh - _toolSheetHeight());" in QUICK_EDIT
    assert "if (!sheet || sheet.classList.contains('expanded')) { _clear(); return; }" in QUICK_EDIT
