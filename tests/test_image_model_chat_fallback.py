"""Image tool calls must not post chat models; editor edits must reach API providers.

Two failures this guards against:
1. A chat model name (``gpt-5``) passed to the image tool was POSTed to
   ``/images/generations`` and rejected with 400. Chat names now fall through to
   image-model auto-detection.
2. ``/api/image/inpaint`` returned 403 for the editor's AI-settings edit model
   because the server-resolved base is not a registered ModelEndpoint row.
   Server-resolved bases are now trusted and reuse the resolver's auth headers.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AI = (ROOT / "src" / "ai_interaction.py").read_text(encoding="utf-8")
GALLERY = (ROOT / "routes" / "gallery" / "gallery_routes.py").read_text(encoding="utf-8")


def test_chat_model_names_are_treated_as_unset_for_generation():
    assert "def _is_chat_model_name(name: str) -> bool:" in AI
    assert 'if looks_like_image_generation_model(leaf):' in AI
    assert '"hidream", "qwen-image", "z-image", "boogu",' in AI
    assert "if model_spec and _is_chat_model_name(model_spec):" in AI
    assert "_configured_image_model = str(_settings.get(\"image_model\", \"\") or \"\").strip()" in AI
    # The guard sits before the auto-detection loop, so a dropped name still
    # finds an image model instead of erroring out.
    guard = AI.index("def _is_chat_model_name(name: str) -> bool:")
    auto = AI.index('for candidate in ("gpt-image-1.5", "gpt-image-1", "dall-e-3"):')
    assert guard < auto


def test_editor_resolved_endpoint_bypasses_registration_check():
    settings_block = GALLERY[GALLERY.index("_use_image_settings", GALLERY.index("async def inpaint_proxy")):]
    settings_block = settings_block[:settings_block.index("progress_request_id")]
    assert "resolved_headers = dict(_ or {})" in settings_block
    assert "trusted_resolved_base = True" in settings_block

    body = GALLERY[GALLERY.index("progress_request_id = (body.get"):]
    body = body[:body.index("if not base.endswith(\"/v1\")")]
    assert "resolved_headers = None" in body
    assert "trusted_resolved_base = False" in body
    assert "if trusted_resolved_base:" in body
    # Registered-endpoint validation still runs for client-supplied bases.
    assert '_visible_image_endpoint_for_base(db, requested_base, user, chosen_model)' in body
    assert 'raise HTTPException(403, "Choose a registered image endpoint")' in body


def test_provider_edits_reuse_resolved_auth_headers():
    assert 'if not api_key and not (resolved_headers or {}).get("Authorization"):' in GALLERY
    assert 'headers = {"Authorization": f"Bearer {api_key}"} if api_key else dict(resolved_headers or {})' in GALLERY
    # Both the OpenAI/OpenRouter and xAI paths get the fallback.
    assert GALLERY.count('if not api_key and not (resolved_headers or {}).get("Authorization"):') == 2


def test_mixed_provider_accepts_image_models_missing_from_chat_catalog():
    # OpenAI's cached catalog is chat-only, so membership in cached/pinned was
    # wrongly rejecting gpt-image-1 / gpt-5-image for the editor's own endpoint.
    src = GALLERY[GALLERY.index("def _visible_image_endpoint_for_base"):]
    src = src[:src.index("def _fetch_result_image_b64")]
    assert "if model not in configured or not looks_like_image_generation_model(model):" not in src
    assert "if not looks_like_image_generation_model(model):" in src
    # The endpoint still has to be enabled and owner-visible.
    assert "ModelEndpoint.is_enabled == True" in src


def test_image_slug_never_partial_matches_a_chat_model_prefix():
    """`openai/gpt-5.4-image-2` must not snap to the chat model `gpt-5.4`."""
    block = AI[AI.index("Partial match. An image-model spec"):]
    block = block[:block.index("# Last resort for local image endpoints")]
    assert "if _image_like(model_name):" in block
    assert "partial = [mid for mid in partial if _image_like(mid)]" in block
    assert "return build_chat_url(base), partial[0], headers" in block
