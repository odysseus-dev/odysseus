"""Native Ollama EOF is incomplete unless the provider sends done."""
import json

import pytest

from tests.test_provider_protocol_compat import _stream


@pytest.mark.parametrize("message", [{}, {"content": "partial"},
    {"tool_calls": [{"function": {"name": "web_search", "arguments": {"query": "Lisbon"}}}]}])
@pytest.mark.parametrize("done", [False, True])
async def test_ollama_requires_done_for_completion(monkeypatch, message, done):
    lines = [json.dumps({"message": message, "done": False})]
    if done:
        lines.append(json.dumps({"done": True, "prompt_eval_count": 3, "eval_count": 2}))
    chunks, events, _ = await _stream(monkeypatch, lines, url="http://localhost:11434")
    assert ("data: [DONE]\n\n" in chunks) == done
    assert any(e.get("type") == "tool_calls" for e in events) == (done and bool(message.get("tool_calls")))
    assert any(e.get("type") == "usage" for e in events) == done
    assert any(e.get("fallback_eligible") is False and e.get("status") == 502 for e in events) != done
    if message.get("content"):
        assert any(e.get("delta") == "partial" for e in events)
