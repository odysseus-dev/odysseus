"""Tests for Ollama /v1 thinking-suppression helpers.

Covers:
- _is_ollama_openai_compat_url: URL classification (local host + /v1 path)
- think: false is injected into the payload for Ollama /v1 thinking models
- think: false is NOT injected for non-thinking models or non-Ollama /v1 endpoints
- reasoning_effort: "none", which current Ollama needs on /v1, only goes to Ollama
"""
import asyncio
import json

import httpx
import pytest

from src import llm_core
from src.model_profiles import supports_user_thinking_toggle
from tests.helpers.outbound_fakes import route_safe_requests_to_patched_httpx


@pytest.fixture(autouse=True)
def local_server(monkeypatch):
    """The server that answers on other local ports. Tests change what it says."""
    server = {"asked": [], "answer": httpx.Response(404), "shown": [], "model": httpx.Response(404)}

    def get(url, **_):
        server["asked"].append(url)
        if isinstance(server["answer"], Exception):
            raise server["answer"]
        return server["answer"]

    def post(url, json=None, **_):
        server["shown"].append((url, json))
        if isinstance(server["model"], Exception):
            raise server["model"]
        return server["model"]

    route_safe_requests_to_patched_httpx(monkeypatch)
    monkeypatch.setattr(llm_core, "_ollama_servers", {})
    monkeypatch.setattr(llm_core, "_ollama_reasoning_models", {})
    monkeypatch.setattr(llm_core.httpx, "get", get)
    monkeypatch.setattr(llm_core.httpx, "post", post)
    return server


# ---------------------------------------------------------------------------
# Fake HTTP client — captures the outgoing payload without network I/O
# ---------------------------------------------------------------------------

class _FakeResp:
    status_code = 200

    async def aiter_lines(self):
        # Yield a minimal done event so stream_llm exits cleanly
        yield json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        yield "data: [DONE]"

    async def aread(self):
        return b""


class _FakeStreamCtx:
    def __init__(self, captured):
        self._captured = captured

    async def __aenter__(self):
        return _FakeResp()

    async def __aexit__(self, *a):
        return False


class _FakeClient:
    """Minimal stand-in for httpx.AsyncClient that captures request payload."""

    def __init__(self):
        self.captured_payload = {}

    def stream(self, method, url, **kw):
        self.captured_payload = kw.get("json") or {}
        return _FakeStreamCtx(self.captured_payload)


def _capture_payload(monkeypatch, url, model, **options):
    """Run stream_llm, intercept the HTTP payload, and return it."""
    client = _FakeClient()
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda u: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a, **k: None)
    monkeypatch.setattr(llm_core, "get_context_length", lambda u, m: 32768)

    async def run():
        return [c async for c in llm_core.stream_llm(
            url, model, [{"role": "user", "content": "hi"}], **options,
        )]

    asyncio.run(run())
    return client.captured_payload


# ---------------------------------------------------------------------------
# _is_ollama_openai_compat_url — pure function, no I/O
# ---------------------------------------------------------------------------

class TestIsOllamaOpenAICompatUrl:
    """Unit tests for the URL classifier that gates think-suppression."""

    # Positive cases — should be True
    def test_default_port_v1_root(self):
        assert llm_core._is_ollama_openai_compat_url("http://127.0.0.1:11434/v1")

    def test_default_port_chat_completions(self):
        assert llm_core._is_ollama_openai_compat_url("http://127.0.0.1:11434/v1/chat/completions")

    def test_localhost_default_port(self):
        assert llm_core._is_ollama_openai_compat_url("http://localhost:11434/v1")

    def test_localhost_default_port_with_path(self):
        assert llm_core._is_ollama_openai_compat_url("http://localhost:11434/v1/chat/completions")

    def test_loopback_ipv6(self):
        # IPv6 addresses in URLs require square brackets per RFC 3986
        assert llm_core._is_ollama_openai_compat_url("http://[::1]:11434/v1")

    def test_any_local_non_default_port(self):
        """Localhost on a non-default port (custom OLLAMA_HOST) must also match."""
        assert llm_core._is_ollama_openai_compat_url("http://127.0.0.1:11435/v1")

    def test_localhost_non_default_port(self):
        assert llm_core._is_ollama_openai_compat_url("http://localhost:8080/v1/chat/completions")

    def test_zero_dot_zero_host(self):
        assert llm_core._is_ollama_openai_compat_url("http://0.0.0.0:11434/v1")

    # Negative cases — should be False
    def test_openai_api_v1(self):
        """Real OpenAI endpoint must never match, even though path is /v1."""
        assert not llm_core._is_ollama_openai_compat_url("https://api.openai.com/v1")

    def test_openai_chat_completions(self):
        assert not llm_core._is_ollama_openai_compat_url("https://api.openai.com/v1/chat/completions")

    def test_ollama_native_api_path(self):
        """The native /api path is a different surface and must not match /v1."""
        assert not llm_core._is_ollama_openai_compat_url("http://localhost:11434/api")

    def test_ollama_native_api_chat(self):
        assert not llm_core._is_ollama_openai_compat_url("http://localhost:11434/api/chat")

    def test_remote_openrouter(self):
        assert not llm_core._is_ollama_openai_compat_url("https://openrouter.ai/api/v1")

    def test_empty_string(self):
        assert not llm_core._is_ollama_openai_compat_url("")

    def test_none_like_empty(self):
        assert not llm_core._is_ollama_openai_compat_url(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Payload injection — think: false only when both conditions hold
# ---------------------------------------------------------------------------

class TestThinkSuppression:
    """Assert think:false is present/absent in the outgoing HTTP payload."""

    def test_think_false_for_ollama_v1_thinking_model(self, monkeypatch):
        """think:false must be set for qwen3 on Ollama /v1."""
        payload = _capture_payload(
            monkeypatch, "http://127.0.0.1:11434/v1/chat/completions", "qwen3:14b"
        )
        assert payload.get("think") is False

    def test_no_think_for_ollama_v1_non_thinking_model(self, monkeypatch):
        """think must NOT be set for a plain (non-thinking) model on Ollama /v1."""
        payload = _capture_payload(
            monkeypatch, "http://127.0.0.1:11434/v1/chat/completions", "llama3.2:3b"
        )
        assert "think" not in payload

    def test_no_think_for_openai_endpoint_with_thinking_model_name(self, monkeypatch):
        """think must NOT leak to a real OpenAI endpoint even if the model name
        matches a thinking pattern — the URL guard is what matters."""
        payload = _capture_payload(
            monkeypatch, "https://api.openai.com/v1/chat/completions", "qwen3:14b"
        )
        assert "think" not in payload

    def test_think_false_for_non_default_port_thinking_model(self, monkeypatch):
        """Custom-port localhost Ollama (e.g. OLLAMA_HOST=0.0.0.0:11435) must
        also receive think:false — this is the regression guarded by the
        host-set check added in this fix."""
        payload = _capture_payload(
            monkeypatch, "http://127.0.0.1:11435/v1/chat/completions", "qwen3:14b"
        )
        assert payload.get("think") is False

    def test_qwen_tool_router_does_not_receive_ollama_think_override(self, monkeypatch):
        """A local OpenAI-compatible tool-router is not Ollama's /v1 surface."""
        payload = _capture_payload(
            monkeypatch,
            "http://127.0.0.1:18059/v1/chat/completions",
            "qwen35-9b-tool-router-v4-firstaction-noschema-adapter",
        )
        assert "think" not in payload
        assert payload["max_tokens"] == llm_core.LLMConfig.DEFAULT_MAX_TOKENS


OLLAMA_V1 = "http://127.0.0.1:11434/v1/chat/completions"
OTHER_PORT = "http://127.0.0.1:8000/v1/chat/completions"


class TestThinkingIsReallyOff:
    def test_current_ollama_gets_the_effort_it_understands(self, monkeypatch, local_server):
        payload = _capture_payload(monkeypatch, OLLAMA_V1, "qwen3.5:4b")
        assert payload["reasoning_effort"] == "none"
        # The default port needs no question.
        assert local_server["asked"] == []

    @pytest.mark.parametrize("url", [OLLAMA_V1, "http://127.0.0.1:11434"])
    def test_the_user_can_turn_thinking_on(self, monkeypatch, url):
        payload = _capture_payload(monkeypatch, url, "qwen3.5:4b", thinking_mode="on")
        assert "think" not in payload and "reasoning_effort" not in payload

    @pytest.mark.parametrize("mode", [None, "off"])
    def test_the_native_api_gets_the_switch(self, monkeypatch, mode):
        payload = _capture_payload(monkeypatch, "http://127.0.0.1:11434", "qwen3.5:4b", thinking_mode=mode)
        assert payload["think"] is False and "reasoning_effort" not in payload

    def test_the_native_api_is_unchanged_for_other_models(self, monkeypatch):
        assert "think" not in _capture_payload(monkeypatch, "http://127.0.0.1:11434", "llama3.2:3b")

    def test_ollama_on_another_port_is_asked_once(self, monkeypatch, local_server):
        local_server["answer"] = httpx.Response(200, json={"version": "0.32.5"})
        for _ in range(2):
            assert _capture_payload(monkeypatch, OTHER_PORT, "qwen3:8b")["reasoning_effort"] == "none"
        assert local_server["asked"] == ["http://127.0.0.1:8000/api/version"]

    @pytest.mark.parametrize("answer", [
        httpx.Response(404), httpx.Response(200, text="<html>"), httpx.Response(200, json=["x"]),
        httpx.Response(200, json={"error": "Unexpected endpoint"}), httpx.ConnectError("refused"),
    ])
    def test_vllm_and_others_do_not_get_an_effort_they_may_refuse(self, monkeypatch, local_server, answer):
        local_server["answer"] = answer
        for _ in range(2):
            assert "reasoning_effort" not in _capture_payload(monkeypatch, OTHER_PORT, "qwen3:8b", thinking_mode="off")
        assert len(local_server["asked"]) == 1

    @pytest.mark.parametrize("url, model, options", [
        (OTHER_PORT, "llama3.2:3b", {}), (OTHER_PORT, "qwen3:8b", {"thinking_mode": "on"}),
        ("https://api.openai.com/v1/chat/completions", "qwen3:8b", {}),
    ])
    def test_nobody_is_asked_without_a_reason(self, monkeypatch, local_server, url, model, options):
        _capture_payload(monkeypatch, url, model, **options)
        assert local_server["asked"] == []


class TestModelsWithAnyName:
    """A local alias such as "fast" says nothing about the model behind it."""

    REASONS = httpx.Response(200, json={"capabilities": ["completion", "tools", "thinking"]})

    @pytest.mark.parametrize("url, effort", [(OLLAMA_V1, "none"), ("http://127.0.0.1:11434", None)])
    def test_ollama_is_asked_once_whether_the_model_reasons(self, monkeypatch, local_server, url, effort):
        local_server["model"] = self.REASONS
        for _ in range(2):
            payload = _capture_payload(monkeypatch, url, "fast:latest")
            assert payload["think"] is False and payload.get("reasoning_effort") == effort
        assert local_server["shown"] == [("http://127.0.0.1:11434/api/show", {"model": "fast:latest"})]

    @pytest.mark.parametrize("answer", [
        httpx.Response(404), httpx.Response(200, text="<html>"), httpx.Response(200, json=["x"]),
        httpx.Response(200, json={"capabilities": ["completion"]}),
        httpx.Response(200, json={"capabilities": None}), httpx.ConnectError("refused"),
    ])
    def test_other_models_are_unchanged(self, monkeypatch, local_server, answer):
        local_server["model"] = answer
        for _ in range(2):
            payload = _capture_payload(monkeypatch, OLLAMA_V1, "fast:latest")
            assert "think" not in payload and "reasoning_effort" not in payload
        assert len(local_server["shown"]) == 1

    @pytest.mark.parametrize("url, model, options", [
        (OLLAMA_V1, "qwen3:8b", {}), (OLLAMA_V1, "gpt-oss:20b", {}),
        (OLLAMA_V1, "fast:latest", {"thinking_mode": "on"}),
        (OTHER_PORT, "fast:latest", {}), ("https://api.openai.com/v1/chat/completions", "fast:latest", {}),
    ])
    def test_nobody_is_asked_without_a_reason(self, monkeypatch, local_server, url, model, options):
        local_server["model"] = self.REASONS
        payload = _capture_payload(monkeypatch, url, model, **options)
        assert local_server["shown"] == []
        if model == "gpt-oss:20b":
            assert "think" not in payload and "reasoning_effort" not in payload

    def test_gpt_oss_alias_is_not_sent_think_false(self, monkeypatch, local_server):
        local_server["model"] = httpx.Response(200, json={
            "capabilities": ["completion", "tools", "thinking"],
            "details": {"family": "gptoss", "families": ["gptoss"]},
        })
        payload = _capture_payload(monkeypatch, OLLAMA_V1, "my-alias:latest")
        assert "think" not in payload and "reasoning_effort" not in payload

    @pytest.mark.parametrize("capabilities", ["non-thinking", {"thinking": False}])
    def test_non_list_capabilities_do_not_trigger_think_false(self, monkeypatch, local_server, capabilities):
        local_server["model"] = httpx.Response(200, json={"capabilities": capabilities})
        payload = _capture_payload(monkeypatch, OLLAMA_V1, "fast:latest")
        assert "think" not in payload and "reasoning_effort" not in payload

    def test_non_200_show_error_uses_short_backoff(self, monkeypatch, local_server):
        now = [1000.0]
        monkeypatch.setattr(llm_core.time, "monotonic", lambda: now[0])
        local_server["model"] = httpx.Response(503)
        payload = _capture_payload(monkeypatch, OLLAMA_V1, "fast:latest")
        assert "think" not in payload
        assert len(local_server["shown"]) == 1

        # Within 30s backoff, do not re-probe.
        now[0] += 10.0
        _capture_payload(monkeypatch, OLLAMA_V1, "fast:latest")
        assert len(local_server["shown"]) == 1

        # After 30s (well before the 600s normal TTL), re-probe succeeds.
        now[0] += 25.0
        local_server["model"] = self.REASONS
        payload = _capture_payload(monkeypatch, OLLAMA_V1, "fast:latest")
        assert payload["think"] is False and payload.get("reasoning_effort") == "none"
        assert len(local_server["shown"]) == 2

    def test_malformed_url_does_not_crash_thinking_check(self):
        assert llm_core._ollama_thinking_is_off("http://127.0.0.1:99999/v1/chat/completions", "fast:latest", None) is False

    def test_reasoning_cache_is_bounded(self):
        for i in range(llm_core._OLLAMA_REASONING_CACHE_LIMIT + 25):
            llm_core._store_ollama_reasoning(("127.0.0.1", 11434, f"alias-{i}"), False, 600.0)
        assert len(llm_core._ollama_reasoning_models) <= llm_core._OLLAMA_REASONING_CACHE_LIMIT

    def test_invalid_scheme_value_error_does_not_poison_reasoning_cache(self, monkeypatch, local_server):
        local_server["model"] = ValueError("unsupported scheme")
        llm_core._identify_ollama("ftp://127.0.0.1:11434/v1/chat/completions", "fast:latest", None)
        assert llm_core._ollama_lists_reasoning(OLLAMA_V1, "fast:latest") is None

    def test_local_custom_port_native_api_probes_alias(self, monkeypatch, local_server):
        local_server["model"] = self.REASONS
        payload = _capture_payload(monkeypatch, "http://127.0.0.1:11435/api/chat", "fast:latest")
        assert payload["think"] is False
        assert local_server["shown"] == [("http://127.0.0.1:11435/api/show", {"model": "fast:latest"})]


class TestTemplateSwitch:
    def test_qwen4_is_a_thinking_model(self, monkeypatch):
        payload = _capture_payload(monkeypatch, OTHER_PORT, "Qwen4-35B-A3B", thinking_mode="off")
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert supports_user_thinking_toggle("qwen4-35b-a3b")

    def test_omni_models_have_no_switch(self, monkeypatch):
        model = "Qwen3-Omni-30B-A3B-Instruct"
        assert "chat_template_kwargs" not in _capture_payload(monkeypatch, OTHER_PORT, model, thinking_mode="off")
        assert not supports_user_thinking_toggle(model)
