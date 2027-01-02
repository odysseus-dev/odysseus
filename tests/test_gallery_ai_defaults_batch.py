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

    assert '(GalleryImage.ai_tags == None) | (GalleryImage.ai_tags == "")' in block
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


def test_gallery_ocr_rejects_invalid_mode_and_runs_local_ocr(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core.database import Base, GalleryImage
    import routes.gallery_routes as gallery_routes

    engine = create_engine(f"sqlite:///{tmp_path / 'gallery_ocr.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    img_dir = tmp_path / "generated_images"
    img_dir.mkdir()
    img_file = img_dir / "aabbccddeeff.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    db = Session()
    try:
        db.add(GalleryImage(id="img-1", filename=img_file.name, owner="alice", is_active=True))
        db.add(GalleryImage(id="clip-1", filename="aabbccddeeff.mp4", owner="alice", is_active=True))
        (img_dir / "aabbccddeeff.mp4").write_bytes(b"video")
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(gallery_routes, "SessionLocal", Session)
    monkeypatch.setattr(gallery_routes, "GALLERY_IMAGE_DIR", img_dir)
    monkeypatch.setattr(gallery_routes, "get_current_user", lambda request: "alice")
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": "Hello gallery OCR"})

    app = FastAPI()
    app.include_router(gallery_routes.setup_gallery_routes())
    client = TestClient(app)

    bad = client.post("/api/gallery/img-1/ocr?mode=invalid")
    assert bad.status_code == 400

    for mode in ("vl", "local"):
        video = client.post(f"/api/gallery/clip-1/ocr?mode={mode}")
        assert video.status_code == 400
        assert "not videos" in video.json()["detail"]

    ok = client.post("/api/gallery/img-1/ocr?mode=local")
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "text": "Hello gallery OCR", "mode": "local", "model": "local",
                         "caption_source": "vision:local-ocr"}

    monkeypatch.setattr(gallery_routes, "get_current_user", lambda request: "bob")
    denied = client.post("/api/gallery/img-1/ocr?mode=local")
    assert denied.status_code == 404
