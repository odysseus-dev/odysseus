"""Tests for model_context.py — local endpoint detection, token estimation, known model lookup."""

import sys
import types

import pytest

import src.model_context as model_context
from src.model_context import is_local_endpoint, estimate_tokens, _lookup_known


class _Column:
    def __init__(self, name):
        self.name = name

    def __eq__(self, value):
        return ("eq", self.name, value)


class _ModelEndpoint:
    is_enabled = _Column("is_enabled")


class _Query:
    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, *conditions):
        for condition in conditions:
            if isinstance(condition, tuple) and condition[0] == "eq":
                _, field, value = condition
                self.rows = [row for row in self.rows if getattr(row, field) == value]
        return self

    def all(self):
        return list(self.rows)


class _Db:
    def __init__(self, rows):
        self.rows = rows

    def query(self, model):
        return _Query(self.rows)

    def close(self):
        pass


def _install_endpoint_db(monkeypatch, rows):
    mod = types.ModuleType("core.database")
    mod.ModelEndpoint = _ModelEndpoint
    mod.SessionLocal = lambda: _Db(rows)
    monkeypatch.setitem(sys.modules, "core.database", mod)


class TestIsLocalEndpoint:
    def test_localhost(self):
        assert is_local_endpoint("http://localhost:5000/v1/chat/completions") is True

    def test_loopback_ipv4(self):
        assert is_local_endpoint("http://127.0.0.1:8080/v1/chat/completions") is True

    def test_private_192_168(self):
        assert is_local_endpoint("http://192.168.1.1:11434/v1/chat/completions") is True

    def test_private_10(self):
        assert is_local_endpoint("http://10.0.0.5:8000/v1/chat/completions") is True

    @pytest.mark.parametrize("host", [
        "10.example-cloud.com",
        "172.16.example-cloud.com",
        "192.168.example-cloud.com",
    ])
    def test_private_prefix_dns_names_are_remote(self, host):
        assert is_local_endpoint(f"https://{host}/v1/chat/completions") is False

    def test_tailscale_100(self):
        # 100.64.0.0/10 is the CGNAT range Tailscale uses.
        assert is_local_endpoint("http://100.64.0.1:5000/v1/chat/completions") is True

    def test_configured_tailscale_proxy_is_remote(self, monkeypatch):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://100.117.136.97:34521/v1",
                endpoint_kind="proxy",
                api_key="fake-key",
                is_enabled=True,
            )
        ])

        assert is_local_endpoint("http://100.117.136.97:34521/v1/chat/completions") is False

    def test_openai_is_remote(self):
        assert is_local_endpoint("https://api.openai.com/v1/chat/completions") is False

    def test_anthropic_is_remote(self):
        assert is_local_endpoint("https://api.anthropic.com/v1/messages") is False

    def test_empty_url(self):
        assert is_local_endpoint("") is False

    def test_malformed_url(self):
        assert is_local_endpoint("not-a-url") is False


class TestEstimateTokens:
    def test_empty_list(self):
        assert estimate_tokens([]) == 0

    def test_single_short_message(self):
        messages = [{"role": "user", "content": "Hello"}]
        tokens = estimate_tokens(messages)
        # 4 overhead + int(5 * 0.3) = 4 + 1 = 5
        assert tokens == 5

    def test_multiple_messages(self):
        messages = [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "Hi there"},
        ]
        tokens = estimate_tokens(messages)
        assert tokens > 0
        # Each message adds 4 overhead + chars * 0.3
        assert tokens == 4 + int(16 * 0.3) + 4 + int(8 * 0.3)

    def test_multimodal_content_list(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image"},
                    {"type": "image_url", "image_url": {"url": "data:..."}},
                ],
            }
        ]
        tokens = estimate_tokens(messages)
        # 4 overhead + int(19 * 0.3) for the text item; image_url is ignored
        assert tokens == 4 + int(19 * 0.3)

    def test_missing_content_key(self):
        messages = [{"role": "assistant"}]
        tokens = estimate_tokens(messages)
        # 4 overhead + 0 content
        assert tokens == 4

    def test_scales_with_length(self):
        short = estimate_tokens([{"role": "user", "content": "short"}])
        long_text = "a" * 10000
        long = estimate_tokens([{"role": "user", "content": long_text}])
        assert long > short * 10

    def test_cjk_text_is_not_estimated_with_latin_character_ratio(self):
        cjk = estimate_tokens([{"role": "user", "content": "诉讼时效期间" * 20}])
        latin = estimate_tokens([{"role": "user", "content": "a" * 120}])

        assert cjk == 124
        assert cjk > latin * 2

    def test_binary_replacement_text_is_not_estimated_as_latin(self):
        replacement_dump = estimate_tokens([
            {"role": "tool", "content": "\ufffd" * 1000},
        ])

        assert replacement_dump == 1004


class TestLookupKnown:
    def test_claude_sonnet(self):
        assert _lookup_known("claude-sonnet-4-5") == 200000

    def test_gpt4o(self):
        assert _lookup_known("gpt-4o") == 128000

    def test_deepseek_r1(self):
        assert _lookup_known("deepseek-r1") == 64000

    def test_deepseek_flash_provider_alias(self):
        assert _lookup_known("deepseek-flash") == 64000

    def test_gemini_pro(self):
        assert _lookup_known("gemini-2.5-pro") == 1048576

    def test_unknown_model(self):
        assert _lookup_known("totally-unknown-model-xyz") is None

    def test_namespaced_model(self):
        """Models prefixed with provider/ should still match."""
        result = _lookup_known("openrouter/deepseek-r1")
        assert result == 64000

    def test_model_with_tag(self):
        """Models with :free or :extended suffixes should still match."""
        result = _lookup_known("deepseek-r1:free")
        assert result == 64000

    def test_o1_mini_not_shadowed_by_o1(self):
        """'o1' (200k) precedes 'o1-mini' (128k) in the table; longest match wins."""
        assert _lookup_known("o1-mini") == 128000

    def test_o1_full(self):
        assert _lookup_known("o1") == 200000

    def test_gpt4o_mini_not_shadowed_by_gpt4(self):
        assert _lookup_known("gpt-4o-mini") == 128000

    def test_gpt4_base(self):
        assert _lookup_known("gpt-4") == 8192


class _FakeResp:
    def __init__(self, payload, ok=True):
        self._payload = payload
        self.is_success = ok

    def json(self):
        return self._payload


class TestGetContextLength:
    def setup_method(self):
        model_context._context_cache.clear()
        model_context._recent_context_cache.clear()
        model_context._catalog_ctx_cache.clear()

    def test_local_endpoint_requeries_same_model_after_restart(self, monkeypatch):
        calls = []
        now = [100.0]
        monkeypatch.setattr(model_context.time, "monotonic", lambda: now[0])

        def fake_query(endpoint_url, model):
            calls.append((endpoint_url, model))
            return (8192, True) if len(calls) == 1 else (27000, True)

        monkeypatch.setattr(model_context, "_query_context_length", fake_query)

        endpoint = "http://127.0.0.1:8000/v1/chat/completions"
        model = "Qwen/Qwen3-14B"

        first = model_context.get_context_length(endpoint, model)
        assert model_context.get_context_length(endpoint, model) == first
        assert len(calls) == 1, "one chat turn asks the server once"
        now[0] += 10
        second = model_context.get_context_length(endpoint, model)

        assert first == 8192
        assert second == 27000
        assert len(calls) == 2

    def test_remote_endpoint_keeps_cached_context(self, monkeypatch):
        calls = []

        def fake_query(endpoint_url, model):
            calls.append((endpoint_url, model))
            return (200000, True) if len(calls) == 1 else (12345, True)

        monkeypatch.setattr(model_context, "_query_context_length", fake_query)

        endpoint = "https://api.openai.com/v1/chat/completions"
        model = "gpt-5"

        first = model_context.get_context_length(endpoint, model)
        second = model_context.get_context_length(endpoint, model)

        assert first == 200000
        assert second == 200000
        assert len(calls) == 1

    def _proxy_db(self, monkeypatch):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://100.117.136.97:34521/v1",
                endpoint_kind="proxy",
                api_key="fake-key",
                is_enabled=True,
            )
        ])

    def test_configured_proxy_known_model_skips_model_listing(self, monkeypatch):
        # A model covered by the known-context table must still resolve without
        # touching /models — the cheap path the proxy short-circuit exists for.
        self._proxy_db(monkeypatch)

        def fake_get(*args, **kwargs):
            raise AssertionError("/models must not be queried for a known proxy model")

        monkeypatch.setattr(model_context.httpx, "get", fake_get)

        endpoint = "http://100.117.136.97:34521/v1/chat/completions"
        assert model_context.get_context_length(endpoint, "gpt-4o") == 128000

    def test_configured_proxy_unknown_model_reads_catalog_context(self, monkeypatch):
        # A model missing from the known table (e.g. a new OpenRouter model)
        # must report the catalog's real window, not the bare default (#4886).
        # The catalog is fetched once per endpoint and reused for other models.
        self._proxy_db(monkeypatch)
        fetches = []

        def fake_get(url, *args, **kwargs):
            fetches.append(url)
            return _FakeResp({"data": [
                {"id": "owl-alpha", "context_length": 1048576},
                {"id": "tiny-proxy-model", "context_length": 8192},
            ]})

        monkeypatch.setattr(model_context.httpx, "get", fake_get)

        endpoint = "http://100.117.136.97:34521/v1/chat/completions"
        assert model_context.get_context_length(endpoint, "owl-alpha") == 1048576
        # A second unknown model on the same endpoint reuses the cached catalog.
        assert model_context.get_context_length(endpoint, "tiny-proxy-model") == 8192
        assert len(fetches) == 1

    def test_configured_proxy_unknown_model_falls_back_to_default(self, monkeypatch):
        # If the catalog can be read but doesn't list the model, keep the
        # conservative default rather than guessing.
        self._proxy_db(monkeypatch)

        def fake_get(url, *args, **kwargs):
            return _FakeResp({"data": [{"id": "some-other-model", "context_length": 4096}]})

        monkeypatch.setattr(model_context.httpx, "get", fake_get)

        endpoint = "http://100.117.136.97:34521/v1/chat/completions"
        assert model_context.get_context_length(endpoint, "absent-model") == model_context.DEFAULT_CONTEXT

    def test_configured_proxy_catalog_fetch_failure_uses_default(self, monkeypatch):
        # A failed/unreachable catalog must not raise — fall back to the default.
        self._proxy_db(monkeypatch)

        def fake_get(url, *args, **kwargs):
            raise RuntimeError("network down")

        monkeypatch.setattr(model_context.httpx, "get", fake_get)

        endpoint = "http://100.117.136.97:34521/v1/chat/completions"
        assert model_context.get_context_length(endpoint, "unknown-proxy-model") == model_context.DEFAULT_CONTEXT


class TestKeyedAutoEndpointClassification:
    @pytest.mark.parametrize("base_url", [
        "http://localhost:1234/v1",
        "http://127.0.0.1:1234/v1",
        "http://[::1]:1234/v1",
        "http://[fd00::1]:1234/v1",
        "http://host.docker.internal:1234/v1",
        "http://10.0.0.5:1234/v1",
        "http://172.16.4.10:1234/v1",
        "http://192.168.1.42:1234/v1",
        "http://100.64.0.1:1234/v1",
        "http://100.127.255.254:1234/v1",
        "http://100.100.50.2:1234/openai/v1",
    ])
    def test_keyed_auto_local_private_ula_tailscale_probes_local_without_mutating_is_local(
        self, monkeypatch, base_url
    ):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url=base_url,
                endpoint_kind="auto",
                api_key="sk-local-synthetic",
                is_enabled=True,
            )
        ])
        chat_url = f"{base_url}/chat/completions"
        assert model_context.should_probe_local_context(chat_url) is True
        # Non-probe classification keeps legacy proxy semantics for keyed /v1
        # gateways so LiteLLM-style LAN/Tailscale proxies stay out of local
        # request-body hints and the local model gate.
        assert model_context._configured_endpoint_kind(chat_url) == "proxy"
        assert is_local_endpoint(chat_url) is False

    def test_unkeyed_ipv6_ula_is_local_and_probed(self, monkeypatch):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://[fd00::1]:1234/v1",
                endpoint_kind="auto",
                api_key=None,
                is_enabled=True,
            )
        ])
        chat_url = "http://[fd00::1]:1234/v1/chat/completions"
        assert is_local_endpoint(chat_url) is True
        assert model_context.should_probe_local_context(chat_url) is True

    def test_keyed_lan_gateway_gets_no_local_cache_affinity_fields(self, monkeypatch):
        from src import llm_core

        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://192.168.1.50:4000/v1",
                endpoint_kind="auto",
                api_key="sk-lan-gateway",
                is_enabled=True,
            )
        ])
        payload = {}
        llm_core._apply_local_cache_affinity(
            payload, "http://192.168.1.50:4000/v1/chat/completions", "sess-123"
        )
        assert payload == {}

    @pytest.mark.parametrize("base_url", [
        "https://proxy.example.com/v1",
        "http://100.63.255.255:8080/v1",
        "http://100.128.0.1:8080/v1",
        "https://gateway.example.com/openai/v1",
    ])
    def test_keyed_auto_public_and_outside_cgnat_infers_proxy(self, monkeypatch, base_url):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url=base_url,
                endpoint_kind="auto",
                api_key="sk-remote-synthetic",
                is_enabled=True,
            )
        ])
        chat_url = f"{base_url}/chat/completions"
        assert model_context._configured_endpoint_kind(chat_url) == "proxy"
        assert is_local_endpoint(chat_url) is False
        assert model_context.should_probe_local_context(chat_url) is False

    @pytest.mark.parametrize("base_url", [
        "https://remote-ollama.example.com:11434/v1",
        "https://ollama.example.com/v1",
    ])
    def test_keyed_auto_ollama_carveout_remains_auto(self, monkeypatch, base_url):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url=base_url,
                endpoint_kind="auto",
                api_key="sk-ollama-synthetic",
                is_enabled=True,
            )
        ])
        assert model_context._configured_endpoint_kind(f"{base_url}/chat/completions") == "auto"

    def test_explicit_endpoint_kinds_remain_authoritative(self, monkeypatch):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://127.0.0.1:1234/v1",
                endpoint_kind="api",
                api_key="sk-local",
                is_enabled=True,
            ),
            types.SimpleNamespace(
                base_url="http://127.0.0.1:4000/v1",
                endpoint_kind="proxy",
                api_key="sk-proxy",
                is_enabled=True,
            ),
            types.SimpleNamespace(
                base_url="https://tunnel.example.com/v1",
                endpoint_kind="local",
                api_key="sk-tunnel",
                is_enabled=True,
            ),
        ])
        assert is_local_endpoint("http://127.0.0.1:1234/v1/chat/completions") is False
        assert model_context.should_probe_local_context("http://127.0.0.1:1234/v1/chat/completions") is False
        assert is_local_endpoint("http://127.0.0.1:4000/v1/chat/completions") is False
        assert model_context.should_probe_local_context("http://127.0.0.1:4000/v1/chat/completions") is False
        assert is_local_endpoint("https://tunnel.example.com/v1/chat/completions") is True
        assert model_context.should_probe_local_context("https://tunnel.example.com/v1/chat/completions") is True


class TestServingBase:
    @pytest.mark.parametrize(("url", "expected"), [
        ("http://127.0.0.1:1234", "http://127.0.0.1:1234"),
        ("http://127.0.0.1:1234/", "http://127.0.0.1:1234"),
        ("http://127.0.0.1:1234/v1", "http://127.0.0.1:1234"),
        ("http://127.0.0.1:1234/v1/chat/completions", "http://127.0.0.1:1234"),
        ("http://[::1]:1234/v1/chat/completions", "http://[::1]:1234"),
        ("http://[::1]:1234", "http://[::1]:1234"),
        ("http://[fd00::1]:1234/v1/chat/completions", "http://[fd00::1]:1234"),
        ("http://127.0.0.1:8080/lmstudio/v1/chat/completions", "http://127.0.0.1:8080/lmstudio"),
        ("http://127.0.0.1:8080/v1-proxy/v1/chat/completions", "http://127.0.0.1:8080/v1-proxy"),
        ("http://127.0.0.1:8080/v1-proxy", "http://127.0.0.1:8080/v1-proxy"),
    ])
    def test_serving_base_preserves_host_ipv6_and_proxy_prefix(self, url, expected):
        assert model_context._serving_base(url) == expected


class TestLmStudioContextProbing:
    def setup_method(self):
        model_context._context_cache.clear()
        model_context._recent_context_cache.clear()
        model_context._catalog_ctx_cache.clear()

    def _install_local_routes(self, monkeypatch, routes):
        from tests.helpers.outbound_fakes import route_safe_requests_to_patched_httpx

        route_safe_requests_to_patched_httpx(monkeypatch)
        calls = []

        def fake_get(url, *args, **kwargs):
            calls.append((url, dict(kwargs)))
            for suffix, handler in routes.items():
                if url.endswith(suffix):
                    if isinstance(handler, Exception):
                        raise handler
                    return handler(kwargs) if callable(handler) else handler
            return _FakeResp({}, ok=False)

        monkeypatch.setattr(model_context.httpx, "get", fake_get)
        return calls

    @pytest.mark.parametrize("loaded_ctx", [32768, 262144])
    def test_v1_loaded_context_beats_known_table_in_both_directions(self, monkeypatch, caplog, loaded_ctx):
        import logging

        caplog.set_level(logging.INFO)
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://100.64.10.5:1234/v1",
                endpoint_kind="auto",
                api_key="sk-local-lmstudio",
                is_enabled=True,
            )
        ])
        calls = self._install_local_routes(monkeypatch, {
            "/api/v1/models": _FakeResp({
                "models": [
                    {
                        "type": "llm",
                        "key": "qwen/qwen3-35b-a3b",
                        "max_context_length": 262144,
                        "loaded_instances": [
                            {"id": "qwen/qwen3-35b-a3b", "config": {"context_length": loaded_ctx}},
                        ],
                    }
                ]
            }),
        })
        endpoint = "http://100.64.10.5:1234/v1/chat/completions"
        ctx, known = model_context.get_context_length_known(endpoint, "qwen3-35b-a3b")
        assert (ctx, known) == (loaded_ctx, True)
        assert f"LM Studio /api/v1/models reports loaded_context_length={loaded_ctx} for qwen3-35b-a3b" in caplog.text
        assert not any(url.endswith("/api/v0/models") for url, _ in calls)

    def test_v1_unloaded_model_skips_v0_and_does_not_use_max_context(self, monkeypatch):
        calls = self._install_local_routes(monkeypatch, {
            "/api/v1/models": _FakeResp({
                "models": [
                    {
                        "key": "mystery-local-model",
                        "max_context_length": 262144,
                        "loaded_instances": [],
                    }
                ]
            }),
            "/api/v0/models": _FakeResp({
                "data": [{"id": "mystery-local-model", "state": "loaded", "loaded_context_length": 65536}]
            }),
            "/v1/models": _FakeResp({"data": [{"id": "mystery-local-model"}]}),
        })
        ctx, known = model_context.get_context_length_known("http://127.0.0.1:1234/v1/chat/completions", "mystery-local-model")
        assert (ctx, known) == (model_context.DEFAULT_CONTEXT, False)
        assert not any(url.endswith("/api/v0/models") for url, _ in calls)

    def test_v1_unrelated_unloaded_entry_still_probes_v0(self, monkeypatch, caplog):
        import logging

        caplog.set_level(logging.INFO)
        calls = self._install_local_routes(monkeypatch, {
            "/api/v1/models": _FakeResp({
                "models": [{"key": "other-model", "loaded_instances": []}]
            }),
            "/api/v0/models": _FakeResp({
                "data": [
                    {
                        "id": "qwen3-35b-a3b",
                        "state": "loaded",
                        "loaded_context_length": 100000,
                        "max_context_length": 131072,
                    }
                ]
            }),
        })
        ctx, known = model_context.get_context_length_known("http://127.0.0.1:1234/v1/chat/completions", "qwen3-35b-a3b")
        assert (ctx, known) == (100000, True)
        assert any(url.endswith("/api/v0/models") for url, _ in calls)
        assert "LM Studio /api/v0/models reports loaded_context_length=100000 for qwen3-35b-a3b" in caplog.text

    def test_v0_fallback_when_v1_is_404_ignores_not_loaded_and_max_context(self, monkeypatch):
        self._install_local_routes(monkeypatch, {
            "/api/v0/models": _FakeResp({
                "data": [
                    {
                        "id": "not-loaded-model",
                        "state": "not-loaded",
                        "max_context_length": 262144,
                        "loaded_context_length": 65536,
                    },
                    {
                        "id": "qwen3-35b-a3b",
                        "state": "loaded",
                        "max_context_length": 262144,
                        "loaded_context_length": 49152,
                    },
                ]
            }),
        })
        endpoint = "http://127.0.0.1:1234/v1/chat/completions"
        assert model_context.get_context_length_known(endpoint, "qwen3-35b-a3b") == (49152, True)
        assert model_context.get_context_length_known(endpoint, "not-loaded-model") == (model_context.DEFAULT_CONTEXT, False)

    def test_llamacpp_slots_and_props_take_precedence_over_lmstudio(self, monkeypatch):
        calls = self._install_local_routes(monkeypatch, {
            "/slots": _FakeResp([{"n_ctx": 16384}]),
            "/api/v1/models": _FakeResp({
                "models": [{"key": "local-model", "loaded_instances": [{"config": {"context_length": 32768}}]}]
            }),
        })
        assert model_context.get_context_length("http://127.0.0.1:8080/v1/chat/completions", "local-model") == 16384
        assert [url.rsplit("/", 1)[-1] for url, _ in calls] == ["slots"]

        model_context._recent_context_cache.clear()
        calls_props = self._install_local_routes(monkeypatch, {
            "/props": _FakeResp({"default_generation_settings": {"n_ctx": 12288}}),
            "/api/v1/models": _FakeResp({
                "models": [{"key": "local-model", "loaded_instances": [{"config": {"context_length": 32768}}]}]
            }),
        })
        assert model_context.get_context_length("http://127.0.0.1:8080/v1/chat/completions", "local-model") == 12288
        assert [url.rsplit("/", 1)[-1] for url, _ in calls_props] == ["slots", "props"]

    def test_keyed_tailscale_lmstudio_is_not_permanently_cached_and_observes_reload(self, monkeypatch):
        now = [100.0]
        loaded = [32768]
        monkeypatch.setattr(model_context.time, "monotonic", lambda: now[0])
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://100.64.20.9:1234/v1",
                endpoint_kind="auto",
                api_key="sk-tailscale",
                is_enabled=True,
            )
        ])
        self._install_local_routes(monkeypatch, {
            "/api/v1/models": lambda _kw: _FakeResp({
                "models": [
                    {
                        "key": "qwen3-35b-a3b",
                        "loaded_instances": [{"id": "qwen3-35b-a3b", "config": {"context_length": loaded[0]}}],
                    }
                ]
            }),
        })
        endpoint = "http://100.64.20.9:1234/v1/chat/completions"
        assert model_context.get_context_length(endpoint, "qwen3-35b-a3b") == 32768
        assert model_context._context_cache == {}
        loaded[0] = 65536
        now[0] += model_context._RECENT_CONTEXT_SECONDS + 1.0
        assert model_context.get_context_length(endpoint, "qwen3-35b-a3b") == 65536

    def test_keyed_ipv6_ula_lmstudio_probes_loaded_context(self, monkeypatch):
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://[fd00::1]:1234/v1",
                endpoint_kind="auto",
                api_key="sk-ula",
                is_enabled=True,
            )
        ])
        self._install_local_routes(monkeypatch, {
            "/api/v1/models": _FakeResp({
                "models": [
                    {
                        "key": "qwen3-35b-a3b",
                        "loaded_instances": [{"id": "qwen3-35b-a3b", "config": {"context_length": 24576}}],
                    }
                ]
            }),
        })
        endpoint = "http://[fd00::1]:1234/v1/chat/completions"
        assert model_context.get_context_length_known(endpoint, "qwen3-35b-a3b") == (24576, True)
        assert model_context._context_cache == {}

    def test_fast_fail_on_connect_error_skips_v0(self, monkeypatch):
        import httpx

        calls = self._install_local_routes(monkeypatch, {
            "/api/v1/models": httpx.ConnectError("reset"),
            "/api/v0/models": _FakeResp({"data": [{"id": "qwen3-35b-a3b", "loaded_context_length": 32768}]}),
        })
        ctx, known = model_context.get_context_length_known("http://127.0.0.1:1234/v1/chat/completions", "qwen3-35b-a3b")
        assert (ctx, known) == (131072, True)
        assert not any(url.endswith("/api/v0/models") for url, _ in calls)

    def test_dropped_slots_and_props_timeout_fall_through_to_v1_models(self, monkeypatch):
        import httpx

        self._install_local_routes(monkeypatch, {
            "/slots": httpx.RemoteProtocolError("Server disconnected without sending a response"),
            "/v1/models": _FakeResp({"data": [{"id": "qwen3-35b-a3b", "context_length": 8192}]}),
        })
        assert model_context.get_context_length_known(
            "http://127.0.0.1:1234/v1/chat/completions", "qwen3-35b-a3b"
        ) == (8192, True)

        model_context._recent_context_cache.clear()
        calls = self._install_local_routes(monkeypatch, {
            "/props": httpx.ReadTimeout("slow /props"),
            "/v1/models": _FakeResp({"data": [{"id": "qwen3-35b-a3b", "context_length": 8192}]}),
        })
        assert model_context.get_context_length_known(
            "http://127.0.0.1:1234/v1/chat/completions", "qwen3-35b-a3b"
        ) == (8192, True)
        assert any(url.endswith("/v1/models") for url, _ in calls)
        assert not any(url.endswith("/api/v1/models") for url, _ in calls)

    def test_same_origin_headers_and_no_redirects_for_authenticated_local_probe(self, monkeypatch):
        calls = self._install_local_routes(monkeypatch, {
            "/api/v1/models": _FakeResp({
                "models": [
                    {
                        "key": "qwen3-35b-a3b",
                        "loaded_instances": [{"id": "qwen3-35b-a3b", "config": {"context_length": 32768}}],
                    }
                ]
            }),
        })
        headers = {"Authorization": "Bearer local-secret", "Content-Type": "application/json"}
        ctx = model_context.get_context_length(
            "http://127.0.0.1:1234/v1/chat/completions",
            "qwen3-35b-a3b",
            headers=headers,
        )
        assert ctx == 32768
        v1_calls = [kw for url, kw in calls if url.endswith("/api/v1/models")]
        assert len(v1_calls) == 1
        assert v1_calls[0]["headers"] == {"Authorization": "Bearer local-secret"}
        assert v1_calls[0]["follow_redirects"] is False
        assert model_context._scoped_probe_headers(
            "http://127.0.0.1:1234/v1/chat/completions",
            "http://evil.example:1234/api/v1/models",
            headers,
        ) is None

    @pytest.mark.asyncio
    async def test_regular_production_callers_pass_auth_headers_to_401_lmstudio(self, monkeypatch):
        from routes.chat_routes import _resolve_native_http_context_length
        from src import context_compactor, llm_core
        from src.agent_runtime.route_request import trim_route_request_messages

        endpoint = "http://127.0.0.1:1234/v1/chat/completions"
        model = "qwen3-35b-a3b"
        auth = {"Authorization": "Bearer lm-key-3535", "Content-Type": "application/json"}
        _install_endpoint_db(monkeypatch, [
            types.SimpleNamespace(
                base_url="http://127.0.0.1:1234/v1",
                endpoint_kind="auto",
                api_key="lm-key-3535",
                is_enabled=True,
            )
        ])

        def authed_v1(kwargs):
            hdrs = kwargs.get("headers") or {}
            if hdrs.get("Authorization") != "Bearer lm-key-3535":
                return _FakeResp({"error": "unauthorized"}, ok=False)
            return _FakeResp({
                "models": [
                    {
                        "key": "qwen/qwen3-35b-a3b",
                        "max_context_length": 262144,
                        "loaded_instances": [
                            {"id": "qwen/qwen3-35b-a3b", "config": {"context_length": 32768}},
                        ],
                    }
                ]
            })

        calls = self._install_local_routes(monkeypatch, {"/api/v1/models": authed_v1})

        # 1. trim_route_request_messages (used by prepare_provider_request)
        route_ctx: dict = {}
        trim_route_request_messages(
            endpoint,
            model,
            [{"role": "user", "content": "hello"}],
            last_user="hello",
            context_length=0,
            max_tokens=1024,
            client_runtime_context=None,
            route_context_lengths=route_ctx,
            get_setting=lambda _k, default=None: default,
            estimate_tokens=lambda _m: 10,
            message_text=lambda m: str(m.get("content") or ""),
            headers=auth,
        )
        assert route_ctx[(endpoint, model)] == 32768

        # 2. maybe_compact
        model_context._recent_context_cache.clear()
        sess = types.SimpleNamespace(
            id="s1", history=[], preserve_raw_history=False,
            endpoint_url=endpoint, model=model, headers=auth,
        )
        _, compact_ctx, _ = await context_compactor.maybe_compact(
            sess, endpoint, model, [{"role": "user", "content": "hi"}], headers=auth, owner="tester"
        )
        assert compact_ctx == 32768

        # 3. _resolve_native_http_context_length
        model_context._recent_context_cache.clear()
        assert _resolve_native_http_context_length(sess) == 32768

        # 4. stream_llm_with_fallback warms cache with headers and shares it with factory
        model_context._recent_context_cache.clear()
        calls.clear()
        factory_seen: dict = {}

        def factory(_i, url, mdl, hdrs):
            factory_seen["ctx"] = model_context.budget_context_for_model(url, mdl, headers=hdrs)
            return {"messages": [{"role": "user", "content": "hi"}]}

        async def fake_stream(url, mdl, msgs, **kw):
            yield 'data: {"delta": "ok"}\n\n'
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
        chunks = [
            chunk
            async for chunk in llm_core.stream_llm_with_fallback(
                [(endpoint, model, auth)],
                [{"role": "user", "content": "hi"}],
                candidate_request_factory=factory,
            )
        ]
        assert chunks
        assert factory_seen["ctx"] == 32768
        # Warm-up populated the exact same header-fingerprinted cache key so
        # neither factory nor output-budget fitting had to re-probe /api/v1/models.
        v1_hits = [url for url, _ in calls if url.endswith("/api/v1/models")]
        assert len(v1_hits) == 1
