"""Auto-fallback for OpenAI chat models that reject reasoning_effort + tools.

Some OpenAI models (gpt-5.x, gpt-6.x such as gpt-6.2-sol) return HTTP 400
"Function tools with reasoning_effort are not supported ... in
/v1/chat/completions". GPT-5.1+ accepts reasoning_effort="none"; GPT-5.0 and
GPT-6.x reject "none", so we drop the field entirely. A one-shot retry does
the same if a provider still rejects reasoning_effort.
"""
from pathlib import Path

from src import llm_core

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "src" / "llm_core.py").read_text(encoding="utf-8")


def test_gpt_5_and_6_version_detection():
    for model in ("gpt-6.2-sol", "openai/gpt-6.2-sol", "gpt-5.4-image-2", "gpt-5"):
        assert llm_core._openai_gpt_version(model)[0] >= 5, model
    for model in ("deepseek-flash", "gpt-4o", "gpt-oss-120b", ""):
        assert llm_core._openai_gpt_version(model)[0] < 5, model


def test_scrub_drops_reasoning_for_gpt_6_tools():
    payload = {"tools": [{"type": "function"}], "reasoning_effort": "high"}
    llm_core._scrub_openai_chat_tool_reasoning(
        payload, "https://api.openai.com/v1/chat/completions", "gpt-6.2-sol"
    )
    assert "reasoning_effort" not in payload

    gpt5 = {"tools": [{"type": "function"}], "reasoning_effort": "high"}
    llm_core._scrub_openai_chat_tool_reasoning(
        gpt5, "https://api.openai.com/v1/chat/completions", "gpt-5.4"
    )
    assert gpt5["reasoning_effort"] == "none"


def test_scrub_leaves_other_providers_and_plain_chats_alone():
    payload = {"tools": [{"type": "function"}], "reasoning_effort": "high"}
    llm_core._scrub_openai_chat_tool_reasoning(
        payload, "https://api.openai.com/v1/chat/completions", "gpt-4o"
    )
    assert payload["reasoning_effort"] == "high"
    other = {"reasoning_effort": "high"}
    llm_core._scrub_openai_chat_tool_reasoning(
        other, "https://api.openai.com/v1/chat/completions", "gpt-6.2-sol"
    )
    assert other["reasoning_effort"] == "high"


def test_automatic_retry_exists_for_reasoning_effort_rejection():
    assert "reasoning_recovery_attempted = False" in SOURCE
    assert '"reasoning_effort" in _stream_error_text(chunk).lower()' in SOURCE
    assert 'if key != "reasoning_effort"' in SOURCE
    assert "[reasoning-recovery]" in SOURCE


def test_native_tool_transport_error_triggers_textual_fallback():
    chunk = """event: error
data: {"error": {"message": "Function tools with reasoning_effort are not supported for gpt-6.2-sol in /v1/chat/completions."}}"""
    assert llm_core.native_tools_rejected(chunk)
    generic = 'event: error\ndata: {"error": {"message": "Rate limit exceeded"}}'
    assert not llm_core.native_tools_rejected(generic)
