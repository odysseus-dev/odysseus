from pathlib import Path

from src.image_model_ids import (
    looks_like_image_generation_model,
    looks_like_video_generation_model,
)

ROOT = Path(__file__).resolve().parents[1]
AI = (ROOT / "src" / "ai_interaction.py").read_text()
ROUTES = (ROOT / "routes" / "chat_routes.py").read_text()


def test_video_models_are_not_classified_as_image_models():
    assert looks_like_video_generation_model("grok-imagine-video-1.5-lite")
    assert looks_like_video_generation_model("grok-imagine-video-1.5")
    assert not looks_like_video_generation_model("grok-imagine-image-2.0")
    assert not looks_like_image_generation_model("grok-imagine-video-1.5-lite")
    assert looks_like_image_generation_model("grok-imagine-image-2.0")


def test_edit_model_falls_back_when_a_video_model_is_supplied():
    assert "looks_like_video_generation_model(model_spec)" in AI
    assert "video models cannot edit images" in AI


def test_chat_image_edit_only_reuses_the_chat_model_when_it_is_an_image_model():
    assert "looks_like_image_generation_model(sess.model)" in ROUTES
    assert "model_spec=_edit_model_spec" in ROUTES
    assert "model_spec=sess.model," not in ROUTES


def test_video_models_stay_selectable_and_route_to_video_generation():
    from routes.model_routes import _is_chat_model

    assert _is_chat_model("grok-imagine-video-1.5-lite")
    assert _is_chat_model("grok-imagine-video-1.5")
    assert _is_chat_model("grok-imagine-image-2.0")
    assert _is_chat_model("grok-4-fast")

    assert "looks_like_video_generation_model(model)" in ROUTES
    assert "_session_video_model" in ROUTES
    assert "image_path=(" in ROUTES
