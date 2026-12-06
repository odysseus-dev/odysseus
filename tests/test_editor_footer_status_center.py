from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOPBAR = (ROOT / "static/js/editor/build/topbar.js").read_text(encoding="utf-8")
CSS = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")


def test_footer_status_text_is_wrapped_for_centering():
    assert '<div class="ge-footer-status">' in TOPBAR
    block = TOPBAR[TOPBAR.index('ge-footer-status'):]
    for marker in ('id="ge-status-tool"', 'id="ge-canvas-size"', 'id="ge-status-model"'):
        assert marker in block.split('</div>')[0]


def test_footer_is_a_three_column_grid_with_centered_status():
    assert "grid-template-columns: 1fr auto 1fr;" in CSS
    assert ".ge-footer-status {" in CSS
    status = CSS[CSS.index('.ge-footer-status {'):]
    assert 'justify-content: center;' in status.split('}')[0]
    assert 'grid-column: 2;' in status.split('}')[0]
    assert 'grid-column: 1;' in CSS[CSS.index('.ge-footer-history {'):].split('}')[0]
    zoom = CSS[CSS.index('.ge-footer-zoom {'):].split('}')[0]
    assert 'grid-column: 3;' in zoom and 'justify-self: end;' in zoom


def test_footer_stays_one_row():
    editor = (ROOT / "static/js/galleryEditor.js").read_text(encoding="utf-8")
    assert "(footer.querySelector('.ge-footer-zoom') || footer).appendChild(aiBtn);" in editor
    assert "footer.appendChild(aiBtn);" not in editor
    css = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")
    assert "grid-auto-flow: column;" in css


def test_footer_status_text_sits_two_pixels_lower():
    css = (ROOT / "static/css/13-image-editor.css").read_text(encoding="utf-8")
    block = css[css.index(".ge-footer-status {"):]
    block = block[:block.index("}")]
    assert "transform: translateY(2px);" in block
