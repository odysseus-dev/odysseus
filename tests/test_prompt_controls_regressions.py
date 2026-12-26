from src import llm_core
from src.agent_tools import admin_tools
from src import settings
from routes.chat_routes import _resolve_prompt_thinking_mode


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


def test_chat_backend_reads_thinking_mode_from_active_prompt_preset():
    manager = type("PresetManager", (), {"presets": {"custom": {"enabled": True, "thinking_mode": "off"}}})()
    assert _resolve_prompt_thinking_mode(None, "custom", manager) == "off"
    assert _resolve_prompt_thinking_mode("on", "custom", manager) == "on"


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
