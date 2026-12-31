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
    "YeungNLP/firefly-llama2-13b-chat",
    "YeungNLP/firefly-llama2-7b-chat",
    "bartowski/MiS-Firefly-v0.1-22B-GGUF",
    "nvidia/Nemotron-Labs-Diffusion-8B",
    "nvidia/diffusiongemma-26B-A4B-it-NVFP4",
    "kaist-ai/janus-7b",
    "internlm/JanusCoder-14B",
    "mradermacher/lumina-lexiR1-8B-GGUF",
    "QinEmPeRoR93/nassila-sanad-7b",
    "RAS-LAB/Qwen3-Coder-16B-A3B-KREAP-MLX",
    "aryai-Labs/aryai-cyber-flux",
])
def test_chat_models_that_share_an_image_family_name_stay_chat_models(model):
    assert not looks_like_image_generation_model(model)


@pytest.mark.parametrize("model", [
    "hunyuan-image-3.0",
    "tencent/HunyuanImage-2.1",
    "Tencent-Hunyuan/HunyuanDiT-v1.2",
    "hunyuan-dit",
    "firefly-image-4",
    "adobe-firefly-v3",
    "stabilityai/stable-diffusion-3.5-large",
    "stabilityai/stable-diffusion-xl-base-1.0",
    "black-forest-labs/FLUX.1-dev",
    "black-forest-labs/FLUX.1-Krea-dev",
    "krea/krea-2",
    "deepseek-ai/Janus-Pro-7B",
    "Alpha-VLLM/Lumina-Image-2.0",
    "Efficient-Large-Model/Sana_1600M_1024px",
    "playgroundai/playground-v2.5-1024px-aesthetic",
    "google/imagen-4.0-generate-001",
    "doubao-seedream-4-0-250828",
    "Kwai-Kolors/Kolors",
    "recraft-v3",
    "ideogram-v3",
    "midjourney-v7",
    "grok-imagine",
])
def test_image_models_stay_image_models(model):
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


def test_chat_image_edit_only_reuses_the_chat_model_when_it_is_an_image_model():
    routes = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert "looks_like_image_generation_model(sess.model)" in routes
    assert "model_spec=_edit_model_spec" in routes
    assert "model_spec=sess.model," not in routes


def test_video_models_route_to_video_generation():
    routes = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert "looks_like_video_generation_model(model)" in routes
    assert "_session_video_model" in routes
    assert "image_path=(" in routes
