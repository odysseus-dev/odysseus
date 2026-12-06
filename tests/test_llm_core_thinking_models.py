"""Regression coverage for structured-thinking model detection."""

import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest

from src.llm_core import _apply_local_qwen_thinking_mode, _supports_thinking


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


@pytest.mark.parametrize("model", ["Ajax", "ajax", "Ajax-Qwen3.5"])
def test_ajax_alias_supports_thinking_control(model):
    assert _supports_thinking(model) is True


@pytest.mark.parametrize("model", ["Ajax", "ajax", "Ajax-Qwen3.5"])
def test_ajax_local_payload_disables_thinking(model):
    payload = {}
    _apply_local_qwen_thinking_mode(payload, "http://192.168.1.10:8000/v1", model, "off")
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
