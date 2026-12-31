from pathlib import Path

from src.image_model_ids import (
    looks_like_image_generation_model,
    looks_like_video_generation_model,
)

ROOT = Path(__file__).resolve().parents[1]
AI = (ROOT / "src" / "ai_interaction.py").read_text(encoding="utf-8")


def test_video_models_are_not_classified_as_image_models():
    assert looks_like_video_generation_model("grok-imagine-video-1.5-lite")
    assert looks_like_video_generation_model("grok-imagine-video-1.5")
    assert not looks_like_video_generation_model("grok-imagine-image-2.0")
    assert not looks_like_image_generation_model("grok-imagine-video-1.5-lite")
    assert looks_like_image_generation_model("grok-imagine-image-2.0")


def test_edit_model_falls_back_when_a_video_model_is_supplied():
    assert "looks_like_video_generation_model(model_spec)" in AI
    assert "video models cannot edit images" in AI


def test_video_models_stay_selectable():
    from routes.model_routes import _is_chat_model

    assert _is_chat_model("grok-imagine-video-1.5-lite")
    assert _is_chat_model("grok-imagine-video-1.5")
    assert _is_chat_model("grok-imagine-image-2.0")
    assert _is_chat_model("grok-4-fast")
