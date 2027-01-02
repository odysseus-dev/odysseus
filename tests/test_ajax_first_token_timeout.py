"""Ajax preview scopes ODYSSEUS_FIRST_TOKEN_TIMEOUT to local pre-event waits and refines 504 errors."""
import asyncio
import json

import httpx
import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.first_prompt_warm_up import warming_up
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

LOCAL_URL = "http://127.0.0.1:8080/v1/chat/completions"
REMOTE_URL = "https://api.openai.com/v1/chat/completions"


def _set_env(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", raw)


@pytest.mark.parametrize("raw", [None, "", "   ", "0", "-5", "60", "450", "abc", "nan", "inf"])
@pytest.mark.parametrize("endpoint_url, is_local", [
    (LOCAL_URL, True),
    (REMOTE_URL, False),
    (None, False),
])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("is_warm_up", [False, True])
def test_preview_http_timeout_keeps_write_pool_native_remote_and_warmup_independent(
    monkeypatch, raw, endpoint_url, is_local, native, is_warm_up,
):
    _set_env(monkeypatch, raw)
    timeout = preview.preview_http_timeout(
        native_workspace_enabled=native,
        endpoint_url=endpoint_url,
        is_warm_up=is_warm_up,
    )
    base = 600.0 if native else 90.0
    assert timeout.connect == 10.0
    assert timeout.write == base
    assert timeout.pool == base
    assert timeout.read is not None

    if not is_local:
        assert timeout.read == base
    elif native:
        assert timeout.read == 600.0
    elif is_warm_up:
        assert timeout.read == 300.0
    elif raw == "450":
        assert timeout.read == 450.0
    else:
        assert timeout.read == 300.0


@pytest.mark.parametrize("raw, endpoint_url, native, is_warm_up, expected", [
    (None, LOCAL_URL, False, False, None),
    ("", LOCAL_URL, False, False, None),
    ("0", LOCAL_URL, False, False, None),
    ("-5", LOCAL_URL, False, False, None),
    ("abc", LOCAL_URL, False, False, None),
    ("nan", LOCAL_URL, False, False, None),
    ("inf", LOCAL_URL, False, False, None),
    ("60", LOCAL_URL, False, False, 60.0),
    ("0.08", LOCAL_URL, False, False, 0.08),
    ("60", LOCAL_URL, True, False, None),
    ("60", LOCAL_URL, False, True, None),
    ("60", REMOTE_URL, False, False, None),
    ("60", None, False, False, None),
])
def test_preview_first_token_timeout_scopes_to_local_interactive_turns(
    monkeypatch, raw, endpoint_url, native, is_warm_up, expected,
):
    _set_env(monkeypatch, raw)
    result = preview.preview_first_token_timeout(
        endpoint_url=endpoint_url,
        native_workspace_enabled=native,
        is_warm_up=is_warm_up,
    )
    assert result == expected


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


def _extract_errors(chunks):
    return [
        json.loads(chunk.split("data: ", 1)[1])
        for chunk in chunks
        if chunk.startswith("event: error")
    ]


async def _run_against_server(handle):
    requests = 0

    async def wrapped(reader, writer):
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
            await handle(writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(wrapped, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
    try:
        chunks = await _run_preview(endpoint)
    finally:
        server.close()
        await server.wait_closed()
    return requests, endpoint, chunks


def _sse_chunk(content, finish_reason=None):
    delta = {"content": content} if content else {}
    return (
        "data: "
        + json.dumps({"choices": [{"delta": delta, "finish_reason": finish_reason}]})
        + "\n\n"
    ).encode("utf-8")


@pytest.mark.parametrize("env_value, expect_timeout", [
    ("0.08", True),
    ("0", False),
])
def test_stream_preview_against_delayed_local_server(monkeypatch, env_value, expect_timeout):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", env_value)

    async def handle(writer):
        await asyncio.sleep(0.25)
        payload = _sse_chunk("hello", "stop") + b"data: [DONE]\n\n"
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n"
            b"Connection: close\r\n\r\n"
            + payload
        )
        await writer.drain()

    requests, endpoint, chunks = asyncio.run(_run_against_server(handle))
    assert requests == 1

    errors = _extract_errors(chunks)
    if expect_timeout:
        assert len(errors) == 1
        assert errors[0]["status"] == 504
        assert errors[0]["error_category"] == "provider_timeout"
        assert "did not reply in time" in errors[0]["error"]
        assert "ODYSSEUS_FIRST_TOKEN_TIMEOUT (0 turns the limit off)" in errors[0]["error"]
        assert endpoint not in errors[0]["error"]
    else:
        assert errors == []
        joined = "".join(chunks)
        assert "hello" in joined
        assert "data: [DONE]\n\n" in joined


def test_stream_preview_delayed_first_sse_event_times_out(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0.08")

    async def handle(writer):
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
        )
        await writer.drain()
        await asyncio.sleep(0.25)
        writer.write(_sse_chunk("late", "stop") + b"data: [DONE]\n\n")
        await writer.drain()

    requests, _, chunks = asyncio.run(_run_against_server(handle))
    assert requests == 1
    errors = _extract_errors(chunks)
    assert len(errors) == 1
    assert errors[0]["status"] == 504
    assert errors[0]["error_category"] == "provider_timeout"
    assert "did not reply in time" in errors[0]["error"]


def test_stream_preview_allows_mid_stream_pause_after_first_event(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0.08")

    async def handle(writer):
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
            + _sse_chunk("hel")
        )
        await writer.drain()
        await asyncio.sleep(0.25)
        writer.write(_sse_chunk("lo", "stop") + b"data: [DONE]\n\n")
        await writer.drain()

    requests, _, chunks = asyncio.run(_run_against_server(handle))
    assert requests == 1
    assert _extract_errors(chunks) == []
    joined = "".join(chunks)
    assert "hel" in joined
    assert "lo" in joined
    assert "data: [DONE]\n\n" in joined


def test_stream_preview_warm_up_keeps_finite_read_timeout_when_env_zero(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0")
    captured_timeouts = []
    real_async_client = httpx.AsyncClient

    class SpyAsyncClient:
        def __init__(self, *args, **kwargs):
            captured_timeouts.append(kwargs.get("timeout"))
            self._inner = real_async_client(
                *args,
                timeout=kwargs.get("timeout"),
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, content=b"data: [DONE]\n\n")
                ),
            )

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            return await self._inner.__aexit__(exc_type, exc, tb)

    monkeypatch.setattr(preview.httpx, "AsyncClient", SpyAsyncClient)

    async def run():
        token = warming_up.set(True)
        try:
            return await _run_preview(LOCAL_URL)
        finally:
            warming_up.reset(token)

    chunks = asyncio.run(run())
    assert _extract_errors(chunks) == []
    assert len(captured_timeouts) == 1
    timeout = captured_timeouts[0]
    assert timeout.connect == 10.0
    assert timeout.read == 300.0
    assert timeout.write == 90.0
    assert timeout.pool == 90.0


@pytest.mark.parametrize("exc, env_value, endpoint_url, native, expected_in, expected_out", [
    (httpx.ConnectTimeout("connect"), "0", LOCAL_URL, False, "Could not connect", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.ConnectTimeout("connect"), "60", LOCAL_URL, False, "Could not connect", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.WriteTimeout("write"), "60", LOCAL_URL, False, "Timed out sending", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.PoolTimeout("pool"), "0", LOCAL_URL, False, "Too many concurrent requests", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.ReadTimeout("read"), None, LOCAL_URL, False, "set a higher ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0 turns the limit off"),
    (httpx.ReadTimeout("read"), "60", LOCAL_URL, False, "ODYSSEUS_FIRST_TOKEN_TIMEOUT (0 turns the limit off)", None),
    (httpx.ReadTimeout("read"), "0", LOCAL_URL, False, "did not reply in time", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.ReadTimeout("read"), "-5", LOCAL_URL, False, "did not reply in time", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.ReadTimeout("read"), "60", REMOTE_URL, False, "did not reply in time", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.ReadTimeout("read"), "60", LOCAL_URL, True, "did not reply in time", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
    (httpx.TimeoutException("generic"), "60", LOCAL_URL, False, "timed out", "ODYSSEUS_FIRST_TOKEN_TIMEOUT"),
])
def test_preview_timeout_error_detail_branches_by_exception_and_env(
    monkeypatch, exc, env_value, endpoint_url, native, expected_in, expected_out,
):
    _set_env(monkeypatch, env_value)
    detail = preview.preview_timeout_error_detail(
        exc,
        endpoint_url=endpoint_url,
        native_workspace_enabled=native,
    )
    assert expected_in in detail
    if expected_out is not None:
        assert expected_out not in detail


def test_stream_preview_connect_timeout_with_zero_env_omits_first_token_hint(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0")

    async def failing_model(*args, **kwargs):
        raise httpx.ConnectTimeout("connect failed")
        yield  # pragma: no cover

    from contextlib import asynccontextmanager
    monkeypatch.setattr(preview, "preview_model_response", asynccontextmanager(failing_model))

    chunks = asyncio.run(_run_preview(LOCAL_URL))
    errors = _extract_errors(chunks)
    assert len(errors) == 1
    assert errors[0]["status"] == 504
    assert errors[0]["error_category"] == "provider_timeout"
    assert "Could not connect" in errors[0]["error"]
    assert "ODYSSEUS_FIRST_TOKEN_TIMEOUT" not in errors[0]["error"]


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


def test_huge_finite_first_token_timeout_is_clamped(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "1e308")
    timeout = preview.preview_http_timeout(endpoint_url="http://127.0.0.1:8080/v1/chat/completions")
    budget = preview.preview_first_token_timeout(endpoint_url="http://127.0.0.1:8080/v1/chat/completions")
    assert timeout.read == 86400.0
    assert budget == 86400.0


def test_role_only_sse_preamble_does_not_disarm_first_event_deadline():
    async def run():
        class StallingPreambleResponse:
            async def aiter_lines(self):
                yield 'data: {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}'
                yield 'data: {"choices": []}'
                yield 'data: {"choices": [{"index": 0, "delta": {"content": "   "}}]}'
                await asyncio.sleep(5.0)
                yield 'data: {"choices": [{"index": 0, "delta": {"content": "late"}}]}'

        deadline = preview.time.monotonic() + 0.15
        seen = []
        with pytest.raises(httpx.ReadTimeout):
            async for line in preview.preview_lines_until_finish(
                StallingPreambleResponse(), first_event_deadline=deadline
            ):
                seen.append(line)
        assert len(seen) == 3

    asyncio.run(run())


def test_preview_lines_until_finish_cancels_read_task_and_respects_preset_finish_event():
    async def run():
        cancelled = []
        closed = []

        class SlowResponse:
            async def aiter_lines(self):
                try:
                    await asyncio.sleep(5.0)
                    yield 'data: {"choices": [{"index": 0, "delta": {"content": "hi"}}]}'
                except asyncio.CancelledError:
                    cancelled.append(True)
                    raise
                finally:
                    closed.append(True)

        ev = asyncio.Event()
        ev.set()
        lines = [line async for line in preview.preview_lines_until_finish(
            SlowResponse(), finish_event=ev, first_event_deadline=preview.time.monotonic() - 1.0
        )]
        assert lines == []

        async def consume():
            async for _line in preview.preview_lines_until_finish(
                SlowResponse(), first_event_deadline=preview.time.monotonic() + 5.0
            ):
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.02)
        assert cancelled and closed

    asyncio.run(run())


def test_timeout_error_detail_omits_first_token_hint_for_warm_up_and_mid_stream_read_timeout(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "60")
    exc = httpx.ReadTimeout("timed out")
    warm = preview.preview_timeout_error_detail(
        exc, endpoint_url="http://127.0.0.1:8080/v1/chat/completions", is_warm_up=True
    )
    assert "ODYSSEUS_FIRST_TOKEN_TIMEOUT" not in warm

    mid = preview.preview_timeout_error_detail(
        exc, endpoint_url="http://127.0.0.1:8080/v1/chat/completions", pre_first_event=False
    )
    assert "0 turns the limit off" not in mid
    assert "set a higher ODYSSEUS_FIRST_TOKEN_TIMEOUT" in mid

    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "450")
    mid_high = preview.preview_timeout_error_detail(
        exc, endpoint_url="http://127.0.0.1:8080/v1/chat/completions", pre_first_event=False
    )
    assert "0 turns the limit off" not in mid_high
    assert "set a higher ODYSSEUS_FIRST_TOKEN_TIMEOUT" in mid_high

    monkeypatch.setenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "0")
    mid_zero = preview.preview_timeout_error_detail(
        exc, endpoint_url="http://127.0.0.1:8080/v1/chat/completions", pre_first_event=False
    )
    assert "ODYSSEUS_FIRST_TOKEN_TIMEOUT" not in mid_zero
