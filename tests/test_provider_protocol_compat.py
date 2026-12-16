"""Offline protocol invariants, using the real projection and serializers.

Fixtures describe wire shapes, not first-party provider acceptance or model
quality. Strict xfails expose known stream-completion gaps for lab integration.
"""

import copy
import json

import httpx
import pytest

from src import llm_core
from src.context_compactor import trim_for_context
from src.tool_history import (
    flatten_tool_history,
    persistable_native_call,
    project_tool_history,
    supports_native_history,
)


def _call(call_id, name="web_search", arguments='{"query":"Lisbon"}'):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def _exchange(*calls):
    return [
        {"role": "assistant", "content": None, "tool_calls": list(calls)},
        *[{"role": "tool", "tool_call_id": call["id"],
           "content": f"result {index}"} for index, call in enumerate(calls)],
    ]


def _stored(call_id, *, name="web_search", round_num=1):
    return {
        "role": "assistant", "content": "Done.",
        "metadata": {"tool_events": [{
            "tool": name, "command": "Lisbon", "output": "UI result",
            "round": round_num,
            "native_call": {"id": call_id, "name": name,
                            "arguments": '{"query":"Lisbon"}'},
            "native_result": {"content": "model result", "arms_gate": True},
        }]},
    }


def _assert_pairs(messages):
    """Every native batch has distinct IDs and exactly one adjacent result each."""
    index = 0
    while index < len(messages):
        message = messages[index]
        assert message["role"] != "tool", "orphan result"
        calls = message.get("tool_calls") or []
        index += 1
        if not calls:
            continue
        ids = [call["id"] for call in calls]
        assert len(ids) == len(set(ids))
        results = []
        while index < len(messages) and messages[index]["role"] == "tool":
            results.append(messages[index]["tool_call_id"])
            index += 1
        assert len(results) == len(set(results))
        assert set(results) == set(ids)


@pytest.mark.parametrize("ids", [("provider-a",), ("a", "b"), ("call_0", "call_0")])
def test_historical_calls_reach_native_ollama_with_result_names(ids):
    source = []
    for call_id in ids:
        source.extend([{"role": "user", "content": "Search"}, _stored(call_id)])
    original = copy.deepcopy(source)
    messages = llm_core._sanitize_llm_messages(project_tool_history(source))
    _assert_pairs(messages)

    payload = llm_core._build_ollama_payload("fixture", messages, 0, 128)
    results = [message for message in payload["messages"] if message["role"] == "tool"]
    assert [message["tool_name"] for message in results] == ["web_search"] * len(ids)
    assert all(message["content"] == "model result" for message in results)
    calls = [call for message in payload["messages"] for call in message.get("tool_calls", [])]
    assert all(call["function"]["arguments"] == {"query": "Lisbon"} for call in calls)
    assert source == original


def test_ollama_parallel_result_names_follow_ids_and_reset_each_batch():
    messages = _exchange(_call("a", "web_search"), _call("b", "web_fetch", '{"url":"https://example.test"}'))
    messages[1:3] = reversed(messages[1:3])
    messages += [{"role": "user", "content": "Again"}]
    messages += _exchange(_call("a", "read_file", '{"path":"/tmp/x"}'))
    original = copy.deepcopy(messages)

    normalized = llm_core._ollama_normalize_messages(llm_core._sanitize_llm_messages(messages))

    assert [message["tool_name"] for message in normalized if message["role"] == "tool"] == [
        "web_fetch", "web_search", "read_file",
    ]
    assert messages == original


def test_ollama_reasoning_uses_native_thinking_without_mutating_canonical_state():
    messages = _exchange(_call("a"))
    messages[0]["reasoning_content"] = "provider reasoning"
    messages[0]["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": "opaque"}}
    original = copy.deepcopy(messages)
    sanitized = llm_core._sanitize_llm_messages(messages)
    native = llm_core._ollama_normalize_messages(sanitized)

    assert native[0]["thinking"] == "provider reasoning"
    assert "reasoning_content" not in native[0]
    assert "extra_content" not in native[0]["tool_calls"][0]
    assert sanitized[0]["reasoning_content"] == "provider reasoning"
    assert sanitized[0]["tool_calls"][0]["extra_content"] == original[0]["tool_calls"][0]["extra_content"]
    assert messages == original


def test_ollama_does_not_invent_reasoning_or_unmatched_result_names():
    normalized = llm_core._ollama_normalize_messages([
        *_exchange(_call("a")),
        {"role": "user", "content": "boundary"},
        {"role": "tool", "tool_call_id": "a", "content": "orphan"},
    ])
    assert "thinking" not in normalized[0]
    assert "tool_name" not in normalized[-1]


def test_ollama_preserves_existing_native_thinking():
    messages = [{"role": "assistant", "content": "answer", "thinking": "native",
                 "reasoning_content": "canonical"}]
    assert llm_core._ollama_normalize_messages(messages)[0]["thinking"] == "native"


@pytest.mark.parametrize("reverse_results", [False, True])
def test_anthropic_parallel_results_share_one_immediately_following_user_turn(reverse_results):
    messages = _exchange(_call("a"), _call("b"))
    if reverse_results:
        messages[1:] = reversed(messages[1:])
    original = copy.deepcopy(messages)
    payload = llm_core._build_anthropic_payload(
        "fixture", llm_core._sanitize_llm_messages(messages), 0, 128,
    )
    assert [message["role"] for message in payload["messages"]] == ["assistant", "user"]
    uses = payload["messages"][0]["content"]
    results = payload["messages"][1]["content"]
    assert [block["id"] for block in uses] == ["a", "b"]
    assert [block["tool_use_id"] for block in results] == (["b", "a"] if reverse_results else ["a", "b"])
    assert {block["tool_use_id"]: block["content"] for block in results} == {"a": "result 0", "b": "result 1"}
    assert messages == original


def test_anthropic_keeps_distinct_tool_rounds_and_user_text_separate():
    messages = [*_exchange(_call("a")), *_exchange(_call("b")),
                {"role": "user", "content": "Actual user input"}]
    payload = llm_core._build_anthropic_payload("fixture", messages, 0, 128)
    assert [message["role"] for message in payload["messages"]] == [
        "assistant", "user", "assistant", "user", "user",
    ]
    assert payload["messages"][-1]["content"] == "Actual user input"


@pytest.mark.parametrize("content", [None, "Calling tools"])
@pytest.mark.parametrize("unique", [False, True])
def test_sanitizer_rejects_ambiguous_effect_history_without_mutation(content, unique):
    calls = [_call("dup"), _call("dup", "web_fetch")]
    if unique:
        calls.append(_call("unique"))
    messages = _exchange(*calls)
    messages[0]["content"] = content
    original = copy.deepcopy(messages)
    with pytest.raises(ValueError, match="Duplicate native tool-call IDs"):
        llm_core._sanitize_llm_messages(messages)
    assert messages == original


def test_sanitizer_allows_ids_reused_in_separate_live_batches():
    messages = [*_exchange(_call("call_0", "web_search")),
                *_exchange(_call("call_0", "web_fetch"))]
    assert llm_core._sanitize_llm_messages(messages) == messages
    _assert_pairs(messages)


@pytest.mark.parametrize("malformed", [42, "bad", {"id": "a"}, [None, "bad", 42]])
def test_sanitizer_discards_malformed_call_containers_and_orphan_results(malformed):
    messages = [{"role": "assistant", "content": "Keep prose", "tool_calls": malformed},
                {"role": "tool", "tool_call_id": "a", "content": "orphan"}]
    sanitized = llm_core._sanitize_llm_messages(messages)
    assert sanitized == [{"role": "assistant", "content": "Keep prose"}]


def test_sanitizer_keeps_multimodal_content_when_unanswered_calls_are_removed():
    content = [{"type": "text", "text": "Keep this"}]
    messages = [{"role": "assistant", "content": content, "tool_calls": [_call("a")]}]
    assert llm_core._sanitize_llm_messages(messages) == [{"role": "assistant", "content": content}]


def test_missing_opaque_state_is_not_fabricated_by_persistence_or_replay():
    recorded = persistable_native_call({
        "id": "a", "name": "web_search", "arguments": "{}",
        "reasoning_content": "private", "extra_content": {"google": {"thought_signature": "opaque"}},
    })
    assert recorded == {"id": "a", "name": "web_search", "arguments": "{}"}
    source = _stored("a")
    source["metadata"]["tool_events"][0]["native_call"] = recorded
    projected = project_tool_history([source])
    sent = llm_core._sanitize_llm_messages(projected)
    assert "reasoning_content" not in sent[0]
    assert "extra_content" not in sent[0]["tool_calls"][0]
    for model in ("deepseek-reasoner", "gemini-3-pro"):
        assert not supports_native_history(model, textual_tools=False, tool_surface="full")
    fallback = llm_core._sanitize_llm_messages(flatten_tool_history(projected))
    assert not any(message.get("tool_calls") or message["role"] == "tool" for message in fallback)
    assert "model result" in str(fallback)


@pytest.mark.parametrize("url,model", [
    ("https://api.featherless.ai/v1", "deepseek-ai/DeepSeek-V4.1-Flash"),
    ("http://localhost:11434", "deepseek-r1:8b"),
    ("https://third-party.invalid/v1", "custom-gemini-alias"),
])
def test_characterize_model_name_replay_exclusion_independent_of_provider(url, model):
    # Transport detection knows these endpoints. The replay predicate has no
    # endpoint URL input, so it cannot distinguish their metadata contracts.
    assert llm_core._detect_provider(url) in {"featherless", "ollama", "openai"}
    assert not supports_native_history(model, textual_tools=False, tool_surface="full")


def test_compaction_then_projection_and_adjacency_repair_prevent_orphans():
    history = [{"role": "user", "content": "old " * 3000}, _stored("old"),
               {"role": "user", "content": "new"}, _stored("new")]
    compacted = trim_for_context(history, context_length=1024, reserve_tokens=128)
    sent = llm_core._sanitize_llm_messages(project_tool_history(compacted))
    _assert_pairs(sent)
    # A later retry can also cut inside the projected exchange.
    projected = project_tool_history([_stored("a")])
    repaired = llm_core._sanitize_llm_messages(projected[1:])
    _assert_pairs(repaired)
    assert not any(message["role"] == "tool" for message in repaired)


class _Response:
    status_code = 200

    def __init__(self, lines, failure=None):
        self.lines = lines
        self.failure = failure

    async def aiter_lines(self):
        for line in self.lines:
            yield line
        if self.failure:
            raise self.failure

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


async def _stream(monkeypatch, lines, *, url="https://provider.invalid/v1", failure=None, messages=None):
    payloads = []

    class Client:
        def stream(self, method, target, **kwargs):
            payloads.append(kwargs["json"])
            return _Response(lines, failure)

    monkeypatch.setattr(llm_core, "_get_http_client", Client)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *args: False)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *args: None)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args: None)
    chunks = [chunk async for chunk in llm_core.stream_llm(
        url, "fixture", messages or [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}],
    )]
    events = [json.loads(line[6:]) for chunk in chunks for line in chunk.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    return chunks, events, payloads


def _sse(delta):
    return "data: " + json.dumps({"choices": [{"delta": delta}]})


async def test_streamed_opaque_call_state_survives_followup_request(monkeypatch):
    opaque = {"google": {"thought_signature": "opaque+bytes=="}}
    lines = [_sse({"reasoning_content": "reasoning"}), _sse({"tool_calls": [
        {**_call("native-id"), "index": 0, "extra_content": opaque},
    ]}), "data: [DONE]"]
    _, events, _ = await _stream(monkeypatch, lines)
    call = next(event["calls"][0] for event in events if event.get("type") == "tool_calls")
    assert call["id"] == "native-id"
    assert call["extra_content"] == opaque
    reasoning = "".join(event["delta"] for event in events if event.get("thinking"))
    messages = _exchange({"id": call["id"], "type": "function",
                          "function": {"name": call["name"], "arguments": call["arguments"]},
                          "extra_content": call["extra_content"]})
    messages[0]["reasoning_content"] = reasoning
    _, _, payloads = await _stream(monkeypatch, ["data: [DONE]"], messages=messages)
    sent = payloads[0]["messages"][0]
    assert sent["reasoning_content"] == "reasoning"
    assert sent["tool_calls"][0]["extra_content"] == opaque


async def test_native_ollama_stream_generates_distinct_route_ids_and_preserves_thinking(monkeypatch):
    lines = [json.dumps({"message": {
        "thinking": "native reasoning", "content": "", "tool_calls": [
            {"function": {"name": "web_search", "arguments": {"query": "Lisbon"}}},
            {"function": {"name": "web_search", "arguments": {"query": "Porto"}}},
        ]}, "done": True})]
    _, events, _ = await _stream(monkeypatch, lines, url="http://localhost:11434")
    calls = next(event["calls"] for event in events if event.get("type") == "tool_calls")
    _, later, _ = await _stream(monkeypatch, lines, url="http://localhost:11434")
    second = next(event["calls"] for event in later if event.get("type") == "tool_calls")
    ids = [call["id"] for call in calls + second]
    assert all(ids) and len(set(ids)) == 4
    for group in (calls, second):
        assert [identity["id"].rsplit("_", 1)[1] for identity in group] == ["0", "1"]
    assert [json.loads(call["arguments"]) for call in calls] == [{"query": "Lisbon"}, {"query": "Porto"}]
    assert any(event.get("delta") == "native reasoning" and event.get("thinking") for event in events)


async def test_anthropic_stream_preserves_provider_identity_and_fragmented_arguments(monkeypatch):
    frames = [
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_native", "name": "web_search", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"query":'}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '"Lisbon"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    _, events, _ = await _stream(monkeypatch, ["data: " + json.dumps(frame) for frame in frames],
                                  url="https://api.anthropic.com/v1")
    calls = next(event["calls"] for event in events if event.get("type") == "tool_calls")
    assert calls == [{"id": "toolu_native", "name": "web_search", "arguments": '{"query":"Lisbon"}'}]


async def test_interrupted_stream_does_not_emit_accumulated_native_calls(monkeypatch):
    lines = [_sse({"tool_calls": [{**_call("a", arguments='{'), "index": 0}]})]
    chunks, events, _ = await _stream(monkeypatch, lines, failure=httpx.ReadTimeout("interrupted"))
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert not any(event.get("type") == "tool_calls" for event in events)
    assert "data: [DONE]\n\n" not in chunks


async def test_malformed_stream_frame_does_not_corrupt_later_valid_call(monkeypatch):
    lines = ['data: {"choices":42}', _sse({"tool_calls": [{**_call("a"), "index": 0}]}), "data: [DONE]"]
    _, events, _ = await _stream(monkeypatch, lines)
    calls = [event["calls"] for event in events if event.get("type") == "tool_calls"]
    assert len(calls) == 1
    assert calls[0][0]["id"] == "a"
    assert calls[0][0]["arguments"] == '{"query":"Lisbon"}'


async def test_unterminated_openai_stream_must_report_incomplete_call(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [
        _sse({"tool_calls": [{**_call("a", arguments='{'), "index": 0}]}),
    ])
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert not any(event.get("type") == "tool_calls" for event in events)


async def test_unterminated_anthropic_stream_must_report_incomplete_call(monkeypatch):
    lines = ["data: " + json.dumps({"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "tool_use", "id": "a", "name": "web_search", "input": {}}})]
    chunks, _, _ = await _stream(monkeypatch, lines, url="https://api.anthropic.com/v1")
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert "data: [DONE]\n\n" not in chunks


@pytest.mark.parametrize("url,reply", [
    ("https://provider.invalid/v1", {"choices": [{"message": {"content": "answer", "tool_calls": [_call("a")]}}]}),
    ("http://localhost:11434", {"message": {"content": "answer", "tool_calls": [_call("a")]}}),
    ("https://api.anthropic.com/v1", {"content": [{"type": "text", "text": "answer"},
                                                 {"type": "tool_use", "id": "a", "name": "web_search", "input": {}}]}),
])
def test_nonstream_convenience_api_returns_text_without_claiming_native_dispatch(monkeypatch, url, reply):
    def post(target, headers, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", target), json=reply)

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", post)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args: None)
    llm_core._response_cache.clear()
    assert llm_core.llm_call(url, "fixture", [{"role": "user", "content": "hi"}]) == "answer"


def test_malformed_nonstream_response_raises_schema_error(monkeypatch):
    def post(target, headers, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", target), json={"choices": []})

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", post)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args: None)
    llm_core._response_cache.clear()
    with pytest.raises(llm_core.HTTPException, match="Unexpected schema") as error:
        llm_core.llm_call("https://provider.invalid/v1", "fixture", [{"role": "user", "content": "malformed"}])
    assert error.value.status_code == 502


@pytest.mark.parametrize('arguments', ['{', '{"query":', '{"query":"Lisbon"}'])
@pytest.mark.parametrize('terminal', ['', 'done', 'finish'])
async def test_openai_eof_confirmation_and_argument_integrity(monkeypatch, arguments, terminal):
    lines = [_sse({'tool_calls': [{**_call('a', arguments=arguments), 'index': 0},
                                  {**_call('b'), 'index': 1}]})]
    if terminal == 'done':
        lines.append('data: [DONE]')
    if terminal == 'finish':
        lines.append('data: ' + json.dumps({'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]}))
    chunks, events, _ = await _stream(monkeypatch, lines)
    valid = terminal != '' and arguments.endswith('}')
    assert any(e.get('type') == 'tool_calls' for e in events) == valid
    assert any(c.startswith('event: error') for c in chunks) != valid
    assert ('data: [DONE]\n\n' in chunks) == valid


@pytest.mark.parametrize('stopped', [False, True])
@pytest.mark.parametrize('arguments', ['{', '{"query":"Lisbon"}'])
async def test_anthropic_eof_confirmation_and_argument_integrity(monkeypatch, stopped, arguments):
    frames = [
        {'type': 'content_block_start', 'index': 0,
         'content_block': {'type': 'tool_use', 'id': 'a', 'name': 'web_search', 'input': {}}},
        {'type': 'content_block_delta', 'index': 0,
         'delta': {'type': 'input_json_delta', 'partial_json': arguments}},
    ]
    if stopped:
        frames += [{'type': 'content_block_stop', 'index': 0},
                   {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}},
                   {'type': 'message_stop'}]
    chunks, events, _ = await _stream(monkeypatch, ['data: ' + json.dumps(f) for f in frames],
                                     url='https://api.anthropic.com/v1')
    valid = stopped and arguments.endswith('}')
    assert any(e.get('type') == 'tool_calls' for e in events) == valid
    assert any(c.startswith('event: error') for c in chunks) != valid


async def test_openai_text_only_eof_remains_supported(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [_sse({'content': 'answer'})])
    assert any(e.get('delta') == 'answer' for e in events)
    assert 'data: [DONE]\n\n' in chunks


async def test_duplicate_live_ids_fail_before_dispatch(monkeypatch):
    chunks, events, _ = await _stream(monkeypatch, [
        _sse({"tool_calls": [{**_call("dup"), "index": 0},
                              {**_call("dup", "web_fetch"), "index": 1}]}),
        "data: [DONE]",
    ])
    assert any(c.startswith("event: error") for c in chunks)
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" not in chunks


async def test_ambiguous_followup_fails_before_provider_request(monkeypatch):
    chunks, events, payloads = await _stream(monkeypatch, ["data: [DONE]"],
                                            messages=_exchange(_call("dup"), _call("dup")))
    assert payloads == []
    assert any(c.startswith("event: error") for c in chunks)
    assert not any(e.get("type") == "tool_calls" for e in events)
    assert "data: [DONE]\n\n" not in chunks


@pytest.mark.parametrize('committed', [False, True])
@pytest.mark.parametrize('timeout', [False, True])
async def test_eof_and_timeout_fallback_never_duplicate_committed_output(monkeypatch, committed, timeout):
    lines = [_sse({'content': 'committed'})] if committed else []
    lines += [_sse({'tool_calls': [{**_call('a', arguments='{'), 'index': 0}]})]
    primary, _, _ = await _stream(monkeypatch, lines,
                                  failure=httpx.ReadTimeout('interrupted') if timeout else None)
    attempted = []

    async def stream(url, model, messages, **kwargs):
        attempted.append(model)
        for chunk in (primary if model == 'primary' else
                      ['data: {"delta":"fallback answer"}\n\n', 'data: [DONE]\n\n']):
            yield chunk

    monkeypatch.setattr(llm_core, 'stream_llm', stream)
    chunks = [c async for c in llm_core.stream_llm_with_fallback(
        [('https://primary.invalid/v1', 'primary', {}),
         ('https://secondary.invalid/v1', 'secondary', {})],
        [{'role': 'user', 'content': 'hi'}], fallback_statuses={502, 504})]
    assert attempted == (['primary', 'secondary'] if timeout and not committed else ['primary'])
    assert sum('committed' in c for c in chunks) == int(committed)
    assert not any('"type": "tool_calls"' in c for c in chunks)


@pytest.mark.parametrize('provider', ['anthropic', 'ollama'])
async def test_duplicate_live_ids_rejected_by_other_native_adapters(monkeypatch, provider):
    if provider == 'ollama':
        url = 'http://localhost:11434'
        lines = [json.dumps({'message': {'tool_calls': [_call('dup'), _call('dup')]}, 'done': True})]
    else:
        url = 'https://api.anthropic.com/v1'
        frames = []
        for index in range(2):
            frames += [
                {'type': 'content_block_start', 'index': index,
                 'content_block': {'type': 'tool_use', 'id': 'dup', 'name': 'web_search', 'input': {}}},
                {'type': 'content_block_stop', 'index': index},
            ]
        frames += [{'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}},
                   {'type': 'message_stop'}]
        lines = ['data: ' + json.dumps(f) for f in frames]
    chunks, events, _ = await _stream(monkeypatch, lines, url=url)
    assert any(c.startswith('event: error') for c in chunks)
    assert not any(e.get('type') == 'tool_calls' for e in events)
    assert 'data: [DONE]\n\n' not in chunks

async def test_ollama_replay_and_partial_batch_are_not_renumbered(monkeypatch):
    url = "http://localhost:11434"
    one = {"id": "given", "function": {"name": "web_search", "arguments": {"query": "test"}}}
    for batch, done in [([one, one], True), ([one], False)]:
        chunks, events, _ = await _stream(monkeypatch, [
            json.dumps({"message": {"tool_calls": batch}, "done": done})], url=url)
        assert not any(event.get("type") == "tool_calls" for event in events)
        assert any("event: error" in chunk for chunk in chunks)
    for _ in range(2):
        _, events, _ = await _stream(monkeypatch, [
            json.dumps({"message": {"tool_calls": [one]}, "done": True})], url=url)
        assert next(e["calls"][0]["id"] for e in events if e.get("type") == "tool_calls") == "given"
