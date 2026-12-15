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

    monkeypatch.setattr(llm_core, "_OPENROUTER_REASONING_MANDATORY", set())
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"

    async def post(payload, **kwargs):
        async with httpx.AsyncClient(trust_env=False) as client:
            async with llm_core._provider_stream_with_reasoning_retry(client, "POST", url, json=payload, **kwargs) as response:
                return response.status_code, (await response.aread()).decode()

    try:
        payload = {"model": "openai/gpt-oss-20b", "reasoning": {"effort": "none"}}
        # Without the retry (a sealed body), the refusal reaches the caller intact.
        status, raw = asyncio.run(post(dict(payload)))
        assert status == 400 and "Reasoning is mandatory" in raw
        status, _ = asyncio.run(post(payload, reasoning_retry=(payload, "openai/gpt-oss-20b")))
        assert status == 200
        assert [("reasoning" in body) for body in bodies] == [True, True, False]
        # Another 400 is not a reasoning refusal and is passed through once.
        other = {"model": "m", "reasoning": {"effort": "none"}, "unrelated": True}
        monkeypatch.setattr(llm_core, "_openrouter_refused_disabled_reasoning", lambda *args: False)
        assert asyncio.run(post(other, reasoning_retry=(other, "m")))[0] == 400
        assert len(bodies) == 4
    finally:
        server.shutdown()
        server.server_close()

    later = {}
    llm_core._apply_hosted_thinking_mode(later, "openrouter", "openai/gpt-oss-20b:free", "off")
    assert "reasoning" not in later
    untouched = {}
    llm_core._apply_hosted_thinking_mode(untouched, "openrouter", "moonshotai/kimi-k3", "off")
    assert untouched["reasoning"] == {"effort": "none"}
