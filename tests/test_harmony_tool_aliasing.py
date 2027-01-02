"""Tools whose names collide with harmony built-ins must be aliased for gpt-oss.

gpt-oss (harmony format) ships BUILT-IN tools named `python` and `browser`,
invoked with the raw body as the argument (`to=python` + bare source), while
custom functions use `to=functions.NAME` + JSON. Exposing our own tool under a
built-in's name makes the model answer with the built-in convention: it emits
raw code, the server tries to parse it as JSON, and the request dies with
"error parsing tool call: raw='import sys, ...'". Streaming is worse — Ollama
truncates the stream instead of reporting it, so the turn looks like an empty
response and the agent loop reads it as a stall.

Measured on gpt-oss:20b via Ollama /v1 with a fixed agentic prompt:
python+bash as-is 2/6, python renamed 5/6, both renamed 6/6.

The aliasing is transport-only and gpt-oss-only: every other model's tool
schemas must pass through untouched, and real tool names must come back out.
"""
import json

import pytest

from src import llm_core
from src.llm_core import (
    _alias_harmony_tools,
    _unalias_harmony_tool_name,
    _is_harmony_model,
)


def _tools(*names):
    return [
        {"type": "function", "function": {"name": n, "parameters": {}}}
        for n in names
    ]


def _names(tools):
    return [t["function"]["name"] for t in tools]


def test_gpt_oss_colliding_names_are_aliased():
    out = _alias_harmony_tools(_tools("python", "bash", "web_search"), "gpt-oss:20b")
    assert _names(out) == ["run_python_code", "run_shell_command", "web_search"]


def test_non_harmony_models_are_untouched():
    tools = _tools("python", "bash", "web_search")
    for model in ("qwen3-coder:30b", "gemma4:12b", "claude-opus-5", "gpt-4o", "llama-3.3"):
        out = _alias_harmony_tools(tools, model)
        assert _names(out) == ["python", "bash", "web_search"], model
        assert out is tools, f"{model} should get the same list object, not a copy"


def test_aliasing_does_not_mutate_the_caller_list():
    tools = _tools("python")
    _alias_harmony_tools(tools, "gpt-oss:20b")
    assert _names(tools) == ["python"], "caller's schema list must not be mutated"


def test_response_names_map_back_for_gpt_oss():
    assert _unalias_harmony_tool_name("run_python_code", "gpt-oss:20b") == "python"
    assert _unalias_harmony_tool_name("run_shell_command", "gpt-oss:20b") == "bash"
    # Unrelated names pass through untouched.
    assert _unalias_harmony_tool_name("web_search", "gpt-oss:20b") == "web_search"


@pytest.mark.parametrize("sent, name", [
    ("manage_calendar<|channel|>commentary", "manage_calendar"),
    ("manage_calendar <|constrain|>json", "manage_calendar"),
    ("  manage_calendar <|constrain|>json", "manage_calendar"),
    ("run_python_code<|channel|>commentary", "python"),
    ("<|channel|>commentary", ""),
])
def test_control_tokens_are_cut_from_a_gpt_oss_tool_name(sent, name):
    assert _unalias_harmony_tool_name(sent, "openai/gpt-oss-20b") == name
    assert _unalias_harmony_tool_name(sent, "qwen3") == sent


def test_non_string_tool_name_passes_through_without_crashing():
    assert _unalias_harmony_tool_name(None, "openai/gpt-oss-20b") is None
    assert _unalias_harmony_tool_name(123, "openai/gpt-oss-20b") == 123


@pytest.mark.parametrize("fragments, expected", [
    (["manage_calendar", "<|channel|>commentary"], "manage_calendar"),
    (["manage_calendar<|", "channel|>commentary"], "manage_calendar"),
    (["manage_calendar<", "|channel|>commentary"], "manage_calendar"),
    (["manage_calendar", "manage_calendar<|channel|>commentary"], "manage_calendar"),
    (["run_python", "_code<|channel|>commentary"], "python"),
    (["manage_calendar", "manage_calendar"], "manage_calendar"),
    (["s", "s", "h"], "ssh"),
])
async def test_stream_keeps_gpt_oss_tool_name_when_control_tokens_split_across_chunks(
    monkeypatch, fragments, expected,
):
    lines = []
    for i, frag in enumerate(fragments):
        tc = {"index": 0, "function": {"name": frag}}
        if i == 0:
            tc["id"] = "call_1"
        lines.append("data: " + json.dumps({"choices": [{"delta": {"tool_calls": [tc]}}]}))
    lines.append(
        "data: " + json.dumps({
            "choices": [{
                "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]},
                "finish_reason": "tool_calls",
            }]
        })
    )
    lines.append("data: [DONE]")

    class _FakeResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            for line in lines:
                yield line

        async def aread(self):
            return b""

    class _FakeStreamCtx:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeStreamCtx()

    monkeypatch.setattr(llm_core, "_identify_ollama", lambda *a, **kw: None)
    monkeypatch.setattr(llm_core.httpx, "AsyncClient", _FakeClient)

    events = []
    async for chunk in llm_core.stream_llm(
        "http://127.0.0.1:8080/v1/chat/completions",
        "openai/gpt-oss-20b",
        [{"role": "user", "content": "hi"}],
        headers={"Authorization": "Bearer test-key"},
    ):
        if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
            events.append(json.loads(chunk[len("data: "):]))

    tool_events = [e for e in events if e.get("type") == "tool_calls"]
    assert len(tool_events) == 1
    assert tool_events[0]["calls"][0]["name"] == expected


def test_response_names_untouched_for_other_models():
    # A non-harmony model that genuinely has a tool called run_python_code
    # must not have it rewritten to `python`.
    assert _unalias_harmony_tool_name("run_python_code", "qwen3-coder:30b") == "run_python_code"


def test_harmony_detection():
    assert _is_harmony_model("gpt-oss:20b") is True
    assert _is_harmony_model("GPT-OSS:120B") is True
    assert _is_harmony_model("qwen3-coder:30b") is False
    assert _is_harmony_model("") is False
    assert _is_harmony_model(None) is False


def test_empty_and_none_tools_are_safe():
    assert _alias_harmony_tools(None, "gpt-oss:20b") is None
    assert _alias_harmony_tools([], "gpt-oss:20b") == []


def test_native_stream_calls_valid_rejects_non_string_tool_names():
    assert llm_core._native_stream_calls_valid([{"id": "call_1", "name": ["ls"], "arguments": "{}"}]) is False
    assert llm_core._native_stream_calls_valid([{"id": "call_1", "name": 123, "arguments": "{}"}]) is False
