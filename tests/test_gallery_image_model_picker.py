"""Source checks for the gallery read-only image-model display.

The Quick Edit model picker lives in the editor; the gallery Settings tab shows
the currently selected model and links to the AI Defaults image settings. Both
surfaces share the localStorage key `ge-ai-command-model` so they stay in sync.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GALLERY_JS = (ROOT / "static/js/gallery.js").read_text(encoding="utf-8")
AI_MODELS_JS = (ROOT / "static/js/editor/ai-models.js").read_text(encoding="utf-8")


def test_settings_tab_shows_current_image_model_and_settings_link():
    assert 'id="gallery-image-model-current"' in GALLERY_JS
    assert 'id="gallery-image-model-link"' in GALLERY_JS
    assert "/api/editor/image-models" in GALLERY_JS
    assert "ge-ai-command-model" in GALLERY_JS
    assert 'id="gallery-image-model"' not in GALLERY_JS


def test_image_model_display_lives_in_the_settings_container():
    settings_idx = GALLERY_JS.index('id="gallery-settings-container"')
    picker_idx = GALLERY_JS.index('id="gallery-image-model-current"')
    assert picker_idx > settings_idx


def test_display_links_to_image_generation_settings():
    assert "import('./settings.js" in GALLERY_JS
    assert "m.open('ai', { section: 'image-generation' })" in GALLERY_JS


def test_display_reads_the_shared_localstorage_key():
    assert "localStorage.getItem(_GE_MODEL_KEY)" in GALLERY_JS
    assert "localStorage.setItem(_GE_MODEL_KEY, value)" in GALLERY_JS


def test_cloud_image_models_are_listed_alongside_the_local_ones():
    """Gateway endpoints (OpenRouter) register as llm but carry image models.

    The picker must surface those ids too — otherwise the only selectable
    edit model is the local Qwen server.
    """
    routes = (ROOT / "routes/editor_agent_routes.py").read_text(encoding="utf-8")
    assert "from src.image_model_ids import looks_like_image_generation_model" in routes
    assert 'image_endpoint = getattr(ep, "model_type", None) == "image"' in routes
    assert "if not image_endpoint and not looks_like_image_generation_model(name):" in routes


def test_option_values_use_endpoint_id_not_base_url():
    """The picker may not expose private base URLs in option values."""
    assert "${m.base_url" not in GALLERY_JS
    assert "${m.base_url" not in AI_MODELS_JS
    assert "m.endpoint_id ? String(m.endpoint_id)" in AI_MODELS_JS


def test_event_and_storage_synchronization():
    """Quick Edit dispatches; gallery mirrors changes into its read-only label."""
    assert "new CustomEvent('ge-ai-command-model-change'" in AI_MODELS_JS
    assert "addEventListener('ge-ai-command-model-change'" in AI_MODELS_JS
    assert "addEventListener('storage'" in AI_MODELS_JS

    assert "addEventListener('ge-ai-command-model-change'" in GALLERY_JS
    assert "addEventListener('storage'" in GALLERY_JS
    assert "_galleryImageModelRender?." in GALLERY_JS


def test_legacy_localstorage_migration_scrubs_urls():
    """Both surfaces detect legacy URLs without leaking them."""
    assert "saved.includes('://')" in GALLERY_JS
    assert "saved.startsWith('http://')" in AI_MODELS_JS
