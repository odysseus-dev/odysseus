from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_ai_defaults_selects_get_searchable_control():
    settings = _read("static/js/settings.js")
    css = _read("static/css/11-tasks.css")

    assert "function _enhanceSearchableSelect(select)" in settings
    assert "function enhanceAiDefaultSelects(panel)" in settings
    assert "select.settings-select:not([data-searchable-ready])" in settings
    assert "enhanceAiDefaultSelects(panel)" in settings
    assert "searchable-select-search" in settings
    assert ".searchable-select-btn" in css
    assert ".searchable-select-menu" in css
    assert ".searchable-select-option" in css


def test_gallery_image_model_is_read_only_and_links_to_settings():
    gallery = _read("static/js/gallery.js")

    assert '<select id="gallery-image-model"' not in gallery
    assert 'id="gallery-image-model-current"' in gallery
    assert 'id="gallery-image-model-link"' in gallery
    assert "m.open('ai', { section: 'image-generation' })" in gallery
    assert "ge-ai-command-model-change" in gallery


def test_ai_tag_batch_queues_untagged_images_and_estimates_cost():
    routes = _read("routes/gallery/gallery_routes.py")
    start = routes.index('@router.post("/api/gallery/ai-tag-batch")')
    block = routes[start:routes.index('@router.get("/api/gallery/{image_id}")', start)]

    assert "(GalleryImage.ai_tags == None) | (GalleryImage.ai_tags == \"\")" in block
    assert "GalleryImage.prompt ==" not in block
    assert "estimated_cost_usd" in block
    assert "estimate_cost_usd(" in block
    assert "is_local_endpoint(chat_url)" in block
    assert "is_cost_tracked_endpoint" not in block

    tag_start = routes.index('@router.post("/api/gallery/{image_id}/ai-tag")')
    tag_block = routes[tag_start:routes.index('@router.post("/api/gallery/{image_id}/ocr")', tag_start)]
    assert 'skipped": "tool-generated"' not in tag_block


def test_gallery_tags_offer_vl_and_local_ocr():
    gallery = _read("static/js/gallery.js")
    routes = _read("routes/gallery/gallery_routes.py")

    assert 'id="gallery-detail-vlocr"' in gallery
    assert 'id="gallery-detail-localocr"' in gallery
    assert "/ocr?mode=" in gallery
    assert "gallery-detail-tags-head" in gallery
    assert '@router.post("/api/gallery/{image_id}/ocr")' in routes
    assert 'mode not in ("vl", "local")' in routes
    assert "extract_image_text" in routes
    assert "Extract all visible text" in routes
