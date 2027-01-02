"""Regression tests for Agent-mode context recovery and tool-schema budget trimming (#7572)."""
import json

import httpx

from src import llm_core
from src.agent_runtime.canonical_provider import owned_provider_round
from src.generation_budget import estimate_tool_schema_tokens
from src.model_context import estimate_tokens


def _make_history(turns: int, chars_per_result: int = 2400) -> list[dict]:
    messages = [
        {"role": "system", "content": "You are a concise coding assistant."},
        {"role": "user", "content": "Inspect the repository and summarize findings."},
    ]
    for i in range(turns):
        call_id = f"call_{i}"
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"cmd": f"cat file_{i}.txt"})},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "name": "bash",
            "content": f"file_{i}: " + ("a" * chars_per_result),
        })
    return messages


def _make_tools(count: int = 20) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": f"Execute domain operation {i} across workspace files and report structured status.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Target path inside the workspace."},
                        "mode": {"type": "string", "description": "Execution mode for this operation."},
                    },
                    "required": ["path"],
                },
            },
        }
        for i in range(count)
    ]


def _sse_done(text: str = "Recovered answer.") -> list[bytes]:
    return [
        f'data: {json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})}\n\n'.encode(),
        b"data: [DONE]\n\n",
    ]


async def test_owned_provider_round_recovers_from_context_overflow_without_fallbacks(monkeypatch):
    """Single-candidate strict agent rounds must retry with trimmed history on context overflow."""
    seen_payloads = []
    tools = _make_tools(20)
    history = _make_history(12, chars_per_result=2600)
    server_limit = 6000

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        seen_payloads.append(payload)
        approx_tokens = len(request.content) // 4
        if approx_tokens > server_limit:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": (
                            f"This model's maximum context length is {server_limit} tokens. "
                            f"However, your messages resulted in {approx_tokens} tokens. "
                            "Please reduce the length of the messages."
                        ),
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"".join(_sse_done("Recovered cleanly.")),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        monkeypatch.setattr(llm_core, "_is_host_dead", lambda _host: False)
        monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _host: None)
        monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)

        chunks = []
        async with owned_provider_round(
            url="http://127.0.0.1:18090/v1",
            model="test-model",
            messages=history,
            tools=tools,
            max_tokens=0,
        ) as task:
            while (payload := await task.next_progress()) is not None:
                chunks.append(payload["chunk"])
            await task.result()

    assert len(seen_payloads) >= 2
    assert len(json.dumps(seen_payloads[-1])) < len(json.dumps(seen_payloads[0]))
    assert estimate_tokens(seen_payloads[-1]["messages"]) < estimate_tokens(seen_payloads[0]["messages"])
    assert not any(c.startswith("event: error") for c in chunks)
    assert any("Recovered cleanly." in c for c in chunks)
    assert chunks[-1] == "data: [DONE]\n\n"


async def test_owned_provider_round_recovers_from_context_overflow_with_fallbacks(monkeypatch):
    """Strict fallback rounds must also recover context overflow on the primary before failing."""
    seen_models = []
    tools = _make_tools(16)
    history = _make_history(10, chars_per_result=2400)
    server_limit = 5500

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        seen_models.append((payload["model"], len(request.content)))
        approx_tokens = len(request.content) // 4
        if approx_tokens > server_limit:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": (
                            f"This model's maximum context length is {server_limit} tokens. "
                            f"However, your messages resulted in {approx_tokens} tokens."
                        ),
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"".join(_sse_done("Primary recovered.")),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        monkeypatch.setattr(llm_core, "_is_host_dead", lambda _host: False)
        monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _host: None)
        monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)

        chunks = []
        async with owned_provider_round(
            url="http://127.0.0.1:18090/v1",
            model="primary-model",
            messages=history,
            tools=tools,
            max_tokens=0,
            fallback_candidates=[("http://127.0.0.1:18091/v1", "backup-model", {})],
            fallback_statuses={502, 503, 504},
        ) as task:
            while (payload := await task.next_progress()) is not None:
                chunks.append(payload["chunk"])
            await task.result()

    assert len(seen_models) >= 2
    assert all(m == "primary-model" for m, _ in seen_models)
    assert seen_models[-1][1] < seen_models[0][1]
    assert not any(c.startswith("event: error") for c in chunks)
    assert any("Primary recovered." in c for c in chunks)


async def test_owned_provider_round_does_not_retry_non_context_errors(monkeypatch):
    """Strict recovery must only retry context overflow, never generic 400 request errors."""
    attempts = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, json={"error": {"message": "Invalid tool schema parameter"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        monkeypatch.setattr(llm_core, "_is_host_dead", lambda _host: False)
        monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _host: None)
        monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)

        chunks = []
        async with owned_provider_round(
            url="http://127.0.0.1:18090/v1",
            model="primary-model",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=0,
        ) as task:
            while (payload := await task.next_progress()) is not None:
                chunks.append(payload["chunk"])
            await task.result()

    assert attempts == 1
    assert any(c.startswith("event: error") for c in chunks)


async def test_owned_provider_round_recovers_when_provider_counts_more_tokens_than_estimator(monkeypatch):
    """When provider tokenizer exceeds local estimate, observed_input_tokens drift is subtracted."""
    seen_counts = []
    tools = _make_tools(8)
    history = _make_history(10, chars_per_result=1200)
    server_limit = 5000

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        seen_counts.append(len(payload["messages"]))
        # Simulate a dense tokenizer (1.8x our rough estimator)
        simulated_tokens = int(
            (estimate_tokens(payload["messages"]) + estimate_tool_schema_tokens(payload.get("tools"))) * 1.8
        )
        if simulated_tokens > server_limit:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": (
                            f"This model's maximum context length is {server_limit} tokens. "
                            f"However, your messages resulted in {simulated_tokens} tokens."
                        ),
                    }
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"".join(_sse_done("Drift recovered.")),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        monkeypatch.setattr(llm_core, "_is_host_dead", lambda _host: False)
        monkeypatch.setattr(llm_core, "_clear_host_dead", lambda _host: None)
        monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)

        chunks = []
        async with owned_provider_round(
            url="http://127.0.0.1:18090/v1",
            model="dense-tokenizer-model",
            messages=history,
            tools=tools,
            max_tokens=0,
        ) as task:
            while (payload := await task.next_progress()) is not None:
                chunks.append(payload["chunk"])
            await task.result()

    assert len(seen_counts) >= 2
    assert seen_counts[-1] < seen_counts[0]
    assert any("Drift recovered." in c for c in chunks)


async def test_sealed_d13_submission_never_retries_context_overflow(monkeypatch):
    """Sealed D13 submissions are bound to exact request bytes and must not retry."""
    calls = 0

    async def fake_stream_llm(*args, **kwargs):
        nonlocal calls
        calls += 1
        yield (
            'event: error\ndata: '
            + json.dumps({
                "error": (
                    "Provider request failed (HTTP 400): This model's maximum context length "
                    "is 4096 tokens. However, your messages resulted in 5000 tokens."
                ),
                "status": 400,
            })
            + "\n\n"
        )

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream_llm)
    sentinel = type("_Sealed", (), {"register": staticmethod(lambda _task: None)})()
    chunks = []
    async with owned_provider_round(
        url="http://127.0.0.1:18090/v1",
        model="sealed-model",
        messages=_make_history(4, chars_per_result=1200),
        max_tokens=0,
        d13_submission=sentinel,
    ) as task:
        while (payload := await task.next_progress()) is not None:
            chunks.append(payload["chunk"])
        await task.result()

    assert calls == 1
    assert any(c.startswith("event: error") for c in chunks)


def test_non_deferred_canonical_budget_reserves_tool_schema_tokens():
    """Proactive non-deferred agent trimming must reserve native tool schema tokens."""
    from src.agent_runtime.canonical_engine import _non_deferred_trim_context_window

    tools = _make_tools(43)
    history = _make_history(12, chars_per_result=1200)
    tool_tokens = estimate_tool_schema_tokens(tools)
    history_tokens = estimate_tokens(history)
    # Context budget fits messages alone (plus 512 reserve), but NOT messages + tool schemas.
    context_budget = history_tokens + 1024
    assert history_tokens + tool_tokens > context_budget

    trim_window = _non_deferred_trim_context_window(
        context_budget=context_budget,
        requested_output=0,
        tools=tools,
        messages=history,
    )
    assert trim_window == max(1, context_budget - tool_tokens)
    assert trim_window < history_tokens
