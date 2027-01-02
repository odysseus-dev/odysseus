"""Ajax preview honors ODYSSEUS_FIRST_TOKEN_TIMEOUT and fails cleanly on timeouts."""
import asyncio
import json

import httpx
import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


@pytest.mark.parametrize("raw, native, expected_read, expected_write, expected_pool", [
    (None, False, 90.0, 90.0, 90.0),
    (None, True, 600.0, 600.0, 600.0),
    ("", False, 90.0, 90.0, 90.0),
    ("   ", True, 600.0, 600.0, 600.0),
    ("0", False, None, 30.0, 10.0),
    ("-5", False, None, 30.0, 10.0),
    ("240", False, 240.0, 240.0, 240.0),
    ("0.05", True, 0.05, 0.05, 0.05),
    ("abc", False, 90.0, 90.0, 90.0),
    ("nan", False, 90.0, 90.0, 90.0),
    ("inf", True, 600.0, 600.0, 600.0),
])
def test_preview_http_timeout_respects_first_token_env(
    monkeypatch, raw, native, expected_read, expected_write, expected_pool,
):
    if raw is None:
        monkeypatch.delenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", raw)

    timeout = preview.preview_http_timeout(native_workspace_enabled=native)
    assert timeout.connect == 10.0
    assert timeout.read == expected_read
    assert timeout.write == expected_write
    assert timeout.pool == expected_pool


async def _run_preview(endpoint_url):
    contract = resolve_turn_contract(capabilities=set(), schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
    return [
        chunk
        async for chunk in preview.stream_preview(
            endpoint_url=endpoint_url,
            model="Ajax",
            headers={},
            turn_contract=contract,
            messages=[{"role": "user", "content": "who are you"}],
            session_id=None,
            owner="tester",
            disabled_tools=set(),
            tool_policy=None,
            max_rounds=2,
            context_resolution=ContextResolution(
                32768,
                ContextEvidence.OPERATOR_DECLARED,
                "test",
                endpoint_url=endpoint_url,
                model="Ajax",
            ),
        )
    ]


@pytest.mark.parametrize("env_value, expect_timeout", [
    ("0.08", True),
    ("0", False),
])
def test_stream_preview_against_delayed_local_server(monkeypatch, env_value, expect_timeout):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", env_value)

    async def scenario():
        requests = 0

        async def handle(reader, writer):
            nonlocal requests
            requests += 1
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.decode("latin1").split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1].strip())
                if length:
                    await reader.readexactly(length)
                await asyncio.sleep(0.25)
                payload = (
                    "data: "
                    + json.dumps({
                        "choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}],
                    })
                    + "\n\ndata: [DONE]\n\n"
                ).encode("utf-8")
                response = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n"
                    b"Connection: close\r\n\r\n"
                    + payload
                )
                writer.write(response)
                await writer.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
        try:
            chunks = await _run_preview(endpoint)
        finally:
            server.close()
            await server.wait_closed()
        return requests, endpoint, chunks

    requests, endpoint, chunks = asyncio.run(scenario())
    assert requests == 1

    errors = [
        json.loads(chunk.split("data: ", 1)[1])
        for chunk in chunks
        if chunk.startswith("event: error")
    ]
    if expect_timeout:
        assert len(errors) == 1
        assert errors[0]["status"] == 504
        assert errors[0]["error_category"] == "provider_timeout"
        assert "did not reply in time" in errors[0]["error"]
        assert endpoint not in errors[0]["error"]
    else:
        assert errors == []
        joined = "".join(chunks)
        assert "hello" in joined
        assert "data: [DONE]\n\n" in joined


def test_preview_model_response_still_retries_pre_header_disconnect():
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.RemoteProtocolError("server disconnected")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with preview.preview_model_response(
                client,
                "http://model.invalid/v1/chat/completions",
                {},
                {"model": "Ajax", "max_tokens": 128, "messages": [{"role": "user", "content": "hi"}]},
                {},
            ) as response:
                return response.status_code

    assert asyncio.run(run()) == 200
    assert attempts == 2
