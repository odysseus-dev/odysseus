"""Malformed catalog and history entries in the ChatGPT Subscription adapter."""

import httpx
import pytest

from src import chatgpt_subscription
from src.llm_core import _build_chatgpt_responses_payload


@pytest.mark.parametrize("models", [None, 42, False, "invalid", {"slug": "invalid"}])
def test_non_list_catalog_returns_no_models(monkeypatch, models):
    response = httpx.Response(200, json={"models": models})
    monkeypatch.setattr(chatgpt_subscription.httpx, "get", lambda *a, **kw: response)
    assert chatgpt_subscription.fetch_available_models("fixture") == []


def test_mixed_catalog_keeps_visible_models_in_priority_order(monkeypatch):
    response = httpx.Response(200, json={"models": [
        None, {"slug": "second", "priority": 2}, {"slug": "hidden", "visibility": "hide"},
        {"slug": "first", "priority": 1}, {"slug": "second"},
    ]})
    monkeypatch.setattr(chatgpt_subscription.httpx, "get", lambda *a, **kw: response)
    assert chatgpt_subscription.fetch_available_models("fixture") == ["first", "second"]


def test_response_input_skips_non_dict_messages():
    messages = ["stray", {"role": "user", "content": "Hello"}, None]
    assert chatgpt_subscription.build_responses_input(messages) == [
        {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
    ]


def test_payload_skips_invalid_entries_before_splitting_instructions():
    messages = [
        None, {"role": "system", "content": "Be brief."}, "stray",
        {"role": "user", "content": "Hello"}, 7, {"role": "assistant", "content": "Hi"},
    ]
    payload = _build_chatgpt_responses_payload("fixture", messages, 0.5, 128)
    assert payload["instructions"] == "Be brief."
    assert payload["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "Hi"}]},
    ]
