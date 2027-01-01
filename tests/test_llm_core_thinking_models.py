"""Regression coverage for structured-thinking model detection."""

import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest

from src import llm_core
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


@pytest.mark.asyncio
@pytest.mark.parametrize("url, options, expected", [
    ("http://192.168.1.10:8000/v1", {"max_tokens": 200}, "off"),
    ("http://192.168.1.10:8000/v1", {"max_tokens": 200, "thinking_mode": "on"}, "on"),
    ("http://192.168.1.10:8000/v1", {"max_tokens": 4096}, None),
    ("http://192.168.1.10:8000/v1", {"max_tokens": 0}, None),
    ("https://api.example.com/v1", {"max_tokens": 200}, None),
])
async def test_short_local_replies_are_not_spent_on_thinking(monkeypatch, url, options, expected):
    seen = {}

    async def fake_stream(*_args, **kwargs):
        seen.update(kwargs)
        yield 'data: {"delta": "ok"}\n\n'

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *_args: 32768)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda _key: None)

    await llm_core.llm_call_async(url, "Ajax", [{"role": "user", "content": "hi"}], stream=True, **options)

    assert seen["thinking_mode"] == expected
