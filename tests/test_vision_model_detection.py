"""Tests for is_vision_model (issue #124).

Local vision models served through Ollama/llama.cpp show up under many
names. If one isn't recognized as vision-capable, the image attachment is
stripped from the request before it reaches the model, so it silently never
sees the picture.
"""
from src.chat_helpers import is_vision_model


def test_recognizes_local_and_hosted_vision_models():
    for name in [
        # the ones #124 missed
        "moondream", "moondream:latest",
        "llama3.2-vision:11b", "granite3.2-vision",
        "qwen2.5-vl:7b", "qwen2.5vl", "internvl2.5", "cogvlm",
        "Qwen3.5-9B", "qwen3_5-9b", "qwen35-9b-base-native",
        # already worked, keep them working
        "llava", "llava:7b", "bakllava", "minicpm-v",
        "gpt-4o", "claude-sonnet-4", "gemini-2.0-flash", "pixtral-12b",
    ]:
        assert is_vision_model(name), f"{name!r} should be detected as vision-capable"


def test_text_only_models_not_flagged():
    for name in ["qwen2.5:3b", "mistral", "llama3.1:8b", "deepseek-r1", "phi3", "vicuna", ""]:
        assert not is_vision_model(name), f"{name!r} should not be flagged as vision"


def test_none_is_safe():
    assert is_vision_model(None) is False


def test_recognizes_multimodal_families_without_vision_in_name():
    # issue #1274: these are vision-capable but their names don't contain
    # "vision"/"vl", so they were dropped and the model never saw the image.
    for name in [
        "gemma3:4b", "gemma3", "gemma-3-27b-it",
        "llama4:scout", "llama4", "llama-4-maverick",
        "mistral-small3.1", "mistral-small-3.2",
        "phi-4-multimodal", "phi4-multimodal",
    ]:
        assert is_vision_model(name), f"{name!r} should be detected as vision-capable"


def test_qwen36_without_a_vl_suffix(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_VISION_MODELS", raising=False)
    for name in ("Qwen/Qwen3.6-27B", "qwen3.6-35b-a3b", "qwen3.6:27b", "qwen3_6-27b", "qwen36-27b-mlx"):
        assert is_vision_model(name), name
    for name in ("qwen3:8b", "qwen3-6b", "qwen3.60", "qwen3.6x-internal"):
        assert not is_vision_model(name), name


def test_new_keywords_do_not_overmatch_text_models():
    # The added families must not flag their text-only siblings.
    for name in ["gemma2:9b", "gemma:7b", "llama3.3", "mistral-small", "phi-3-mini"]:
        assert not is_vision_model(name), f"{name!r} should not be flagged as vision"


def test_recognizes_current_hosted_generations():
    for name in ["gpt-5.6-sol", "openai/gpt-6-luna", "gpt-10.1", "claude-fable-5-2"]:
        assert is_vision_model(name), f"{name!r} should be detected as vision-capable"
    for name in ["gpt-4", "gpt-3.5-turbo", "gpt-oss:20b", "gpt-5.3-codex-spark"]:
        assert not is_vision_model(name), f"{name!r} should not be flagged as vision"
