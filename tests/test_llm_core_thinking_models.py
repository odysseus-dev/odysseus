"""Regression coverage for structured-thinking model detection."""

import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest

from src.llm_core import _apply_local_qwen_thinking_mode, _supports_thinking

LOCAL_ENDPOINT = "http://127.0.0.1:8080/v1"


@pytest.mark.parametrize(
    "model",
    [
        "deepseek-v4",
        "deepseek-v4-flash",
        "DeepSeek-V4-Flash",
        "deepseek/deepseek-v4-flash",
    ],
)
def test_deepseek_v4_models_support_thinking(model):
    assert _supports_thinking(model) is True


@pytest.mark.parametrize("model", ["deepseek-v3", "deepseek-chat"])
def test_other_deepseek_models_are_not_promoted_to_thinking(model):
    assert _supports_thinking(model) is False


@pytest.mark.parametrize(
    "model",
    [
        "Qwen3-Omni-30B-A3B-Instruct",
        "Qwen3-Omni-30B-A3B-Thinking",
    ],
)
@pytest.mark.parametrize("thinking_mode", ["on", "off"])
def test_qwen_omni_models_get_no_thinking_template_kwarg(model, thinking_mode):
    # Their chat templates have no enable_thinking variable, so sending it
    # makes llama.cpp return an empty or echoed reply.
    payload = {}
    _apply_local_qwen_thinking_mode(payload, LOCAL_ENDPOINT, model, thinking_mode)
    assert "chat_template_kwargs" not in payload


@pytest.mark.parametrize("thinking_mode", ["on", "off"])
def test_qwen_text_models_still_get_the_thinking_template_kwarg(thinking_mode):
    payload = {}
    _apply_local_qwen_thinking_mode(payload, LOCAL_ENDPOINT, "Qwen3-8B", thinking_mode)
    assert payload["chat_template_kwargs"] == {"enable_thinking": thinking_mode == "on"}
