from src import llm_core
from src.agent_tools import admin_tools
from src import settings


def test_kimi_thinking_off_translates_to_provider_payload():
    assert llm_core._detect_provider("https://api.kimi.com/coding/v1") == "kimi-code"
    payload = {}
    llm_core._apply_hosted_thinking_mode(
        payload, "kimi-code", "kimi-for-coding", "off"
    )
    assert payload["thinking"] == {"type": "disabled"}


def test_kimi_thinking_default_does_not_add_provider_field():
    payload = {}
    llm_core._apply_hosted_thinking_mode(
        payload, "kimi-code", "kimi-for-coding", None
    )
    assert "thinking" not in payload


def test_openrouter_thinking_off_uses_unified_reasoning_control():
    payload = {}
    llm_core._apply_hosted_thinking_mode(
        payload, "openrouter", "moonshotai/kimi-k3", "off"
    )
    assert payload["reasoning"] == {"effort": "none"}


def test_openrouter_does_not_disable_mandatory_grok_45_reasoning():
    payload = {"reasoning": {"effort": "none"}}
    llm_core._apply_hosted_thinking_mode(
        payload, "openrouter", "x-ai/grok-4.5", "off"
    )
    assert "reasoning" not in payload


def test_stream_transport_only_keeps_required_protocol_reasoning_when_off():
    import ast
    source = open(llm_core.__file__, encoding="utf-8").read()
    condition = next(node.test for node in ast.walk(ast.parse(source))
                     if isinstance(node, ast.If) and isinstance(node.test, ast.BoolOp)
                     and isinstance(node.test.values[0], ast.Name)
                     and node.test.values[0].id == "reasoning")
    expression = compile(ast.Expression(condition), "reasoning-policy", "eval")
    for model, mode, expected in [("generic", "off", False), ("generic", "on", True),
                                  ("deepseek-v4", "off", True)]:
        assert bool(eval(expression, {"reasoning": "analysis", "thinking_mode": mode,
                                      "model": model, "_normalize_thinking_mode": llm_core._normalize_thinking_mode})) is expected


def test_response_cache_is_partitioned_by_thinking_mode():
    args = ("https://api.kimi.com/coding/v1", "kimi-for-coding", [{"role": "user", "content": "Hi"}], 1.0, 100)
    assert llm_core._get_cache_key(*args, thinking_mode="off") != llm_core._get_cache_key(*args, thinking_mode="on")


def test_email_writing_style_is_agent_manageable_and_routable():
    assert settings.DEFAULT_SETTINGS["email_writing_style"] == ""
    assert settings.DEFAULT_SETTINGS["document_writing_style"] == ""
    source = open(admin_tools.__file__, encoding="utf-8").read()
    assert '"writing style": "document_writing_style"' in source
    assert '"email writing style": "email_writing_style"' in source
    index_source = open("src/tool_index.py", encoding="utf-8").read()
    assert '"writing style", "reply style", "email writing style"' in index_source


def test_openrouter_refusal_of_disabled_reasoning_is_retried_once_and_remembered(monkeypatch):
    """A reasoning-mandatory model (openai/gpt-oss-20b) answered 400 to every
    agent turn of a chat whose thinking switch is off."""
    import asyncio
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    bodies = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            bodies.append(body)
            refused = (body.get("reasoning") or {}).get("effort") == "none"
            data = (json.dumps({"error": {"message": "Reasoning is mandatory for this endpoint and cannot be disabled.",
                                          "code": 400}}).encode() if refused else b"data: [DONE]\n\n")
            self.send_response(400 if refused else 200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    monkeypatch.setattr(llm_core, "_OPENROUTER_REASONING_MANDATORY", {})
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"

    model = "openai/gpt-oss-20b"
    monkeypatch.setattr(llm_core, "_detect_provider", lambda url: "openrouter")
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *args: False)

    async def post(model, budget=None):
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            return "".join([chunk async for chunk in llm_core.stream_llm(
                url, model, [{"role": "user", "content": "hello"}], thinking_mode="off",
                _completion=llm_core.StreamCompletion.STRICT, _strict_retry=budget)])

    try:
        exhausted = llm_core.StrictProviderRetry()
        exhausted.retries = 2
        assert '400' in asyncio.run(post("exhausted", exhausted))
        budget = llm_core.StrictProviderRetry()
        assert "[DONE]" in asyncio.run(post(model, budget))
        assert budget.retries == 1
        assert [("reasoning" in body) for body in bodies] == [True, True, False]
        assert "[DONE]" in asyncio.run(post(model))
        assert len(bodies) == 4 and "reasoning" not in bodies[-1]
        assert not llm_core._openrouter_refused_disabled_reasoning(
            '{"error":{"message":"Bad request"}}', bodies[0], model, url)
        monkeypatch.setattr(llm_core, "_openrouter_refused_disabled_reasoning", lambda *args: False)
        assert "400" in asyncio.run(post("m"))
        assert len(bodies) == 5
    finally:
        server.shutdown()
        server.server_close()

    for target, name in [(url, model + ":free"), (url + "/other", model), (url, "moonshotai/kimi-k3")]:
        untouched = {}
        llm_core._apply_hosted_thinking_mode(untouched, "openrouter", name, "off", target)
        assert untouched["reasoning"] == {"effort": "none"}


def test_mandatory_reasoning_cache_is_bounded_and_route_specific(monkeypatch):
    cache = {}
    monkeypatch.setattr(llm_core, "_OPENROUTER_REASONING_MANDATORY", cache)
    monkeypatch.setattr(llm_core, "_REASONING_CACHE_LIMIT", 2)
    for model in ("a", "b", "c"):
        assert llm_core._openrouter_refused_disabled_reasoning(
            '{"error":{"message":"Reasoning is mandatory"}}',
            {"reasoning": {"effort": "none"}, "provider": {"order": ["x"]}}, model, "url")
    assert len(cache) == 2
    for model, route, omitted in (("a", "x", False), ("c", "x", True), ("c", "y", False)):
        payload = {"provider": {"order": [route]}}
        llm_core._apply_hosted_thinking_mode(payload, "openrouter", model, "off", "url")
        assert ("reasoning" not in payload) is omitted


def test_local_llama_cpp_thinking_conflict_is_retried_once_and_remembered(monkeypatch):
    """llama-server started with --reasoning-effort high rejects
    chat_template_kwargs.enable_thinking=false with HTTP 500 unless the request
    also clears the server default with reasoning_effort='none'."""
    import asyncio
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    bodies = []

    class LocalLlamaServer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            bodies.append(body)
            kwargs = body.get("chat_template_kwargs") or {}
            conflict = (
                kwargs.get("enable_thinking") is False
                and body.get("reasoning_effort") != "none"
            )
            if conflict:
                data = json.dumps({
                    "error": {
                        "code": 500,
                        "message": "Error: Jinja Exception: Conflicting thinking settings: enable_thinking=false with reasoning_effort=high.",
                        "type": "server_error",
                    }
                }).encode()
                self.send_response(500)
            elif body.get("stream"):
                data = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                self.send_response(200)
            else:
                data = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "OK"}}]
                }).encode()
                self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    monkeypatch.setattr(llm_core, "_LOCAL_THINKING_NEEDS_EFFORT_NONE", {})
    monkeypatch.setattr(llm_core, "_ollama_servers", {})
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *args: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *args: 65536)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda *args: None)
    monkeypatch.setattr(llm_core, "_set_cached_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_must_identify_ollama", lambda *args: False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalLlamaServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
    model = "qwen4-35b-a3b"

    async def stream_post(target_model, thinking_mode="off"):
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            return "".join([chunk async for chunk in llm_core.stream_llm(
                url, target_model, [{"role": "user", "content": "hello"}],
                thinking_mode=thinking_mode,
            )])

    try:
        # First streaming call hits 500, retries once with reasoning_effort="none".
        out = asyncio.run(stream_post(model, "off"))
        assert "OK" in out and "[DONE]" in out
        assert [b.get("reasoning_effort") for b in bodies] == [None, "none"]
        assert bodies[1]["chat_template_kwargs"] == {"enable_thinking": False}

        # Second streaming call uses cached route immediately (no 500 round-trip).
        out2 = asyncio.run(stream_post(model, "off"))
        assert "OK" in out2
        assert len(bodies) == 3 and bodies[-1].get("reasoning_effort") == "none"

        # Turning thinking back on must NOT send reasoning_effort="none".
        out_on = asyncio.run(stream_post(model, "on"))
        assert "OK" in out_on
        assert len(bodies) == 4
        assert "reasoning_effort" not in bodies[-1]
        assert bodies[-1]["chat_template_kwargs"] == {"enable_thinking": True}

        # Non-streaming async call on a fresh model retries once and succeeds.
        async def async_post():
            async with httpx.AsyncClient(trust_env=False) as client:
                monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
                return await llm_core.llm_call_async(
                    url, "qwen4-async", [{"role": "user", "content": "hello"}],
                    stream=False, max_retries=1, thinking_mode="off",
                )

        assert asyncio.run(async_post()) == "OK"
        assert [b.get("reasoning_effort") for b in bodies[-2:]] == [None, "none"]

        # Non-streaming sync call on a fresh model retries once and succeeds.
        assert llm_core.llm_call(
            url, "qwen4-sync", [{"role": "user", "content": "hello"}],
            thinking_mode="off",
        ) == "OK"
        assert [b.get("reasoning_effort") for b in bodies[-2:]] == [None, "none"]
    finally:
        server.shutdown()
        server.server_close()


def test_local_thinking_conflict_cache_is_bounded_and_route_specific(monkeypatch):
    cache = {}
    monkeypatch.setattr(llm_core, "_LOCAL_THINKING_NEEDS_EFFORT_NONE", cache)
    monkeypatch.setattr(llm_core, "_REASONING_CACHE_LIMIT", 2)
    conflict_raw = (
        '{"error":{"message":"Jinja Exception: Conflicting thinking settings: '
        'enable_thinking=false with reasoning_effort=high."}}'
    )
    payload_off = {"chat_template_kwargs": {"enable_thinking": False}}

    # Unrelated errors or payloads without enable_thinking=false are ignored.
    assert not llm_core._local_thinking_effort_conflict(
        '{"error":{"message":"Internal error"}}', payload_off, "qwen4-35b-a3b", "http://127.0.0.1:8080/v1/chat/completions"
    )
    assert not llm_core._local_thinking_effort_conflict(
        conflict_raw, {"chat_template_kwargs": {"enable_thinking": True}}, "qwen4-35b-a3b", "http://127.0.0.1:8080/v1/chat/completions"
    )
    assert not llm_core._local_thinking_effort_conflict(
        conflict_raw, {**payload_off, "reasoning_effort": "none"}, "qwen4-35b-a3b", "http://127.0.0.1:8080/v1/chat/completions"
    )

    url = "http://127.0.0.1:8080/v1/chat/completions"
    for model in ("qwen4-a", "qwen4-b", "qwen4-c"):
        assert llm_core._local_thinking_effort_conflict(conflict_raw, payload_off, model, url)
    assert len(cache) == 2

    for target, model, expected in (
        (url, "qwen4-a", None),
        (url, "qwen4-c", "none"),
        ("http://127.0.0.1:8081/v1/chat/completions", "qwen4-c", None),
    ):
        p = {}
        llm_core._apply_local_qwen_thinking_mode(p, target, model, "off")
        assert p.get("reasoning_effort") == expected


def test_local_thinking_stale_cache_evicts_and_recovers_on_server_restart(monkeypatch):
    """If a cached local route restarts without --reasoning-effort and rejects
    reasoning_effort='none', Odysseus must evict the stale cache entry and
    recover across stream_llm, llm_call_async, and llm_call."""
    import asyncio
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    bodies = []
    mode = {"reject_effort_none": False, "conflict_status": 400}

    class RestartableLocalServer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            bodies.append(body)
            kwargs = body.get("chat_template_kwargs") or {}
            if mode["reject_effort_none"]:
                if body.get("reasoning_effort") == "none":
                    data = json.dumps({
                        "error": {"message": "Unknown parameter: reasoning_effort"}
                    }).encode()
                    self.send_response(400)
                elif body.get("stream"):
                    data = b'data: {"choices":[{"delta":{"content":"RECOVERED"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                    self.send_response(200)
                else:
                    data = json.dumps({
                        "choices": [{"message": {"role": "assistant", "content": "RECOVERED"}}]
                    }).encode()
                    self.send_response(200)
            else:
                conflict = (
                    kwargs.get("enable_thinking") is False
                    and body.get("reasoning_effort") != "none"
                )
                if conflict:
                    data = json.dumps({
                        "error": {
                            "message": "Conflicting thinking settings: enable_thinking=false with reasoning_effort=high."
                        }
                    }).encode()
                    self.send_response(mode["conflict_status"])
                elif body.get("stream"):
                    data = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                    self.send_response(200)
                else:
                    data = json.dumps({
                        "choices": [{"message": {"role": "assistant", "content": "OK"}}]
                    }).encode()
                    self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    cache = {}
    monkeypatch.setattr(llm_core, "_LOCAL_THINKING_NEEDS_EFFORT_NONE", cache)
    monkeypatch.setattr(llm_core, "_ollama_servers", {})
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda *args: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *args: 65536)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda *args: None)
    monkeypatch.setattr(llm_core, "_set_cached_response", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_must_identify_ollama", lambda *args: False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), RestartableLocalServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"

    async def stream_post(target_model):
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            return "".join([chunk async for chunk in llm_core.stream_llm(
                url, target_model, [{"role": "user", "content": "hello"}],
                thinking_mode="off",
            )])

    async def async_post(target_model, reasoning_effort=None):
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
            return await llm_core.llm_call_async(
                url, target_model, [{"role": "user", "content": "hello"}],
                stream=False, max_retries=1, thinking_mode="off",
                reasoning_effort=reasoning_effort,
            )

    try:
        # HTTP 400 conflict caches route cleanly.
        assert "OK" in asyncio.run(stream_post("qwen4-stream"))
        assert (url, "qwen4-stream") in cache

        # Server restarts and now rejects reasoning_effort="none".
        mode["reject_effort_none"] = True

        # Streaming evicts stale cache entry and recovers on retry; next call skips retry.
        bodies.clear()
        out = asyncio.run(stream_post("qwen4-stream"))
        assert "RECOVERED" in out
        assert (url, "qwen4-stream") not in cache
        assert [b.get("reasoning_effort") for b in bodies] == ["none", None]

        bodies.clear()
        assert "RECOVERED" in asyncio.run(stream_post("qwen4-stream"))
        assert [b.get("reasoning_effort") for b in bodies] == [None]

        # Async non-streaming evicts stale cache entry even with max_retries=1.
        cache[(url, "qwen4-async")] = True
        bodies.clear()
        assert asyncio.run(async_post("qwen4-async")) == "RECOVERED"
        assert (url, "qwen4-async") not in cache
        assert [b.get("reasoning_effort") for b in bodies] == ["none", None]

        # "default" reasoning_effort still evicts and recovers a stale cached entry.
        cache[(url, "qwen4-default")] = True
        bodies.clear()
        assert asyncio.run(async_post("qwen4-default", reasoning_effort="default")) == "RECOVERED"
        assert (url, "qwen4-default") not in cache
        assert [b.get("reasoning_effort") for b in bodies] == ["none", None]

        # Explicit caller reasoning_effort="high" takes precedence over cache and is never rewritten.
        mode["reject_effort_none"] = False
        cache[(url, "qwen4-explicit")] = True
        bodies.clear()
        import pytest
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(async_post("qwen4-explicit", reasoning_effort="high"))
        assert exc_info.value.status_code == 400
        assert [b.get("reasoning_effort") for b in bodies] == ["high"]
        assert (url, "qwen4-explicit") in cache

        # Explicit caller reasoning_effort="none" must not evict cached route on rejection.
        mode["reject_effort_none"] = True
        cache[(url, "qwen4-explicit-none")] = True
        bodies.clear()
        with pytest.raises(HTTPException) as exc_info_none:
            asyncio.run(async_post("qwen4-explicit-none", reasoning_effort="none"))
        assert exc_info_none.value.status_code == 400
        assert [b.get("reasoning_effort") for b in bodies] == ["none"]
        assert (url, "qwen4-explicit-none") in cache

        # Sync non-streaming evicts stale cache entry and recovers on retry.
        mode["reject_effort_none"] = True
        cache[(url, "qwen4-sync")] = True
        bodies.clear()
        assert llm_core.llm_call(
            url, "qwen4-sync", [{"role": "user", "content": "hello"}],
            thinking_mode="off",
        ) == "RECOVERED"
        assert (url, "qwen4-sync") not in cache
        assert [b.get("reasoning_effort") for b in bodies] == ["none", None]

        # Concurrent in-flight requests using a stale cached entry both recover cleanly.
        cache[(url, "qwen4-concurrent")] = True
        bodies.clear()

        async def concurrent_posts():
            async with httpx.AsyncClient(trust_env=False) as client:
                monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
                return await asyncio.gather(
                    llm_core.llm_call_async(
                        url, "qwen4-concurrent", [{"role": "user", "content": "a"}],
                        stream=False, max_retries=1, thinking_mode="off",
                    ),
                    llm_core.llm_call_async(
                        url, "qwen4-concurrent", [{"role": "user", "content": "b"}],
                        stream=False, max_retries=1, thinking_mode="off",
                    ),
                )

        assert asyncio.run(concurrent_posts()) == ["RECOVERED", "RECOVERED"]
        assert (url, "qwen4-concurrent") not in cache
    finally:
        server.shutdown()
        server.server_close()
