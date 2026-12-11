"""Qwen3.6/Qwen3.8 Odysseus-native model-family regressions."""

import pytest

from src import llm_core






@pytest.mark.parametrize("model", ["qwen36-27b-mlx", "qwen38-27b-mlx"])
def test_qwen_native_generation_defaults_apply_to_both_families(model):
    payload = {"model": model, "temperature": 0.8, "max_tokens": 4096}

    llm_core._apply_local_generation_stability(
        payload,
        "http://192.168.1.21:8070/v1/chat/completions",
        model,
    )

    assert payload["temperature"] == 0.0
    assert payload["top_p"] == 1.0
    assert payload["top_k"] == 0
    assert payload["max_tokens"] == 1024
