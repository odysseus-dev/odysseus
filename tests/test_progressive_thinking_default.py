"""Progressive-thinking models keep their native thinking default in chat."""

from __future__ import annotations

import pytest

from src import llm_core
from src.model_profiles import (
    supports_user_thinking_toggle,
    thinking_mode_for_model_without_toggle,
    uses_odysseus_progressive_thinking,
)

LOCAL_CHAT = "http://127.0.0.1:8080/v1/chat/completions"


@pytest.mark.parametrize(
    "model",
    ["ajax_c375", "Ajax-9B", "provider/odysseus-qwen3.5-9b"],
)
def test_progressive_models_send_no_disable_when_there_is_no_user_toggle(model):
    assert uses_odysseus_progressive_thinking(model)
    assert not supports_user_thinking_toggle(model)
    mode = thinking_mode_for_model_without_toggle(model)
    assert mode is None

    payload = {}
    llm_core._apply_local_qwen_thinking_mode(payload, LOCAL_CHAT, model, mode)
    assert "chat_template_kwargs" not in payload


def test_explicit_internal_off_still_disables_progressive_models():
    payload = {}
    llm_core._apply_local_qwen_thinking_mode(payload, LOCAL_CHAT, "ajax_c375", "off")
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.parametrize("model", ["llama-3.3-70b", "gpt-4o", "qwen3-omni"])
def test_non_progressive_models_without_toggle_keep_explicit_off(model):
    assert not supports_user_thinking_toggle(model)
    assert thinking_mode_for_model_without_toggle(model) == "off"
