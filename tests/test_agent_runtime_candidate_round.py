"""Unit tests and regression qualification for CandidateRound stream observation.

Validates normal text/reasoning accumulation, strict native tool batch
release boundaries, rejection of repeated terminal events, rejection of
out-of-order post-termination events, usage accumulation across boundaries, and
rejection of malformed frames.
"""
import json
import pytest

from src.agent_runtime.canonical_provider import CandidateRound


def _sse(payload):
    return "data: " + json.dumps(payload) + "\n\n"


def test_normal_text_accumulation_and_completion():
    round_state = CandidateRound()
    assert round_state.text == ""
    assert round_state.done is False

    forwarded = round_state.observe(_sse({"delta": "Hello, "}))
    assert forwarded == [_sse({"delta": "Hello, "})]
    assert round_state.text == "Hello, "
    assert round_state.done is False

    forwarded = round_state.observe(_sse({"delta": "world!"}))
    assert forwarded == [_sse({"delta": "world!"})]
    assert round_state.text == "Hello, world!"
    assert round_state.done is False

    forwarded = round_state.observe("data: [DONE]\n\n")
    assert forwarded == []
    assert round_state.done is True
    assert round_state.text == "Hello, world!"


def test_reasoning_accumulation_boolean_and_string():
    round_state = CandidateRound()

    # Boolean thinking delta
    forwarded = round_state.observe(_sse({"delta": "Let me plan.", "thinking": True}))
    assert forwarded == [_sse({"delta": "Let me plan.", "thinking": True})]
    assert round_state.reasoning == "Let me plan."
    assert round_state.text == ""

    # String thinking delta (compatibility with string thinking annotations)
    forwarded = round_state.observe(_sse({"delta": "", "thinking": " Step 1."}))
    assert round_state.reasoning == "Let me plan. Step 1."
    assert round_state.text == ""

    # Normal content delta alongside reasoning
    forwarded = round_state.observe(_sse({"delta": "The answer is 42."}))
    assert forwarded == [_sse({"delta": "The answer is 42."})]
    assert round_state.text == "The answer is 42."
    assert round_state.reasoning == "Let me plan. Step 1."


def test_native_tool_batch_release_single():
    round_state = CandidateRound()
    calls = [
        {"id": "call-1", "name": "read_file", "arguments": '{"path": "a.txt"}'},
        {"id": "call-2", "name": "read_file", "arguments": '{"path": "b.txt"}'},
    ]

    forwarded = round_state.observe(_sse({"type": "tool_calls", "calls": calls}))
    assert forwarded == []
    assert round_state.native_seen is True
    assert round_state.calls == calls
    assert round_state.done is False


def test_duplicate_native_tool_batch_rejected():
    round_state = CandidateRound()
    calls = [{"id": "call-1", "name": "read_file", "arguments": '{"path": "a.txt"}'}]
    round_state.observe(_sse({"type": "tool_calls", "calls": calls}))

    with pytest.raises(ValueError, match="Invalid native tool batch release"):
        round_state.observe(_sse({"type": "tool_calls", "calls": calls}))


def test_native_tool_batch_after_done_rejected():
    round_state = CandidateRound()
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    calls = [{"id": "call-1", "name": "read_file", "arguments": '{"path": "a.txt"}'}]
    with pytest.raises(ValueError, match="Invalid native tool batch release"):
        round_state.observe(_sse({"type": "tool_calls", "calls": calls}))


def test_native_tool_batch_non_list_rejected():
    round_state = CandidateRound()
    with pytest.raises(ValueError, match="Invalid native tool batch release"):
        round_state.observe(_sse({"type": "tool_calls", "calls": "not-a-list"}))


def test_content_after_done_rejected():
    round_state = CandidateRound()
    round_state.observe(_sse({"delta": "All done."}))
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    with pytest.raises(ValueError, match="Provider content after round termination"):
        round_state.observe(_sse({"delta": "Extra text."}))


def test_duplicate_completion_done_rejected():
    round_state = CandidateRound()
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    with pytest.raises(ValueError, match="Duplicate completion event"):
        round_state.observe("data: [DONE]\n\n")

    with pytest.raises(ValueError, match="Duplicate completion event"):
        round_state.observe("data: [DONE]")


def test_error_event_after_done_rejected():
    round_state = CandidateRound()
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    with pytest.raises(ValueError, match="Provider error after round termination"):
        round_state.observe("event: error\ndata: {\"error\": \"late error\", \"status\": 500}\n\n")


def test_error_payload_after_done_rejected():
    round_state = CandidateRound()
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    with pytest.raises(ValueError, match="Provider error after round termination"):
        round_state.observe(_sse({"error": "trailing error"}))


def test_model_actual_and_response_ref_after_done_rejected():
    round_state = CandidateRound()
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    with pytest.raises(ValueError, match="Provider event after round termination"):
        round_state.observe(_sse({"type": "model_actual", "model": "other-model"}))

    with pytest.raises(ValueError, match="Provider event after round termination"):
        round_state.observe(_sse({"type": "model_response_ref", "response_id": "resp-123"}))


def test_usage_accepted_before_and_after_done():
    round_state = CandidateRound()
    round_state.observe(_sse({"delta": "Processing."}))

    # Usage before DONE
    u1 = {"type": "usage", "data": {"input_tokens": 100, "output_tokens": 20, "model": "gpt-4o"}}
    round_state.observe(_sse(u1))
    assert len(round_state.usage) == 1
    assert round_state.usage[0]["data"]["input_tokens"] == 100
    assert round_state.actual_model == "gpt-4o"

    # DONE boundary
    round_state.observe("data: [DONE]\n\n")
    assert round_state.done is True

    # Usage arriving after DONE is explicitly permitted
    u2 = {"type": "usage", "data": {"input_tokens": 0, "output_tokens": 5, "cost_usd": 0.001}}
    round_state.observe(_sse(u2))
    assert len(round_state.usage) == 2
    assert round_state.usage[1]["data"]["cost_usd"] == 0.001


def test_malformed_provider_events_rejected():
    round_state = CandidateRound()

    # Invalid JSON on data line
    with pytest.raises(ValueError, match="Malformed provider event"):
        round_state.observe("data: {unparseable json\n\n")

    # Non-object payload
    with pytest.raises(ValueError, match="Malformed provider event"):
        round_state.observe("data: [1, 2, 3]\n\n")

    with pytest.raises(ValueError, match="Malformed provider event"):
        round_state.observe("data: \"just a string\"\n\n")


def test_error_event_and_payload_before_done_captured():
    # Error event chunk
    round_state = CandidateRound()
    err_chunk = "event: error\ndata: {\"error\": \"upstream failed\", \"status\": 503}\n\n"
    forwarded = round_state.observe(err_chunk)
    assert forwarded == []
    assert json.loads(round_state.error.partition('data: ')[2]) == {
        'error': 'Provider request failed (HTTP 503).', 'status': 503,
    }
    assert round_state.done is False

    # Error payload chunk
    round_state2 = CandidateRound()
    forwarded2 = round_state2.observe(_sse({"error": "inline error"}))
    assert forwarded2 == []
    assert round_state2.error is not None
    assert "event: error" in round_state2.error
    assert json.loads(round_state2.error.partition('data: ')[2]) == {
        'error': 'Provider request failed.', 'status': None,
    }
    assert round_state2.done is False


def test_model_actual_and_response_ref_forwarded_before_done():
    round_state = CandidateRound()
    chunk_actual = _sse({"type": "model_actual", "model": "deepseek-v3"})
    forwarded = round_state.observe(chunk_actual)
    assert forwarded == [chunk_actual]
    assert round_state.actual_model == "deepseek-v3"

    chunk_ref = _sse({"type": "model_response_ref", "response_id": "ref-456"})
    forwarded_ref = round_state.observe(chunk_ref)
    assert forwarded_ref == [_sse({"type": "model_response_ref", "response_id": "ref-456", "round": 1})]


async def test_primary_error_plus_secondary_invalid_batch_retains_both_diagnostics(monkeypatch, tmp_path):
    from src import llm_core
    from src.agent_runtime.canonical_provider import CANDIDATE_ROUND_FRAMING_ERRORS
    from tests.approval_security_helpers import security_admin
    from tests.test_canonical_execution_candidate import DONE, event, request, run

    workspace = security_admin.__wrapped__(tmp_path, monkeypatch)
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    assert "Invalid native tool batch release" in CANDIDATE_ROUND_FRAMING_ERRORS

    async def provider(**kwargs):
        yield "event: error\ndata: " + json.dumps({
            "error": "Upstream rate limit", "status": 429, "fallback_eligible": True,
        }) + "\n\n"
        yield DONE
        yield event({"type": "tool_calls", "calls": []})

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    opts = request(workspace, "main")
    opts.update(max_rounds=1, messages=[{"role": "user", "content": "Say hi."}])
    chunks, events = await run(opts, "main")

    err_payloads = [json.loads(c.split("data: ", 1)[1]) for c in chunks if c.startswith("event: error")]
    assert len(err_payloads) == 1
    assert err_payloads[0]["status"] == 429
    assert err_payloads[0]["fallback_eligible"] is True
    assert err_payloads[0]["error"] == "Provider request failed (HTTP 429)."
    assert not any(e.get("type") == "tool_start" for e in events)
    assert DONE not in chunks
    terminal = [e["data"] for e in events if e.get("type") == "agent_terminal"]
    assert len(terminal) == 1
    assert terminal[0]["provider_cleanup_failures"] == ["provider_framing_error"]


async def test_primary_503_plus_malformed_trailer_retains_both_diagnostics(monkeypatch, tmp_path):
    from src import llm_core
    from tests.approval_security_helpers import security_admin
    from tests.test_canonical_execution_candidate import DONE, request, run

    workspace = security_admin.__wrapped__(tmp_path, monkeypatch)
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")

    async def provider(**kwargs):
        yield "event: error\ndata: " + json.dumps({
            "error": "Service unavailable", "status": 503, "fallback_eligible": False,
        }) + "\n\n"
        yield DONE
        yield "data: {invalid"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    opts = request(workspace, "main")
    opts.update(max_rounds=1, messages=[{"role": "user", "content": "Say hi."}])
    chunks, events = await run(opts, "main")

    err_payloads = [json.loads(c.split("data: ", 1)[1]) for c in chunks if c.startswith("event: error")]
    assert len(err_payloads) == 1
    assert err_payloads[0]["status"] == 503
    assert err_payloads[0]["fallback_eligible"] is False
    assert DONE not in chunks
    terminal = [e["data"] for e in events if e.get("type") == "agent_terminal"]
    assert len(terminal) == 1
    assert terminal[0]["provider_cleanup_failures"] == ["provider_framing_error"]


@pytest.mark.parametrize("reasoning, shown", [
    ("I could write <tool_call> here", ["I could write ", "</think>", "The answer."]),
    ("Is 1 <", ["Is 1 ", "<", "</think>", "The answer."]),
    ("Plain reasoning", ["Plain reasoning", "</think>", "The answer."]),
])
def test_a_call_begun_in_the_reasoning_does_not_hide_the_answer(reasoning, shown):
    round_state = CandidateRound()
    forwarded = [chunk for delta in (reasoning, "</think>", "The answer.")
                 for chunk in round_state.observe(_sse({"delta": delta}), hide_text_calls=True)]
    forwarded += round_state.observe("data: [DONE]\n\n", hide_text_calls=True)

    assert [json.loads(chunk[6:])["delta"] for chunk in forwarded] == shown
    assert (round_state.text, round_state.reasoning) == ("The answer.", reasoning)


def test_a_call_after_the_reasoning_stays_hidden():
    round_state = CandidateRound()
    deltas = ("Use <tool_call>", "</think>", "Wait. <tool_call>{}</tool_call> Done.")
    forwarded = [chunk for delta in deltas for chunk in round_state.observe(_sse({"delta": delta}), hide_text_calls=True)]
    assert "".join(json.loads(chunk[6:])["delta"] for chunk in forwarded) == "Use </think>Wait.  Done."
