from pathlib import Path

import pytest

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


@pytest.mark.parametrize("model", [
    "hunyuan-a13b-instruct",
    "tencent/hunyuan-a13b-instruct",
    "hunyuan-large",
    "hunyuan-turbos-latest",
    "Hunyuan-7B-Instruct",
    "hunyuan-mt-7b",
    "hunyuan-vision",
])
def test_hunyuan_chat_models_stay_chat_models(model):
    assert not looks_like_image_generation_model(model)


@pytest.mark.parametrize("model", [
    "hunyuan-image-3.0",
    "tencent/HunyuanImage-2.1",
    "Tencent-Hunyuan/HunyuanDiT-v1.2",
    "hunyuan-dit",
])
def test_hunyuan_image_models_stay_image_models(model):
    assert looks_like_image_generation_model(model)


def test_edit_model_falls_back_when_a_video_model_is_supplied():
    assert "looks_like_video_generation_model(model_spec)" in AI
    assert "video models cannot edit images" in AI


def test_video_models_stay_selectable():
    from routes.model_routes import _is_chat_model

    assert _is_chat_model("grok-imagine-video-1.5-lite")
    assert _is_chat_model("grok-imagine-video-1.5")
    assert _is_chat_model("grok-imagine-image-2.0")
    assert _is_chat_model("grok-4-fast")
