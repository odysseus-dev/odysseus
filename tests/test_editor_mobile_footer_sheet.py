"""Mobile editor footer must float above the layers bottom-sheet.

On phones the layers panel is a bottom sheet that would cover the editor
footer (zoom / Setup / AI settings). galleryEditor floats that footer just
above the sheet's top edge so its controls stay tappable, and clears it again
on desktop or when the sheet is collapsed.
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
GE = (ROOT / "static" / "js" / "galleryEditor.js").read_text(encoding="utf-8")
WIRE_TOOLBAR = (ROOT / "static" / "js" / "editor" / "wire-toolbar.js").read_text(encoding="utf-8")
QUICK_EDIT = (ROOT / "static" / "js" / "editor" / "quick-edit" / "quick-edit.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "css" / "13-image-editor.css").read_text(encoding="utf-8")


def test_footer_placer_exists_and_is_mobile_scoped():
    assert "const _placeMobileFooter = () => {" in QUICK_EDIT
    assert "footer.classList.add('ge-footer-floating')" in QUICK_EDIT
    assert "window.innerWidth > 700" in GE
    assert "document.querySelector('.ge-right-panel')" in WIRE_TOOLBAR
    # placed flush above the sheet top edge (no seam / dead space)
    assert "Math.round(vh - sheetTop)" in QUICK_EDIT


def test_footer_watcher_reacts_to_sheet_resize():
    assert "const _syncMobileChrome" in QUICK_EDIT
    assert "_liftQuickEdit(); _placeMobileFooter();" in QUICK_EDIT
    assert "new ResizeObserver(_settleMobileChrome)" in QUICK_EDIT
    assert "new MutationObserver(_settleMobileChrome)" in QUICK_EDIT
    assert "window.addEventListener('resize', _syncMobileChrome, { signal })" in QUICK_EDIT


def test_floating_footer_css_is_mobile_only():
    assert ".ge-editor-footer.ge-footer-floating {" in CSS
    marker = ".ge-editor-footer.ge-footer-floating {"
    idx = CSS.index(marker)
    # the rule must live inside the max-width:700px mobile block that also
    # tightens the footer
    assert "@media (max-width: 700px)" in CSS[:idx]
