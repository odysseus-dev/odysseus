"""Wire protocol tests through the canonical candidate and real llm_core."""
import json

import httpx
import pytest

from src import llm_core
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import request, run


PROVIDERS = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "local-openai": ("http://127.0.0.1:18403/v1", "local/display"),
    "anthropic": ("https://api.anthropic.com/v1", "claude-3-5-sonnet"),
    "ollama": ("http://127.0.0.1:11434", "qwen2.5:7b"),
}


class WireResponse:
    def __init__(self, lines, status_code=200, body=b""):
        self.lines = lines
        self.status_code = status_code
        self.body = body

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def aread(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class ScriptedClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []
        self.targets = []

    def stream(self, method, target, **kwargs):
        assert method == "POST"
        self.targets.append(target)
        self.payloads.append(kwargs.get("json", {}))
        assert self.responses, "unexpected provider request"
        resp = self.responses.pop(0)
        return resp if isinstance(resp, WireResponse) else WireResponse(resp)


def _sse(value):
    return "data: " + json.dumps(value)


def _openai_round(calls, *, ending="tool_calls", reasoning="provider reasoning"):
    lines = []
    if reasoning:
        lines.append(_sse({"choices": [{"delta": {"reasoning_content": reasoning},
                                         "finish_reason": None}]}))
    for index, call in enumerate(calls):
        lines.append(_sse({"choices": [{"delta": {"tool_calls": [{
            "index": index, "id": call["id"], "type": "function",
            "function": {"name": "read_file", "arguments": call["arguments"]},
        }]}, "finish_reason": None}]}))
    lines.extend([_sse({"choices": [{"delta": {}, "finish_reason": ending}]}), "data: [DONE]"])
    return lines


def _anthropic_round(calls, *, ending="tool_use"):
    frames = [{"type": "message_start", "message": {"model": "claude-fixture", "usage": {"input_tokens": 7}}}]
    for index, call in enumerate(calls):
        args = call["arguments"]
        frames.extend([
            {"type": "content_block_start", "index": index,
             "content_block": {"type": "tool_use", "id": call["id"], "name": "read_file", "input": {}}},
            {"type": "content_block_delta", "index": index,
             "delta": {"type": "input_json_delta", "partial_json": args}},
            {"type": "content_block_stop", "index": index},
        ])
    frames.extend([
        {"type": "message_delta", "delta": {"stop_reason": ending}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ])
    return [_sse(frame) for frame in frames]


def _ollama_round(calls, *, ending="stop", arguments_kind="object"):
    native_calls = []
    for call in calls:
        args = json.loads(call["arguments"])
        if arguments_kind == "array":
            args = [args]
        native_calls.append({"id": call["id"], "function": {"name": "read_file", "arguments": args}})
    return [json.dumps({"model": "qwen-fixture", "message": {
                "thinking": "provider reasoning", "tool_calls": native_calls},
            "done": True, "done_reason": ending, "prompt_eval_count": 9, "eval_count": 4})]


def _tool_calls(workspace):
    a, b = workspace / "input.txt", workspace / "second.txt"
    a.write_text("first local evidence")
    b.write_text("second local evidence")
    return [
        {"id": "provider-read-a", "arguments": json.dumps({"path": str(a)})},
        {"id": "provider-read-b", "arguments": json.dumps({"path": str(b)})},
    ]


def _answer_round(provider):
    if provider in {"openai", "local-openai"}:
        return [_sse({"choices": [{"delta": {"content": "Both files contain local evidence."},
                                    "finish_reason": None}]}),
                _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}), "data: [DONE]"]
    if provider == "anthropic":
        return [_sse({"type": "content_block_start", "index": 0,
                      "content_block": {"type": "text", "text": ""}}),
                _sse({"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": "Both files contain local evidence."}}),
                _sse({"type": "content_block_stop", "index": 0}),
                _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
                _sse({"type": "message_stop"})]
    return [json.dumps({"model": "qwen-fixture", "message": {
                "thinking": "reasoned from both reads", "content": "Both files contain local evidence."},
            "done": True, "done_reason": "stop"})]


@pytest.fixture(autouse=True)
def candidate_and_offline(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    monkeypatch.setenv("ODYSSEUS_LOCAL_MODEL_GATE", "true")
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *args: False)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *args: None)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *args: 8192)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_real_wire_provider_dispatches_sibling_reads_and_preserves_history(
        monkeypatch, security_admin, provider, entry):
    url, model = PROVIDERS[provider]
    calls = _tool_calls(security_admin)
    if provider in {"openai", "local-openai"}:
        first_round = _openai_round(calls)
    elif provider == "anthropic":
        first_round = _anthropic_round(calls)
    else:
        first_round = _ollama_round(calls)
    client = ScriptedClient([first_round, _answer_round(provider)])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, entry)
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read both files in the workspace."}])

    chunks, events = await run(options, entry)

    assert len(client.payloads) == 2
    if provider == "local-openai":
        assert client.targets == [url + "/chat/completions"] * 2
        assert all(payload["model"] == model for payload in client.payloads)
    starts = [event for event in events if event.get("type") == "tool_start"]
    assert [event["call_id"] for event in starts] == ["provider-read-a", "provider-read-b"]
    outputs = [event for event in events if event.get("type") == "tool_output"]
    assert [event["output"] for event in outputs] == ["first local evidence", "second local evidence"]
    assert any("Both files contain local evidence." in chunk for chunk in chunks)
    assert not any(chunk.startswith("event: error") for chunk in chunks)

    second = client.payloads[1]
    if provider in {"openai", "local-openai"}:
        assistant = next(message for message in second["messages"]
                         if message.get("role") == "assistant" and message.get("tool_calls"))
        assert [call["id"] for call in assistant["tool_calls"]] == ["provider-read-a", "provider-read-b"]
        assert assistant["reasoning_content"] == "provider reasoning"
        assert [message["tool_call_id"] for message in second["messages"]
                if message.get("role") == "tool"] == ["provider-read-a", "provider-read-b"]
    elif provider == "anthropic":
        assistant = next(message for message in second["messages"] if message["role"] == "assistant")
        result_message = next(message for message in second["messages"]
                              if message["role"] == "user" and isinstance(message["content"], list)
                              and message["content"] and message["content"][0].get("type") == "tool_result")
        assert [block["id"] for block in assistant["content"] if block["type"] == "tool_use"] == [
            "provider-read-a", "provider-read-b"]
        assert [block["tool_use_id"] for block in result_message["content"]] == [
            "provider-read-a", "provider-read-b"]
        assert client.payloads[0]["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    else:
        assistant = next(message for message in second["messages"]
                         if message["role"] == "assistant" and message.get("tool_calls"))
        assert assistant["thinking"] == "provider reasoning"
        assert [call["id"] for call in assistant["tool_calls"]] == ["provider-read-a", "provider-read-b"]
        assert second["options"]["num_predict"] == 4096
        assert second["options"]["temperature"] >= 0


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("failure", ["incomplete", "malformed"])
async def test_bad_wire_termination_or_arguments_never_dispatch_native_batch(
        monkeypatch, security_admin, provider, failure):
    url, model = PROVIDERS[provider]
    calls = _tool_calls(security_admin)
    if failure == "malformed":
        calls[1]["arguments"] = "[not-an-object]" if provider != "ollama" else calls[1]["arguments"]
    if provider in {"openai", "local-openai"}:
        if failure == "malformed":
            calls[1]["arguments"] = "{"
        lines = _openai_round(calls, ending="length" if failure == "incomplete" else "tool_calls")
    elif provider == "anthropic":
        if failure == "malformed":
            calls[1]["arguments"] = "{"
        lines = _anthropic_round(calls, ending="max_tokens" if failure == "incomplete" else "tool_use")
    else:
        lines = _ollama_round(calls, ending="length" if failure == "incomplete" else "stop",
                              arguments_kind="array" if failure == "malformed" else "object")
    # A finished reply with a malformed call is not a failed stream. The model is asked again.
    asked_again = failure == "malformed" and provider != "ollama"
    client = ScriptedClient([lines, _answer_round(provider)] if asked_again else [lines])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read both files in the workspace."}])

    chunks, events = await run(options, "main")

    assert not any(event.get("type") == "tool_start" for event in events)
    assert not any(event.get("type") == "tool_output" for event in events)
    assert len(client.payloads) == (2 if asked_again else 1)
    assert any(chunk.startswith("event: error") for chunk in chunks) is not asked_again
    if failure == "incomplete":
        assert any(llm_core.TRUNCATED_PROVIDER_ROUND in chunk for chunk in chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_context_projection_preserves_unspecified_output_limit(monkeypatch, security_admin, entry):
    url, model = PROVIDERS["local-openai"]
    client = ScriptedClient([_answer_round("local-openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, entry)
    options.update(endpoint_url=url, model=model, max_tokens=None, max_tool_calls=None,
                   context_length=8192, max_rounds=1)
    chunks, _ = await run(options, entry)
    assert len(client.payloads) == 1
    payload, = client.payloads
    assert "max_tokens" not in payload and "max_completion_tokens" not in payload
    assert any("Both files contain local evidence." in chunk for chunk in chunks)
    assert not any(chunk.startswith("event: error") for chunk in chunks)


async def test_gemini_indexless_parallel_calls_and_thought_signature(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    # Simulate Gemini emitting parallel calls with index=None and extra_content.thought_signature
    lines = [
        _sse({"choices": [{"delta": {
            "tool_calls": [{
                "index": None,
                "id": calls[0]["id"],
                "type": "function",
                "function": {"name": "read_file", "arguments": calls[0]["arguments"]},
                "extra_content": {"google": {"thought_signature": "opaque-sig-a"}},
            }],
        }, "finish_reason": None}]}),
        _sse({"choices": [{"delta": {
            "tool_calls": [{
                "index": None,
                "id": calls[1]["id"],
                "type": "function",
                "function": {"name": "read_file", "arguments": calls[1]["arguments"]},
                "extra_content": {"google": {"thought_signature": "opaque-sig-b"}},
            }],
        }, "finish_reason": None}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
        "data: [DONE]",
    ]

    client = ScriptedClient([lines, _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read both files in the workspace."}])

    chunks, events = await run(options, "main")

    assert len(client.payloads) == 2
    # Verify assistant message in second request preserves extra_content with thought signatures
    second_request = client.payloads[1]
    assistant = next(m for m in second_request["messages"] if m.get("role") == "assistant" and m.get("tool_calls"))
    assert len(assistant["tool_calls"]) == 2
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "opaque-sig-a"
    assert assistant["tool_calls"][1]["extra_content"]["google"]["thought_signature"] == "opaque-sig-b"
    assert any("Both files contain local evidence." in chunk for chunk in chunks)


async def test_deepseek_reasoning_content_wire_round(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    lines = _openai_round(calls, reasoning="DeepSeek step-by-step reasoning")

    client = ScriptedClient([lines, _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read both files in the workspace."}])

    chunks, events = await run(options, "main")

    assert len(client.payloads) == 2
    second_request = client.payloads[1]
    assistant = next(m for m in second_request["messages"] if m.get("role") == "assistant" and m.get("tool_calls"))
    assert assistant["reasoning_content"] == "DeepSeek step-by-step reasoning"
    assert any("Both files contain local evidence." in chunk for chunk in chunks)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "ollama"])
async def test_unexpected_stream_truncation_without_terminal_never_dispatches(
        monkeypatch, security_admin, provider):
    url, model = PROVIDERS[provider]
    calls = _tool_calls(security_admin)
    if provider in {"openai", "local-openai"}:
        # Delivers tool call fragment, but stream terminates abruptly with no finish_reason and no [DONE]
        lines = [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": calls[0]["id"], "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "input.txt"}'},
            }]}, "finish_reason": None}]}),
        ]
    elif provider == "anthropic":
        # Anthropic content block starts and sends partial JSON, but disconnects without content_block_stop or message_stop
        lines = [
            _sse({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "tool_use", "id": calls[0]["id"], "name": "read_file", "input": {}}}),
            _sse({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": '{"path": "input.txt"}'}}),
        ]
    else:
        # Ollama NDJSON without done flag
        lines = [
            json.dumps({"model": "qwen-fixture", "message": {
                "tool_calls": [{"id": calls[0]["id"], "function": {"name": "read_file", "arguments": {"path": "input.txt"}}}]},
                "done": False}),
        ]

    client = ScriptedClient([lines])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=2,
                   messages=[{"role": "user", "content": "Read input.txt."}])

    chunks, events = await run(options, "main")

    # Incomplete stream must NEVER dispatch tools
    assert not any(event.get("type") == "tool_start" for event in events)
    assert not any(event.get("type") == "tool_output" for event in events)
    assert any(chunk.startswith("event: error") for chunk in chunks)


_real_retry_delay = llm_core.StrictProviderRetry.next_delay


def _fast_retry_delay(budget, retry_after):
    delay = _real_retry_delay(budget, retry_after)
    return 0 if delay is not None else None


@pytest.mark.parametrize("status_code", [500, 503, 429])
async def test_provider_http_error_on_wire_fails_cleanly(monkeypatch, security_admin, status_code):
    url, model = PROVIDERS["openai"]
    error_body = json.dumps({"error": {"message": f"Simulated {status_code} error", "type": "server_error"}}).encode()
    wire_error = WireResponse([], status_code=status_code, body=error_body)

    attempts = 3 if status_code in (503, 429) else 1
    client = ScriptedClient([wire_error] * attempts)
    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", _fast_retry_delay)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=2,
                   messages=[{"role": "user", "content": "Say hello."}])

    chunks, events = await run(options, "main")

    assert not any(event.get("type") == "tool_start" for event in events)
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert len(client.payloads) == attempts
    assert any(f"{status_code}" in chunk for chunk in chunks)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "ollama"])
async def test_usage_accounting_across_wire_providers(monkeypatch, security_admin, provider):
    url, model = PROVIDERS[provider]
    if provider in {"openai", "local-openai"}:
        lines = [
            _sse({"choices": [{"delta": {"content": "Hello from wire."}, "finish_reason": None}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 42, "completion_tokens": 15, "cost": 0.003}}),
            "data: [DONE]",
        ]
    elif provider == "anthropic":
        lines = [
            _sse({"type": "message_start", "message": {"model": "claude-fixture", "usage": {"input_tokens": 42}}}),
            _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello from wire."}}),
            _sse({"type": "content_block_stop", "index": 0}),
            _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 15}}),
            _sse({"type": "message_stop"}),
        ]
    else:
        lines = [
            json.dumps({"model": "qwen-fixture", "message": {"content": "Hello from wire."},
                        "done": True, "done_reason": "stop",
                        "prompt_eval_count": 42, "eval_count": 15}),
        ]

    client = ScriptedClient([lines])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=1,
                   messages=[{"role": "user", "content": "Say hello."}])

    chunks, events = await run(options, "main")

    assert any("Hello from wire." in chunk for chunk in chunks)
    metric_events = [e for e in events if e.get("type") == "metrics"]
    assert len(metric_events) == 1
    m_data = metric_events[0]["data"]
    assert m_data["input_tokens"] == 42
    assert m_data["output_tokens"] == 15
    if provider in {"openai", "local-openai"}:
        assert m_data.get("cost_usd") == 0.003


@pytest.mark.parametrize("scenario,wire_lines", [
    ("empty", []),
    ("text_eof", [_sse({"choices": [{"delta": {"content": "Incomplete text."}}]})]),
    ("text_length_done", [
        _sse({"choices": [{"delta": {"content": "Truncated text."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "length"}]}),
        "data: [DONE]",
    ]),
])
async def test_openai_incomplete_stream_fails_cleanly(monkeypatch, security_admin, scenario, wire_lines):
    url, model = PROVIDERS["openai"]
    client = ScriptedClient([wire_lines])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=1,
                   messages=[{"role": "user", "content": "Say hello."}])

    chunks, events = await run(options, "main")

    assert not any(event.get("type") == "tool_start" for event in events)
    assert any(chunk.startswith("event: error") for chunk in chunks)
    terminal_events = [e for e in events if e.get("type") in {"metrics", "agent_terminal"}]
    assert len(terminal_events) == 1
    assert terminal_events[0]["type"] == "agent_terminal"
    decision_events = [e for e in events if e.get("type") == "completion_decision"]
    assert len(decision_events) == 1
    assert decision_events[0]["data"]["status"] == "failed"


async def test_openai_wire_trailers_handled_correctly(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)

    # 1. Late usage trailer after [DONE] should be folded into usage metrics
    late_usage = _sse({"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "cost": 0.02}})
    lines_usage = [
        _sse({"choices": [{"delta": {"content": "A short answer."}}]}),
        _sse({"choices": [{"finish_reason": "stop"}]}),
        "data: [DONE]",
        late_usage,
    ]
    client = ScriptedClient([lines_usage])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=1,
                   messages=[{"role": "user", "content": "Say hello."}])

    chunks, events = await run(options, "main")
    metric_events = [e for e in events if e.get("type") == "metrics"]
    assert len(metric_events) == 1
    assert metric_events[0]["data"]["input_tokens"] == 11
    assert metric_events[0]["data"]["output_tokens"] == 7
    assert metric_events[0]["data"]["cost_usd"] == 0.02

    # 2. A redundant [DONE] trailer is idempotent and settles the round once
    lines_duplicate = [
        _sse({"choices": [{"delta": {"content": "A short answer."}}]}),
        _sse({"choices": [{"finish_reason": "stop"}]}),
        "data: [DONE]",
        "data: [DONE]",
    ]
    client = ScriptedClient([lines_duplicate])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    chunks, events = await run(options, "main")
    assert not any(chunk.startswith("event: error") for chunk in chunks)
    assert chunks.count("data: [DONE]\n\n") == 1
    terminal_events = [e for e in events if e.get("type") in {"metrics", "agent_terminal"}]
    assert len(terminal_events) == 1
    assert terminal_events[0]["type"] == "metrics"

    # 3. Late error trailer after valid tool batch should invalidate round and prevent tool execution
    lines_late_err = _openai_round(calls) + [_sse({"error": {"message": "Late provider failure", "status": 503}})]
    client = ScriptedClient([lines_late_err, _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options.update(max_rounds=2)
    chunks, events = await run(options, "main")
    assert not any(e.get("type") == "tool_start" for e in events)
    assert any(chunk.startswith("event: error") for chunk in chunks)
    terminal_events = [e for e in events if e.get("type") in {"metrics", "agent_terminal"}]
    assert len(terminal_events) == 1
    assert terminal_events[0]["type"] == "agent_terminal"


async def test_legacy_main_duplicate_terminal_frame_dispatches_each_tool_once(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    tool_prefix = _openai_round(calls, reasoning="")
    duplicate_round = [*tool_prefix, "data: [DONE]"]
    client = ScriptedClient([duplicate_round, _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "false")

    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=2,
                   messages=[{"role": "user", "content": "Read the files."}])
    chunks, events = await run(options, "main")

    starts = [e for e in events if e.get("type") == "tool_start"]
    assert len(starts) == len(calls)
    assert all(e.get("tool") == "read_file" for e in starts)
    assert len(client.payloads) == 2
    assert not any(chunk.startswith("event: error") for chunk in chunks)
    assert chunks.count("data: [DONE]\n\n") == 1


async def test_trailer_drain_deadline_and_invalid_data_safety(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    tool_prefix = _openai_round(calls, reasoning="")

    # 1. Malformed JSON trailer prevents tool dispatch
    client = ScriptedClient([[*tool_prefix, "data: {malformed-json"], _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=2,
                   messages=[{"role": "user", "content": "Read the files."}])
    chunks, events = await run(options, "main")
    assert not any(e.get("type") == "tool_start" for e in events)
    assert any(chunk.startswith("event: error") for chunk in chunks)

    # 2. Late content continuation after [DONE] prevents tool dispatch
    late_content_line = _sse({"choices": [{"delta": {"content": "Late continuation text."}}]})
    client2 = ScriptedClient([[*tool_prefix, late_content_line], _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client2)
    chunks2, events2 = await run(options, "main")
    assert not any(e.get("type") == "tool_start" for e in events2)
    assert any(chunk.startswith("event: error") for chunk in chunks2)

    # 3. Trailer error preserves status code (e.g. 503)
    late_503 = _sse({"error": {"message": "Service temporarily unavailable", "status": 503}})
    client3 = ScriptedClient([[*tool_prefix, late_503], _answer_round("openai")])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client3)
    chunks3, events3 = await run(options, "main")
    assert not any(e.get("type") == "tool_start" for e in events3)
    err_chunk = next(c for c in chunks3 if c.startswith("event: error"))
    err_data = json.loads(err_chunk.split("data: ", 1)[1])
    assert err_data["status"] == 503
    assert err_data["error"] == "Provider request failed (HTTP 503)."


async def test_d13_held_invalid_trailer_rejects_durable_settlement(monkeypatch, tmp_path):
    import httpx

    class MockProvider:
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b""))

    class MockD13:
        provider = MockProvider()
        target = "http://d13.test/v1/chat/completions"
        body = json.dumps({"model": "gpt-4o"}).encode()
        tokens = 10
        input_budget = 100
        refusals = []
        def require_current(self, *, final):
            pass
        def register(self, task):
            pass

    calls = _tool_calls(tmp_path)
    tool_prefix = _openai_round(calls, reasoning="")
    malformed_round = [*tool_prefix, "data: {invalid-trailer"]

    d13_sub = MockD13()
    d13_content = ("\n\n".join(malformed_round) + "\n\n").encode()
    d13_sub.provider.transport = httpx.MockTransport(lambda req: httpx.Response(200, content=d13_content))

    try:
        chunks = [c async for c in llm_core.stream_llm(
            url="http://d13.test/v1/chat/completions",
            model="gpt-4o",
            messages=[{"role": "user", "content": "hi"}],
            _d13_submission=d13_sub,
        )]
        assert any(c.startswith("event: error") for c in chunks)
    except ValueError as exc:
        assert "Malformed" in str(exc)


class _ByteStreamBody(httpx.AsyncByteStream):
    """Deterministic AsyncByteStream fixture for byte-level SSE framing tests."""

    def __init__(self, chunks, *, pause=False):
        import asyncio
        self.chunks = list(chunks)
        self.pause = pause
        self.closed = False
        self.cancelled = False
        self.gate = None
        self.read_entered = asyncio.Event()

    async def __aiter__(self):
        import asyncio
        for item in self.chunks:
            if isinstance(item, tuple):
                delay_gate, value = item
                self.gate = delay_gate
                self.read_entered.set()
                try:
                    await delay_gate.wait()
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                if isinstance(value, Exception):
                    raise value
                if value is not None:
                    yield value
            elif isinstance(item, Exception):
                raise item
            else:
                yield item
        if self.pause:
            self.read_entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    async def aclose(self):
        self.closed = True


def _make_byte_client(body):
    import httpx

    async def _stream_handler(request):
        return httpx.Response(200, stream=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(_stream_handler), trust_env=False)


def _byte_round_chunks(trailer_bytes=b"", *, content="Fixture answer.", finish="stop", include_done=True):
    lines = [_sse({"choices": [{"delta": {"content": content}}]})]
    if finish is not None:
        lines.append(_sse({"choices": [{"delta": {}, "finish_reason": finish}]}))
    if include_done:
        lines.append("data: [DONE]")
    prefix = ("\n\n".join(lines) + "\n\n").encode("utf-8")
    return [prefix] + ([trailer_bytes] if trailer_bytes else [])


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_canonical_truncation_fails_without_advertised_tools(monkeypatch, security_admin, entry):
    url, model = PROVIDERS["openai"]
    client = ScriptedClient([[_sse({"choices": [{"delta": {"content": "Truncated text."}}]})]])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, entry)
    options.update(
        endpoint_url=url,
        model=model,
        max_rounds=1,
        force_textual_tool_transport=True,
        messages=[{"role": "user", "content": "Say hello."}],
    )
    chunks, events = await run(options, entry)

    assert len(client.payloads) == 1
    assert not client.payloads[0].get("tools")
    assert not any(e.get("type") == "tool_start" for e in events)
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks
    decisions = [e["data"]["status"] for e in events if e.get("type") == "completion_decision"]
    assert decisions == ["failed"]


async def test_canonical_textual_tool_truncation_never_dispatches(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    (security_admin / "input.txt").write_text("evidence")
    textual = '<tool_call>{"name":"read_file","arguments":{"path":"input.txt"}}</tool_call>'
    client = ScriptedClient([[_sse({"choices": [{"delta": {"content": textual}}]})]])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(
        endpoint_url=url,
        model=model,
        max_rounds=2,
        force_textual_tool_transport=True,
        messages=[{"role": "user", "content": "Read input.txt."}],
    )
    chunks, events = await run(options, "main")

    assert not any(e.get("type") == "tool_start" for e in events)
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks


async def test_default_main_text_only_eof_with_advertised_tools_refuses_without_settlement(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    client = ScriptedClient([[_sse({"choices": [{"delta": {"content": "Unsettled EOF answer."}}]})]])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "false")
    options = request(security_admin, "main")
    options.update(
        endpoint_url=url,
        model=model,
        max_rounds=1,
        messages=[{"role": "user", "content": "Say hello."}],
    )
    chunks, events = await run(options, "main")

    assert len(client.payloads[0].get("tools") or []) >= 1
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks
    assert [e["data"]["status"] for e in events if e.get("type") == "completion_decision"] == ["failed"]


async def test_canonical_valid_finish_at_eof_without_done_succeeds(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    tool_round = _openai_round(calls, reasoning="")[:-1]
    client = ScriptedClient([tool_round, _answer_round("openai")[:-1]])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(
        endpoint_url=url,
        model=model,
        max_rounds=3,
        messages=[{"role": "user", "content": "Read both files."}],
    )
    chunks, events = await run(options, "main")

    starts = [e["call_id"] for e in events if e.get("type") == "tool_start"]
    assert starts == ["provider-read-a", "provider-read-b"]
    assert "data: [DONE]\n\n" in chunks
    assert not any(c.startswith("event: error") for c in chunks)


@pytest.mark.parametrize("case,trailer_bytes,expected_status,expect_ok", [
    ("valid_usage_only", b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7,"cost":0.02}}\n\n', None, True),
    ("mixed_usage_and_late_content", b'data: {"choices":[{"delta":{"content":"Late"}}],"usage":{"prompt_tokens":11,"completion_tokens":7,"cost":0.02}}\n\n', 502, False),
    ("mixed_usage_and_error", b'data: {"error":{"message":"Trailer 503","status":503},"usage":{"prompt_tokens":11,"completion_tokens":7}}\n\n', 503, False),
    ("mixed_usage_and_metadata", b'data: {"model":"late-model","id":"late-id","choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7}}\n\n', 502, False),
    ("mixed_usage_and_bad_cost", b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7,"cost":-0.5}}\n\n', 502, False),
    ("mixed_usage_and_bad_timings", b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7},"timings":{"predicted_per_second":-1}}\n\n', 502, False),
    ("unknown_event_type", b'event: custom\ndata: {"x":1}\n\n', 502, False),
    ("bare_data_field", b'data\n\n', 502, False),
    ("empty_data_frame", b'data:   \n\n', 502, False),
    ("incomplete_sse_no_blank_separator", b'data: {"usage":{"prompt_tokens":11,"completion_tokens":7}}\n', 502, False),
    ("partial_line_at_eof", b'data: {"usage":', 502, False),
])
async def test_mixed_and_malformed_trailers_byte_boundary(
    monkeypatch, security_admin, case, trailer_bytes, expected_status, expect_ok
):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)
    tool_prefix = _openai_round(calls, reasoning="")
    prefix_bytes = ("\n\n".join(tool_prefix) + "\n\n").encode("utf-8")
    body = _ByteStreamBody([prefix_bytes, trailer_bytes])
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        options = request(security_admin, "main")
        options.update(
            endpoint_url=url,
            model=model,
            max_rounds=1 if not expect_ok else 2,
            messages=[{"role": "user", "content": "Read both files."}],
        )
        if expect_ok:
            # Use text round for single-round usage assertion
            body_text = _ByteStreamBody(_byte_round_chunks(trailer_bytes))
            async with _make_byte_client(body_text) as ok_client:
                monkeypatch.setattr(llm_core, "_get_http_client", lambda: ok_client)
                chunks, events = await run(options, "main")
            metrics = next(e["data"] for e in events if e.get("type") == "metrics")
            assert (metrics["input_tokens"], metrics["output_tokens"], metrics["cost_usd"]) == (11, 7, 0.02)
            assert "data: [DONE]\n\n" in chunks
            return

        chunks, events = await run(options, "main")

    assert body.closed is True
    assert not any(e.get("type") == "tool_start" for e in events), case
    assert "data: [DONE]\n\n" not in chunks
    err_payloads = [json.loads(c.split("data: ", 1)[1]) for c in chunks if c.startswith("event: error")]
    assert len(err_payloads) == 1
    assert err_payloads[0]["status"] == expected_status
    terminal = next(e["data"] for e in events if e.get("type") == "agent_terminal")
    assert terminal["input_tokens"] == 0 and terminal["output_tokens"] == 0


async def test_sse_multiple_events_one_chunk_and_split_across_chunks(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    # 1. Multiple events including valid trailer in a single network chunk
    single_chunk = (
        _sse({"choices": [{"delta": {"content": "One chunk."}}]}) + "\n\n"
        + _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + "\n\n"
        + "data: [DONE]\n\n"
        + _sse({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}}) + "\n\n"
    ).encode("utf-8")
    body1 = _ByteStreamBody([single_chunk])
    async with _make_byte_client(body1) as client1:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client1)
        options = request(security_admin, "main")
        options.update(endpoint_url=url, model=model, max_rounds=1, messages=[{"role": "user", "content": "Hi"}])
        chunks1, events1 = await run(options, "main")
    m1 = next(e["data"] for e in events1 if e.get("type") == "metrics")
    assert (m1["input_tokens"], m1["output_tokens"]) == (9, 4)
    assert "data: [DONE]\n\n" in chunks1

    # 2. One event split across many small chunks including CRLF split across chunks
    split_chunks = [
        b'data: {"choices":[{"delta":{"content":"Split"}}]}\r',
        b'\n\r\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        b'data: {"choices":',
        b'[],',
        b'"usage":{"prompt_tokens":5,"completion_tokens":3}}\r',
        b'\n\r',
        b'\n',
    ]
    body2 = _ByteStreamBody(split_chunks)
    async with _make_byte_client(body2) as client2:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client2)
        chunks2, events2 = await run(options, "main")
    m2 = next(e["data"] for e in events2 if e.get("type") == "metrics")
    assert (m2["input_tokens"], m2["output_tokens"]) == (5, 3)
    assert "data: [DONE]\n\n" in chunks2


async def test_trailer_byte_and_frame_bounds_enforced(monkeypatch, security_admin):
    import asyncio
    url, model = PROVIDERS["openai"]
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=1, messages=[{"role": "user", "content": "Hi"}])
    max_frame = llm_core._OPENAI_MAX_TRAILER_FRAME_BYTES
    max_total = llm_core._OPENAI_MAX_TRAILER_TOTAL_BYTES
    max_frames = llm_core._OPENAI_MAX_TRAILER_FRAMES

    # 1. Partial frame below bound on quiet connection -> rejected at deadline (not silent success)
    body_below = _ByteStreamBody(_byte_round_chunks(b'data: {"usage": "partial"'), pause=True)
    async with _make_byte_client(body_below) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, events = await run(options, "main")
    assert body_below.closed and body_below.cancelled
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks

    # 2. Partial frame at exact bound (no newline) at EOF -> rejected
    at_bound_partial = b"data: " + b"x" * (max_frame - 6)
    assert len(at_bound_partial) == max_frame
    body_at = _ByteStreamBody(_byte_round_chunks(at_bound_partial), pause=False)
    async with _make_byte_client(body_at) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, _ = await run(options, "main")
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks

    # 3. Valid JSON trailer line at exact frame bound -> accepted
    payload_suffix = b'{"usage":{"prompt_tokens":6,"completion_tokens":2}}'
    padding = b" " * (max_frame - len(b"data: ") - len(payload_suffix))
    valid_at_bound = b"data: " + padding + payload_suffix + b"\n\n"
    assert len(valid_at_bound) - 2 == max_frame
    body_valid_at = _ByteStreamBody(_byte_round_chunks(valid_at_bound), pause=False)
    async with _make_byte_client(body_valid_at) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, events = await run(options, "main")
    m = next(e["data"] for e in events if e.get("type") == "metrics")
    assert (m["input_tokens"], m["output_tokens"]) == (6, 2)
    assert "data: [DONE]\n\n" in chunks

    # 4. Partial frame above bound (max_frame + 1) and 64 KiB unterminated on quiet connection -> immediate fail
    above_bound = b"data: " + b"x" * (max_frame - 6 + 1)
    assert len(above_bound) == max_frame + 1
    for payload in (above_bound, b'data: {"usage":"' + b"x" * (64 * 1024)):
        body_over = _ByteStreamBody(_byte_round_chunks(payload), pause=True)
        async with _make_byte_client(body_over) as client:
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            chunks, _ = await run(options, "main")
        assert body_over.closed is True
        assert any(c.startswith("event: error") for c in chunks)
        assert "data: [DONE]\n\n" not in chunks

    # 5. Repeated keepalives within bound -> clean completion
    keepalives = b": keepalive\n" * 5
    body_ka = _ByteStreamBody(_byte_round_chunks(keepalives), pause=False)
    async with _make_byte_client(body_ka) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, _ = await run(options, "main")
    assert "data: [DONE]\n\n" in chunks

    # 6. Repeated keepalives exceeding frame cap -> rejected
    too_many_ka = b": keepalive\n" * (max_frames + 2)
    body_ka_over = _ByteStreamBody(_byte_round_chunks(too_many_ka), pause=False)
    async with _make_byte_client(body_ka_over) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, _ = await run(options, "main")
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks

    # 7. Total trailer bytes exceeding max_total across multiple frames -> rejected
    frame_chunk = b"data: " + b" " * 10000 + b'{"usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n'
    repeat_count = (max_total // len(frame_chunk)) + 1
    body_total_over = _ByteStreamBody(_byte_round_chunks(frame_chunk * repeat_count), pause=False)
    async with _make_byte_client(body_total_over) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, _ = await run(options, "main")
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks

    # 8. Frame split at deadline -> partial bytes held before deadline fail instead of silent success
    gate = asyncio.Event()
    body_split_deadline = _ByteStreamBody(
        [*_byte_round_chunks(b'data: {"usage":'), (gate, b'{"prompt_tokens":1}}\n\n')],
        pause=False,
    )
    async with _make_byte_client(body_split_deadline) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, _ = await run(options, "main")
    assert body_split_deadline.closed and body_split_deadline.cancelled
    assert any(c.startswith("event: error") for c in chunks)
    assert "data: [DONE]\n\n" not in chunks


@pytest.mark.parametrize("mode", ["mixed_usage_late_content", "malformed_trailer", "incomplete_eof", "main_multidata", "unframed_done", "quiet_after_done"])
async def test_d13_held_invalid_streams_leave_zero_durable_saves_in_sqlite(tmp_path, monkeypatch, mode):
    import sqlite3
    import httpx
    from src.agent_runtime.authority import request_authority_for_http
    from src.agent_runtime.invocation import ExecutionInvocation
    from src.agent_runtime.invocation_holder import ExecutionInvocationHolder
    from src.agent_runtime.journal import ActionJournal
    from src.agent_runtime.live_d13 import D13Enrollment, D13Provider, D13Request, consume_live_d13
    from src.tool_policy import ToolPolicy
    from src.turn_contract import resolve_full_inventory_contract
    from starlette.requests import Request
    from tests.test_hv2_integration_canonical_runtime import canonical_session_env

    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    with canonical_session_env(tmp_path) as (manager, database, store, evidence, db_path):
        from core.models import ChatMessage
        sess = manager.get_session("s1")
        with sqlite3.connect(db_path) as raw_conn:
            session_incarnation = raw_conn.execute(
                "SELECT incarnation FROM sessions WHERE id=?", ("s1",)
            ).fetchone()[0]
        http_req = Request({"type": "http", "headers": []})
        http_req.state.current_user = "alice"
        authority = request_authority_for_http(http_req, "Say hello.", owner="alice", session_id="s1")

        if mode == "mixed_usage_late_content":
            raw_sse = (
                'data: {"choices":[{"delta":{"content":"Scripted answer."},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n'
                'data: {"choices":[{"delta":{"content":"Late continuation."}}],"usage":{"prompt_tokens":2,"completion_tokens":1}}\n\n'
            ).encode()
        elif mode == "malformed_trailer":
            raw_sse = (
                'data: {"choices":[{"delta":{"content":"Scripted answer."},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n'
                'data: {invalid-trailer\n\n'
            ).encode()
        elif mode == "main_multidata":
            raw_sse = (
                b'data: {"choices":[{"delta":{"content":"First frame."}}]}\n'
                b'data: {"choices":[{"delta":{"content":"Second frame."},"finish_reason":"stop"}]}\n\n'
                b'data: [DONE]\n\n'
            )
        elif mode == "unframed_done":
            raw_sse = b'data: {"choices":[{"delta":{"content":"Answer."}}]}\n\ndata: [DONE]\n'
        elif mode == "quiet_after_done":
            raw_sse = _byte_round_chunks()[0]
        else:
            raw_sse = b'data: {"choices":[{"delta":{"content":"Truncated answer."}}]}\n\n'

        body = _ByteStreamBody([raw_sse], pause=mode == "quiet_after_done")
        dispatches = []
        provider = D13Provider(
            "http://d13-scripted.test/v1", "d13-model", 100_000, 32,
            httpx.MockTransport(lambda req: httpx.Response(200, stream=body)),
            lambda body: len(body),
        )
        contract = resolve_full_inventory_contract(schemas=[], policy=ToolPolicy())
        enrollment = D13Enrollment(store, "alice", "s1", provider, contract)
        source = manager.add_d13_user_message(
            sess, ChatMessage("user", "Say hello."), ("alice", session_incarnation), authority, store
        )
        d13_req = D13Request(enrollment, source, session_incarnation, "Say hello.")
        admission = store.admit(authority, source.message_incarnation, d13_req.prepared)
        from src.agent_runtime.effect_log import EffectLog
        from uuid import uuid4
        journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=evidence.directory))
        holder = ExecutionInvocationHolder(
            store, admission,
            ExecutionInvocation(journal, authority, endpoint_url=provider.url, model=provider.model),
            d13_request=d13_req,
        )
        orig_register = holder.register_dispatch
        holder.register_dispatch = lambda t, a: (dispatches.append(a), orig_register(t, a))[1]

        chunks = []
        failure = "Malformed provider event" if mode == "main_multidata" else "D13 provider rejected"
        with pytest.raises((ValueError, RuntimeError), match=failure):
            async for chunk in consume_live_d13(holder, manager, policy=ToolPolicy()):
                chunks.append(chunk)

        assert body.closed
        assert not dispatches
        assert "data: [DONE]\n\n" not in chunks
        cleanup = "UNKNOWN" if mode == "main_multidata" else "CLEAN"
        assert [(r.exit_disposition, r.cleanup_disposition) for r in holder.round_receipts] == [("FAILED", cleanup)]
        with sqlite3.connect(db_path) as raw_db:
            states = raw_db.execute("SELECT state FROM b2_executions WHERE session_id='s1'").fetchall()
            saves = raw_db.execute("SELECT COUNT(*) FROM b2_result_saves WHERE session_id='s1'").fetchone()[0]
        assert states == [("interrupted",)]
        assert saves == 0


@pytest.mark.parametrize("case", ["two_objects", "malformed_json", "invalid_field", "unframed_done", "mixed_usage"])
async def test_invalid_main_sse_event_never_releases_native_tools(monkeypatch, security_admin, case):
    from src.agent_runtime import canonical_engine

    tool_line, other_tool, finish, done = _openai_round(_tool_calls(security_admin), reasoning="")
    wire_cases = {
        "two_objects": f"{tool_line}\n{other_tool}\n\n{finish}\n\n{done}\n\n",
        "malformed_json": f"{tool_line}\n\ndata: {{broken\n\n{finish}\n\n{done}\n\n",
        "invalid_field": f"{tool_line}\ninvalid continuation\n\n{finish}\n\n{done}\n\n",
        "unframed_done": f"{tool_line}\n\n{done}\n",
        "mixed_usage": (
            f'{tool_line}\n\ndata: {{"usage":{{"prompt_tokens":8}},"content":"unrelated"}}\n\n'
            f"{finish}\n\n{done}\n\n"
        ),
    }
    body = _ByteStreamBody([wire_cases[case].encode()])
    rounds = []
    original = canonical_engine.owned_provider_round

    def capture(**kwargs):
        handle = original(**kwargs)
        rounds.append(handle)
        return handle

    monkeypatch.setattr(canonical_engine, "owned_provider_round", capture)
    options = request(security_admin, "main")
    options.update(endpoint_url=PROVIDERS["openai"][0], model=PROVIDERS["openai"][1], max_rounds=1,
                   messages=[{"role": "user", "content": "Read the two test fixture files."}])
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, events = await run(options, "main")

    assert body.closed
    assert not any(event.get("type") == "tool_start" for event in events)
    assert "data: [DONE]\n\n" not in chunks
    assert [json.loads(c.partition("data: ")[2])["status"]
            for c in chunks if c.startswith("event: error")] == [502]
    assert [e["type"] for e in events if e["type"] in {"agent_terminal", "metrics"}] == ["agent_terminal"]
    assert len(rounds) == 1
    assert (rounds[0].round_receipt.exit_disposition, rounds[0].round_receipt.cleanup_disposition) == ("FAILED", "CLEAN")
    assert rounds[0]._task.done()


async def test_legacy_unconfirmed_textual_round_is_display_only(monkeypatch, security_admin):
    (security_admin / "input.txt").write_text("test fixture")
    text = '<tool_call>{"name":"read_file","arguments":{"path":"input.txt"}}</tool_call>'
    body = _ByteStreamBody(_byte_round_chunks(content=text, finish=None, include_done=False))
    requests = []

    async def reply(req):
        requests.append(req)
        assert len(requests) == 1
        return httpx.Response(200, stream=body)

    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "false")
    options = request(security_admin, "main")
    options.update(endpoint_url=PROVIDERS["openai"][0], model=PROVIDERS["openai"][1], max_rounds=2,
                   messages=[{"role": "user", "content": "Read input.txt."}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, events = await run(options, "main")

    assert len(requests) == 1
    assert body.closed
    assert not any(e.get("type") == "tool_start" for e in events)
    assert [json.loads(c.partition("data: ")[2])["status"]
            for c in chunks if c.startswith("event: error")] == [502]
    assert "data: [DONE]\n\n" not in chunks


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("fragment", [False, True])
async def test_real_sse_multiline_utf8_and_crlf_boundaries(monkeypatch, newline, fragment):
    event = newline.join([
        b": comment", b"id: 12", b"event: message", b'data: {"choices":[',
        'data: {"delta":{"content":"Olá 🌻"},"finish_reason":"stop"}]}'.encode(),
        b"", b"data:[DONE]", b"", b'data: {"usage":{"prompt_tokens":4}}', b"", b"",
    ])
    parts = (bytes((byte,)) for byte in event) if fragment else [event]
    body = _ByteStreamBody(parts)
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks = [chunk async for chunk in llm_core.stream_llm(
            *PROVIDERS["openai"], [{"role": "user", "content": "Hi"}],
            _completion=llm_core.StreamCompletion.STRICT,
        )]
    assert body.closed
    assert not any(c.startswith("event: error") for c in chunks)
    assert [json.loads(c[6:])["delta"] for c in chunks if '"delta":' in c] == ["Olá 🌻"]
    assert any('"input_tokens": 4' in c for c in chunks)
    assert chunks.count("data: [DONE]\n\n") == 1


@pytest.mark.parametrize("trailer", [
    b'data: {"usage":{"prompt_tokens":1}}\n', b'\xc3',
    b'data: {"usage":{"prompt_tokens":1},"x":"\xff"}\n\n',
])
@pytest.mark.parametrize("pause", [False, True])
async def test_invalid_or_incomplete_trailer_cannot_settle(monkeypatch, trailer, pause):
    body = _ByteStreamBody(_byte_round_chunks(trailer), pause=pause)
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks = [chunk async for chunk in llm_core.stream_llm(
            *PROVIDERS["openai"], [{"role": "user", "content": "Hi"}],
        )]
    assert body.closed
    assert "data: [DONE]\n\n" not in chunks
    assert [json.loads(c.partition("data: ")[2])["status"]
            for c in chunks if c.startswith("event: error")] == [502]


@pytest.mark.parametrize("arrangement", ["joined", "separated", "fragmented"])
@pytest.mark.parametrize("limit", ["main_line", "main_frame", "trailer_frame", "trailer_total"])
async def test_raw_sse_limits_are_chunk_invariant(monkeypatch, arrangement, limit):
    monkeypatch.setattr(llm_core, "_OPENAI_MAX_STREAM_LINE_BYTES", 256)
    monkeypatch.setattr(llm_core, "_OPENAI_MAX_TRAILER_FRAME_BYTES", 128)
    monkeypatch.setattr(llm_core, "_OPENAI_MAX_TRAILER_TOTAL_BYTES", 256)
    prefix = _byte_round_chunks()[0]
    if limit.startswith("main"):
        prefix = prefix.split(b"data: [DONE]")[0]
    payload = {
        "main_line": b'data: {"text":"' + b'x' * 257 + b'"}\n\n',
        "main_frame": b"data: {" + b" " * 128 + b'\r\ndata: "choices":[]}' + b" " * 128 + b"\r\n\r\n",
        "trailer_frame": b"data: {" + b" " * 60 + b'\r\ndata: "usage":{"prompt_tokens":1}}' + b" " * 62 + b"\r\n\r\n",
        "trailer_total": (b": pad" + b" " * 51 + b"\r\n\r\n") * 5,
    }[limit]
    fragments = {
        "joined": [prefix + payload],
        "separated": [prefix, payload],
        "fragmented": [prefix, *(bytes((byte,)) for byte in payload)],
    }[arrangement]
    body = _ByteStreamBody(fragments)
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks = [chunk async for chunk in llm_core.stream_llm(
            *PROVIDERS["openai"], [{"role": "user", "content": "Hi"}],
            _completion=llm_core.StreamCompletion.STRICT,
        )]
    assert body.closed
    assert "data: [DONE]\n\n" not in chunks
    errors = [json.loads(c.partition("data: ")[2]) for c in chunks if c.startswith("event: error")]
    assert len(errors) == 1 and errors[0]["status"] == 502
    assert errors[0]["error"] == f"Malformed provider {'trailer' if limit.startswith('trailer') else 'event'}"


@pytest.mark.parametrize("first,second", [(b'data: {"usage":', b'{"prompt_tokens":1}}\n\n'),
                                         (b": heartbeat\n\n", b": heartbeat\n\n")])
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("phase", ["first_event", "trailer"])
async def test_absolute_deadline_across_reads(monkeypatch, first, second, strict, phase):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setattr(llm_core, "_OPENAI_TRAILER_DRAIN_TIMEOUT_S", 0.05)
    now = 0.0
    waits = []

    class TimedBody(httpx.AsyncByteStream):
        closed = False
        returned = []

        async def __aiter__(self):
            if phase == "trailer":
                yield _byte_round_chunks()[0]
            for fragment in (first, second):
                await asyncio.sleep(0)
                self.returned.append(fragment)
                yield fragment

        async def aclose(self):
            self.closed = True

    body = TimedBody()
    monkeypatch.setattr(llm_core, "_first_token_timeout", lambda *args: 0.05 if phase == "first_event" else 0)
    monkeypatch.setattr(llm_core, "time", SimpleNamespace(monotonic=lambda: now))

    async def virtual_wait_for(awaitable, *, timeout):
        nonlocal now
        waits.append(timeout)
        if timeout < 0.039:
            now += timeout
            awaitable.close()
            raise TimeoutError
        now += 0.04
        return await awaitable

    monkeypatch.setattr(asyncio, "wait_for", virtual_wait_for)
    completion = llm_core.StreamCompletion.STRICT if strict else llm_core.StreamCompletion.TEXT_COMPATIBILITY
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks = [chunk async for chunk in llm_core.stream_llm(
            *PROVIDERS["openai"], [{"role": "user", "content": "Hi"}], _completion=completion,
        )]
    assert body.closed
    assert body.returned == [first]
    assert waits == pytest.approx([0.05, 0.01])
    assert now == pytest.approx(0.05)
    errors = [json.loads(c.partition("data: ")[2])["status"]
              for c in chunks if c.startswith("event: error")]
    expected_success = phase == "trailer" and not strict and first.startswith(b":")
    assert errors == ([] if expected_success else [504 if phase == "first_event" else 502])
    assert ("data: [DONE]\n\n" in chunks) is expected_success


@pytest.mark.parametrize("case,status", [("primary", 429), ("trailer", 503), ("timeout", 504)])
async def test_real_wire_preserves_error_precedence_without_retry(monkeypatch, security_admin, case, status):
    messages = {
        "primary": [b'data: {"error":{"message":"Rate limited","status":429}}\n\ndata: {broken\n\n'],
        "trailer": _byte_round_chunks(b'data: {"error":{"message":"Unavailable","status":503}}\n\n'),
        "timeout": [*_byte_round_chunks(), httpx.ReadTimeout("fixture read timeout")],
    }
    requests = []
    body = _ByteStreamBody(messages[case])

    async def reply(req):
        requests.append(req)
        assert len(requests) == 1
        return httpx.Response(200, stream=body)

    options = request(security_admin, "main")
    options.update(endpoint_url=PROVIDERS["openai"][0], model=PROVIDERS["openai"][1], max_rounds=2,
                   messages=[{"role": "user", "content": "Hi"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        chunks, events = await run(options, "main")

    assert body.closed and len(requests) == 1
    assert not any(e.get("type") == "tool_start" for e in events)
    assert "data: [DONE]\n\n" not in chunks
    errors = [json.loads(c.partition("data: ")[2]) for c in chunks if c.startswith("event: error")]
    assert [e["status"] for e in errors] == [status]
    terminals = [e["data"] for e in events if e.get("type") == "agent_terminal"]
    assert len(terminals) == 1
    if case == "primary":
        assert errors[0]["secondary_framing_error"] == "Malformed provider trailer"
        assert terminals[0]["provider_cleanup_failures"] == ["provider_framing_error"]


async def test_cancellation_after_wire_done_joins_transport_without_completion(monkeypatch, security_admin):
    import asyncio
    from src.agent_runtime import canonical_engine

    handles = []
    owned = canonical_engine.owned_provider_round

    def capture(**options):
        handle = owned(**options)
        handles.append(handle)
        return handle

    monkeypatch.setattr(canonical_engine, "owned_provider_round", capture)
    monkeypatch.setattr(llm_core, "_OPENAI_TRAILER_DRAIN_TIMEOUT_S", 5)
    body = _ByteStreamBody(_byte_round_chunks(), pause=True)
    opts = request(security_admin, "main")
    opts.update(endpoint_url=PROVIDERS["openai"][0], model=PROVIDERS["openai"][1], max_rounds=1,
                messages=[{"role": "user", "content": "Hi"}])
    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        task = asyncio.create_task(run(opts, "main"))
        await asyncio.wait_for(body.read_entered.wait(), timeout=2)
        assert not handles[0].done_seen
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert body.closed and body.cancelled
    assert handles[0]._task.done()
    assert handles[0].round_receipt.exit_disposition == "FAILED"
    assert handles[0].round_receipt.cleanup_disposition == "CLEAN"


async def test_success_waits_for_response_context_to_close(monkeypatch):
    import asyncio

    close_entered = asyncio.Event()
    allow_close = asyncio.Event()

    class PausedClose(_ByteStreamBody):
        async def aclose(self):
            close_entered.set()
            await allow_close.wait()
            await super().aclose()

    body = PausedClose(_byte_round_chunks())
    chunks = []

    async def consume():
        async for chunk in llm_core.stream_llm(
            *PROVIDERS["openai"], [{"role": "user", "content": "Hi"}],
            _completion=llm_core.StreamCompletion.STRICT,
        ):
            chunks.append(chunk)

    async with _make_byte_client(body) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(close_entered.wait(), timeout=2)
            assert "data: [DONE]\n\n" not in chunks
        finally:
            allow_close.set()
            await task

    assert body.closed
    assert chunks.count("data: [DONE]\n\n") == 1


@pytest.mark.parametrize("textual", [False, True])
async def test_main_prompt_matches_tool_transport(monkeypatch, security_admin, textual):
    from src.prompt_security import UNTRUSTED_CONTEXT_POLICY

    url, model = PROVIDERS["openai"]
    client = ScriptedClient([[_sse({"choices": [{"delta": {"content": "Ready."},
                                               "finish_reason": "stop"}]}),
                              "data: [DONE]"]])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, force_textual_tool_transport=textual)
    chunks, _ = await run(options)

    payload, = client.payloads
    prompt = payload["messages"][0]["content"]
    assert UNTRUSTED_CONTEXT_POLICY in prompt
    assert "write a fenced code block with the tool name" not in prompt
    assert bool(payload.get("tools")) is not textual
    assert ("<tool_call>" in prompt) is textual
    _, marker, listed = prompt.partition("<tools>\n")
    assert bool(marker) is textual
    if textual:
        schemas = [json.loads(line) for line in listed.partition("\n</tools>")[0].splitlines()]
        assert schemas == options["turn_contract"].schemas()
    else:
        assert '"read_file"' not in prompt
        schemas = payload["tools"]
    assert [s["function"]["name"] for s in schemas] == ["read_file"]
    assert "data: [DONE]\n\n" in chunks


@pytest.mark.parametrize("status", [429, 503])
async def test_strict_precontent_retry_reuses_request_and_settles(monkeypatch, security_admin, status):
    url, model = PROVIDERS["openai"]
    error = WireResponse([], status_code=status)
    error.headers = {"Retry-After": "7200"}
    client = ScriptedClient([error, _answer_round("openai")])
    delays = []

    def next_delay(budget, retry_after):
        delays.append(_real_retry_delay(budget, retry_after))
        return 0

    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", next_delay)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    chunks, _ = await run(dict(request(security_admin, "main"), endpoint_url=url, model=model))

    assert len(client.payloads) == 2 and client.payloads[0] == client.payloads[1]
    assert delays == [15]
    assert "data: [DONE]\n\n" in chunks
    assert not any(chunk.startswith("event: error") for chunk in chunks)


async def test_strict_retry_budget_is_shared_across_fallbacks(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    alternate = "https://alternate.fixture.invalid/v1"
    error = WireResponse([], status_code=503)
    client = ScriptedClient([error] * 4)
    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", _fast_retry_delay)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = dict(request(security_admin, "main"), endpoint_url=url, model=model,
                   fallbacks=[(alternate, "alternate", {})], fallback_statuses={503},
                   fallback_on_empty=False)
    chunks, _ = await run(options)

    assert len(client.targets) == 4
    assert client.targets[:3] == [client.targets[0]] * 3
    assert client.targets[3].startswith(alternate)
    assert any(chunk.startswith("event: error") and "503" in chunk for chunk in chunks)


async def test_cancellation_releases_failed_transport_before_retry(monkeypatch, security_admin):
    import asyncio

    url, model = PROVIDERS["openai"]
    retry = asyncio.Event()
    closed = asyncio.Event()

    class BusyResponse(WireResponse):
        async def __aexit__(self, *args):
            closed.set()
            return False

    error = BusyResponse([], status_code=503)
    client = ScriptedClient([error])

    def next_delay(budget, retry_after):
        retry.set()
        return 10

    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", next_delay)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    task = asyncio.create_task(run(dict(request(security_admin, "main"), endpoint_url=url, model=model)))
    await asyncio.wait_for(retry.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert len(client.payloads) == 1


async def test_strict_retry_recovers_a_preheader_connection_failure(monkeypatch, security_admin):
    url, model = PROVIDERS["openai"]
    client = ScriptedClient([_answer_round("openai")])
    attempts = []

    class InitiallyOffline:
        def stream(self, method, target, **kwargs):
            attempts.append(target)
            if len(attempts) == 1:
                raise httpx.ConnectError("fixture refused the connection before headers")
            return client.stream(method, target, **kwargs)

    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", _fast_retry_delay)
    monkeypatch.setattr(llm_core, "_get_http_client", InitiallyOffline)
    chunks, _ = await run(dict(request(security_admin, "main"), endpoint_url=url, model=model))

    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(client.payloads) == 1 and "data: [DONE]\n\n" in chunks


@pytest.mark.parametrize("variant", ["combined", "split", "invalid_usage", "repeated", "truncated"])
async def test_tool_and_usage_fields_survive_content_cleanup(monkeypatch, security_admin, variant):
    url, model = PROVIDERS["openai"]
    calls = _tool_calls(security_admin)[:1]
    first = _openai_round(calls, reasoning="")
    marker = {"content": "<|im_end|>"}
    if variant == "split":
        first.insert(0, _sse({"choices": [{"delta": marker}]}))
    else:
        frame = json.loads(first[0][6:])
        frame["choices"][0]["delta"].update(marker)
        if variant == "invalid_usage":
            frame["usage"] = {"prompt_tokens": "invalid", "completion_tokens": 1}
        first[0] = _sse(frame)
    if variant == "truncated":
        first[1] = _sse({"choices": [{"delta": {}, "finish_reason": "length"}]})
    answer = _answer_round("openai")
    usage = {"prompt_tokens": 42, "completion_tokens": 15}
    answer.insert(0, _sse({"choices": [{"delta": {"content": "Result. "}}],
                            "usage": {"prompt_tokens": 42, "completion_tokens": 1}}))
    answer[1] = _sse({**json.loads(answer[1][6:]), "usage": usage})
    if variant == "repeated":
        answer.append(_sse({"choices": [], "usage": usage}))
    client = ScriptedClient([first, answer])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read the input file."}])
    chunks, events = await run(options, "main")
    started = [e["tool"] for e in events if e.get("type") == "tool_start"]
    if variant == "truncated":
        assert not started and len(client.payloads) == 1
        return
    assert started == ["read_file"] and len(client.payloads) == 2
    assert any("Both files" in s for s in chunks)
    [metrics] = [e["data"] for e in events if e.get("type") == "metrics"]
    assert (metrics["input_tokens"], metrics["output_tokens"]) == (42, 15)
    assert metrics["usage_missing_rounds"] == 1
