"""Replay the same tool names that GPT-OSS saw in the previous request."""
import copy

import pytest

from src.llm_core import _build_ollama_payload, _openai_stream_payload, _unalias_harmony_tool_name


def _names(tools):
    return [t["function"]["name"] for t in tools]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("model", ["gpt-oss:20b", "qwen3:8b"])
def test_replayed_tool_names_match_the_advertised_schema(model, native):
    names = ["python", "bash", "browser", "web_search"]
    tools = [{"type": "function", "function": {"name": n, "parameters": {}}} for n in names]
    aliases = ["run_python_code", "run_shell_command", "web_browser_tool", "web_search"]
    expected = aliases if model == "gpt-oss:20b" else names

    def payload(messages):
        if native:
            return _build_ollama_payload(model, messages, 0, 256, stream=True, tools=tools)
        url = "https://provider.example.test/v1"
        return _openai_stream_payload(url, url + "/chat/completions", "openai", model,
                                      messages, 0, 256, tools, None, False, None)

    messages = [{"role": "user", "content": "Compare the results."}]
    first = payload(messages)
    assert _names(first["tools"]) == expected
    calls = [
        {"id": str(i), "type": "function", "function": {
            "name": _unalias_harmony_tool_name(name, model), "arguments": '{"text":"python"}',
        }}
        for i, name in enumerate(_names(first["tools"]))
    ]
    assert _names(calls) == names
    messages.append({"role": "assistant", "content": None, "tool_calls": calls})
    messages.extend({"role": "tool", "tool_call_id": str(i), "name": name, "content": "ok"}
                    for i, name in enumerate(names))
    original = copy.deepcopy(messages)
    second = payload(messages)
    history = second["messages"]
    assert _names(history[1]["tool_calls"]) == _names(second["tools"]) == expected
    assert [r["name"] for r in history[2:]] == expected
    if native:
        assert [r["tool_name"] for r in history[2:]] == expected
        assert history[1]["tool_calls"][0]["function"]["arguments"] == {"text": "python"}
    else:
        assert history[1]["tool_calls"][0]["function"]["arguments"] == '{"text":"python"}'
    assert messages == original
    assert _names(tools) == names


def test_ollama_pairs_unnamed_results_when_no_new_tools_are_offered():
    history = [
        {"role": "assistant", "tool_calls": [
            {"id": "a", "function": {"name": "bash", "arguments": "{}"}},
            {"id": "b", "function": {"name": "python", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "b", "content": "ok"},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
    ]
    payload = _build_ollama_payload("gpt-oss:20b", history, 0, 256)
    assert "tools" not in payload
    assert [r["tool_name"] for r in payload["messages"][1:]] == ["run_python_code", "run_shell_command"]
