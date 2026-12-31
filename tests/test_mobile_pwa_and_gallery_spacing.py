from pathlib import Path

from PIL import Image

from tests.helpers.asset_versions import asset_ref

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "static" / "index.html").read_text()
CSS = (ROOT / "static" / "css" / "09-gallery.css").read_text()
THEME = (ROOT / "static" / "js" / "theme.js").read_text()


def test_ios_home_screen_icon_is_an_opaque_png():
    assert 'sizes="180x180"' in INDEX
    assert "/static/icons/apple-touch-icon-180.png" in INDEX
    icon = Image.open(ROOT / "static" / "icons" / "apple-touch-icon-180.png")
    assert icon.size == (180, 180)
    assert icon.mode == "RGB"


def test_route_script_does_not_overwrite_the_apple_touch_icon_with_svg():
    assert "apple.href = href" not in INDEX
    assert 'apple.rel = \'apple-touch-icon\'' not in INDEX
    assert "apple.href = href" not in THEME
    assert "theme.js?v=20261231release104" in INDEX


def test_mobile_gallery_uses_two_roomy_columns():
    block = CSS[CSS.index("@media (max-width: 600px)"):]
    rule = block[block.index(".gallery-grid {"):][:500]
    assert "repeat(2, minmax(0, 1fr))" in rule
    assert "gap: 10px" in rule


def test_gallery_grid_uses_server_thumbnails_and_cached_previews():
    grid_js = (ROOT / "static" / "js" / "gallery" / "ui" / "library" / "photoGrid.js").read_text()
    meta_js = (ROOT / "static" / "js" / "gallery" / "domain" / "library" / "photoMetadata.js").read_text()
    helper = (ROOT / "src" / "generated_images.py").read_text()

    assert 'img.thumb_url || thumbUrl(img.url)' in grid_js
    assert "thumb=1&w=600" in meta_js
    assert 'decoding="async"' in grid_js
    assert "build_generated_image_thumbnail" in helper
    assert "_THUMBNAIL_SLOTS" in helper


def test_gallery_removes_scroll_listener_and_guards_load_more():
    js = (ROOT / "static" / "js" / "gallery.js").read_text()

    assert "document.addEventListener('scroll', _galleryScrollHandler" in js
    assert "document.removeEventListener('scroll', _galleryScrollHandler, true)" in js
    assert "if (_loadingMore) return;" in js


def test_gallery_cards_use_padding_box_square_without_aspect_ratio():
    assert "@supports not (aspect-ratio: 1 / 1)" not in CSS
    square = CSS[CSS.index(".gallery-card::before"):]
    assert "padding-top: 100%" in square
    assert ".gallery-card > img," in square
    assert "position: absolute" in square
    assert asset_ref("/static/css/09-gallery.css") in INDEX
