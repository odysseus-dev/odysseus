"""Turn-preparation context window resolution and its compact-runtime use."""
import asyncio
import json

import httpx
import pytest

import src.model_context as model_context
from src.agent_runtime import context_resolution as cr
from src.agent_runtime.context_resolution import (
    ContextEvidence,
    ContextObservation,
    UNRESOLVED_CONTEXT,
    combine_observations,
    resolve_effective_context,
)

REMOTE = "http://provider.test/v1/chat/completions"
LOCAL = "http://127.0.0.1:8080/v1/chat/completions"
AUTH = {"Authorization": "Bearer secret-token", "Content-Type": "application/json"}
_REAL_SHOULD_PROBE_LOCAL_CONTEXT = model_context.should_probe_local_context

# Opt out of the conftest guard; every test here installs a fake HTTP client.
CONTEXT_PROBE_NETWORK = True


def _obs(evidence, value, source="test"):
    return ContextObservation(evidence, value, source)


class _Response:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeNetwork:
    """Records metadata calls at the resolver's transport boundary."""

    def __init__(self, routes=None, *, get_delay=0.0, get_error=None):
        self.routes = routes or {}
        self.get_delay = get_delay
        self.get_error = get_error
        self.calls = []
        self.client_kwargs = []

    def client_factory(self):
        network = self

        class Client:
            def __init__(self, **kwargs):
                network.client_kwargs.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                network.calls.append(("get", url, dict(headers or {})))
                if network.get_delay:
                    await asyncio.sleep(network.get_delay)
                if network.get_error is not None:
                    raise network.get_error
                for suffix, response in network.routes.items():
                    if url.endswith(suffix):
                        return response
                return _Response(404, None)

        return Client


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    cr.clear_probe_cache()
    monkeypatch.setattr(model_context, "should_probe_local_context", lambda url: "127.0.0.1" in url)
    # The real URL builder may resolve hosts; these tests stay off the network.
    monkeypatch.setattr(
        "src.endpoint_resolver.build_models_url", lambda base: base.split("/v1")[0] + "/v1/models",
    )
    monkeypatch.setattr("src.endpoint_resolver.resolve_url", lambda url: url)
    yield
    cr.clear_probe_cache()


def _install(monkeypatch, network):
    monkeypatch.setattr(cr.httpx, "AsyncClient", network.client_factory())

    def legacy_get(url, *args, **kwargs):
        # The legacy model_context probe is synchronous; record it so a
        # terminal-metrics probe through that path is caught as well.
        network.calls.append(("sync_get", url, dict(kwargs.get("headers") or {})))
        return _Response(404, None)

    monkeypatch.setattr(cr.httpx, "get", legacy_get)
    return network


def _catalog(model, **fields):
    return _Response(200, {"data": [{"id": model, **fields}]})


# ---------------------------------------------------------------------------
# Pure combination rules
# ---------------------------------------------------------------------------

def test_operator_declared_window_replaces_known_table_without_contradiction():
    resolution = combine_observations([
        _obs(ContextEvidence.KNOWN_TABLE, 128000),
        _obs(ContextEvidence.OPERATOR_DECLARED, 200000),
    ])
    assert resolution.effective == 200000
    assert resolution.evidence is ContextEvidence.OPERATOR_DECLARED
    assert not resolution.mismatch


def test_operator_declared_window_caps_measured_window():
    resolution = combine_observations([
        _obs(ContextEvidence.PROVIDER_ADVERTISED, 131072),
        _obs(ContextEvidence.OPERATOR_DECLARED, 32768),
    ])
    assert (resolution.effective, resolution.evidence) == (32768, ContextEvidence.OPERATOR_DECLARED)
    # A tighter declared transport limit is a cap, not a contradiction.
    assert not resolution.mismatch


def test_operator_declaration_above_provider_is_contradiction_and_provider_wins():
    resolution = combine_observations([
        _obs(ContextEvidence.PROVIDER_ADVERTISED, 8192),
        _obs(ContextEvidence.OPERATOR_DECLARED, 32768),
    ])
    assert (resolution.effective, resolution.evidence) == (8192, ContextEvidence.PROVIDER_ADVERTISED)
    assert resolution.mismatch
    assert {c.evidence for c in (resolution.conflicts[0].first, resolution.conflicts[0].second)} == {
        ContextEvidence.PROVIDER_ADVERTISED, ContextEvidence.OPERATOR_DECLARED,
    }


def test_provider_advertised_beats_known_table_and_disagreement_is_visible():
    resolution = combine_observations([
        _obs(ContextEvidence.PROVIDER_ADVERTISED, 8192),
        _obs(ContextEvidence.KNOWN_TABLE, 131072),
    ])
    # The legacy probe takes max(api, table) for cloud endpoints. A static
    # table is weaker evidence and must not override the provider silently.
    assert (resolution.effective, resolution.evidence) == (8192, ContextEvidence.PROVIDER_ADVERTISED)
    assert resolution.mismatch


def test_runtime_confirmed_beats_provider_advertised_and_records_mismatch():
    resolution = combine_observations([
        _obs(ContextEvidence.PROVIDER_ADVERTISED, 32768),
        _obs(ContextEvidence.RUNTIME_CONFIRMED, 16384),
    ])
    assert (resolution.effective, resolution.evidence) == (16384, ContextEvidence.RUNTIME_CONFIRMED)
    assert resolution.mismatch


def test_no_evidence_is_unknown_zero_not_a_default():
    resolution = combine_observations([])
    assert resolution.effective == 0
    assert resolution.evidence is ContextEvidence.UNKNOWN
    assert resolution.budget_limit == 0


def test_runtime_limit_observation_is_pure_and_lowers_effective_window():
    base = combine_observations([_obs(ContextEvidence.PROVIDER_ADVERTISED, 8192)])
    updated = base.observe_runtime_limit(4096)
    assert (updated.effective, updated.evidence, updated.source) == (
        4096, ContextEvidence.RUNTIME_CONFIRMED, "provider_rejection",
    )
    assert updated.mismatch
    assert base.observe_runtime_limit(None) is base
    assert base.observe_runtime_limit(0) is base


# ---------------------------------------------------------------------------
# Provider probe
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_provider_advertised_window_uses_turn_credentials(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _catalog("acme-model", max_model_len=8192)}))
    resolution = await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        8192, ContextEvidence.PROVIDER_ADVERTISED, "models_catalog",
    )
    assert resolution.provider_io and not resolution.cached
    [(kind, url, headers)] = network.calls
    assert kind == "get" and url.endswith("/models")
    assert headers == {"Authorization": "Bearer secret-token"}


@pytest.mark.asyncio
async def test_credentials_are_not_forwarded_to_another_origin(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _catalog("acme-model", max_model_len=8192)}))
    monkeypatch.setattr(
        "src.endpoint_resolver.build_models_url", lambda base: "http://catalog.elsewhere.test/v1/models",
    )
    await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert network.calls[0][2] == {}


@pytest.mark.asyncio
async def test_credentials_follow_the_resolved_provider_host(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _catalog("acme-model", max_model_len=8192)}))
    monkeypatch.setattr(
        "src.endpoint_resolver.build_models_url", lambda base: "http://100.64.0.9/v1/models",
    )
    monkeypatch.setattr(
        "src.endpoint_resolver.resolve_url", lambda url: url.replace("provider.test", "100.64.0.9"),
    )
    await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert network.calls[0][2] == {"Authorization": "Bearer secret-token"}


@pytest.mark.asyncio
async def test_slow_url_resolution_is_bounded_by_the_probe_deadline(monkeypatch):
    import time as _time

    _install(monkeypatch, _FakeNetwork())

    def slow_models_url(base):
        _time.sleep(0.5)
        return base.split("/v1")[0] + "/v1/models"

    monkeypatch.setattr("src.endpoint_resolver.build_models_url", slow_models_url)
    loop = asyncio.get_running_loop()
    started = loop.time()
    resolution = await resolve_effective_context(REMOTE, "gpt-4o", deadline_seconds=0.05)
    assert loop.time() - started < 0.4
    assert resolution.probe_errors == ("deadline_exceeded",)
    assert resolution.evidence is ContextEvidence.KNOWN_TABLE


@pytest.mark.asyncio
async def test_known_table_fallback_when_provider_lists_no_window(monkeypatch):
    _install(monkeypatch, _FakeNetwork({"/models": _catalog("gpt-4o-mini")}))
    resolution = await resolve_effective_context(REMOTE, "gpt-4o-mini", headers=AUTH)
    assert (resolution.effective, resolution.evidence) == (128000, ContextEvidence.KNOWN_TABLE)
    assert "models:no_window_listed" in resolution.probe_errors


@pytest.mark.asyncio
async def test_unavailable_metadata_and_unknown_model_is_unknown(monkeypatch):
    _install(monkeypatch, _FakeNetwork({"/models": _Response(503, None)}))
    resolution = await resolve_effective_context(REMOTE, "mystery-model", headers=AUTH)
    assert resolution.evidence is ContextEvidence.UNKNOWN
    assert resolution.effective == 0
    assert resolution.probe_errors == ("models:http_503",)


@pytest.mark.asyncio
async def test_rejected_credentials_are_reported_without_leaking_them(monkeypatch):
    _install(monkeypatch, _FakeNetwork({"/models": _Response(401, None)}))
    resolution = await resolve_effective_context(REMOTE, "gpt-4o", headers=AUTH)
    assert resolution.evidence is ContextEvidence.KNOWN_TABLE
    assert resolution.probe_errors == ("models:http_401",)
    assert "secret-token" not in json.dumps(resolution.to_dict())


@pytest.mark.asyncio
async def test_provider_timeout_is_bounded_and_falls_back(monkeypatch):
    _install(monkeypatch, _FakeNetwork(get_delay=5.0))
    loop = asyncio.get_running_loop()
    started = loop.time()
    resolution = await resolve_effective_context(
        REMOTE, "gpt-4o", headers=AUTH, deadline_seconds=0.05,
    )
    assert loop.time() - started < 1.0
    assert "deadline_exceeded" in resolution.probe_errors
    assert (resolution.effective, resolution.evidence) == (128000, ContextEvidence.KNOWN_TABLE)


@pytest.mark.asyncio
async def test_provider_transport_failure_never_raises(monkeypatch):
    _install(monkeypatch, _FakeNetwork(get_error=httpx.ConnectError("refused")))
    resolution = await resolve_effective_context(
        REMOTE, "mystery-model", client_runtime_context={"model_context_window": 16384},
    )
    assert resolution.probe_errors == ("models:transport_error",)
    assert (resolution.effective, resolution.evidence) == (16384, ContextEvidence.OPERATOR_DECLARED)


@pytest.mark.asyncio
async def test_local_runtime_confirmed_slots_and_provider_mismatch(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({
        "/slots": _Response(200, [{"n_ctx": 16384}]),
        "/models": _catalog("local-model", max_model_len=32768),
    }))
    resolution = await resolve_effective_context(LOCAL, "local-model")
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        16384, ContextEvidence.RUNTIME_CONFIRMED, "llamacpp_slots",
    )
    assert resolution.mismatch
    assert [url.rsplit("/", 1)[-1] for _, url, _ in network.calls] == ["slots", "models"]


@pytest.mark.asyncio
async def test_local_runtime_confirmed_props_when_slots_disabled(monkeypatch):
    _install(monkeypatch, _FakeNetwork({
        "/slots": _Response(501, None),
        "/props": _Response(200, {"default_generation_settings": {"n_ctx": 8192}}),
        "/models": _catalog("local-model"),
    }))
    resolution = await resolve_effective_context(LOCAL, "local-model")
    assert (resolution.effective, resolution.source) == (8192, "llamacpp_props")
    assert not resolution.mismatch


@pytest.mark.asyncio
async def test_remote_resolution_is_cached_per_credentials(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _catalog("acme-model", max_model_len=8192)}))
    first = await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    second = await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert first.effective == second.effective == 8192
    assert second.cached and not second.provider_io
    assert len(network.calls) == 1
    await resolve_effective_context(REMOTE, "acme-model", headers={"Authorization": "Bearer other"})
    assert len(network.calls) == 2


@pytest.mark.asyncio
async def test_failed_remote_probe_expires_sooner(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _Response(503, None)}))
    now = [1000.0]
    await resolve_effective_context(REMOTE, "acme-model", clock=lambda: now[0])
    await resolve_effective_context(REMOTE, "acme-model", clock=lambda: now[0])
    assert len(network.calls) == 1
    now[0] += cr.PROBE_FAILURE_TTL_SECONDS + 1
    await resolve_effective_context(REMOTE, "acme-model", clock=lambda: now[0])
    assert len(network.calls) == 2


@pytest.mark.asyncio
async def test_local_resolution_is_not_cached(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/slots": _Response(200, [{"n_ctx": 4096}])}))
    await resolve_effective_context(LOCAL, "local-model")
    await resolve_effective_context(LOCAL, "local-model")
    assert sum(1 for kind, url, _ in network.calls if url.endswith("/slots")) == 2


# ---------------------------------------------------------------------------
# Compact runtime integration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route_matches", [True, False])
async def test_compact_turn_uses_only_the_matching_context_budget(monkeypatch, tmp_path,
                                                                  context_probe_ledger, route_matches):
    from dataclasses import replace
    from types import SimpleNamespace
    from tests.test_canonical_execution_candidate import frames, request, run, script

    session = SimpleNamespace(id="candidate", owner="alice", history=[
        message
        for index in range(6)
        for message in (
            {"role": "user", "content": f"question {index}: " + "word " * 280},
            {"role": "assistant", "content": f"answer {index}: " + "word " * 280},
        )
    ])
    history_before = json.dumps(session.history)
    options = request(tmp_path, "wrapped", history_session=session, max_tokens=128, context_length=0)
    resolution = combine_observations([_obs(ContextEvidence.PROVIDER_ADVERTISED, 1024, "models_catalog")])
    options["context_resolution"] = replace(
        resolution, endpoint_url=options["endpoint_url"] if route_matches else "http://other.invalid",
        model=options["model"],
    )
    requests = script(monkeypatch, [frames(answer="Finished.")])
    await run(options, "wrapped")
    [provider] = requests
    messages = provider[0]["messages"]
    assert messages[-1]["content"] == options["messages"][-1]["content"]
    assert any("question 0:" in message["content"] for message in messages) is not route_matches
    if route_matches:
        assert model_context.estimate_tokens(messages[1:]) < 1024
    assert context_probe_ledger == []
    assert json.dumps(session.history) == history_before


# ---------------------------------------------------------------------------
# Credential scoping (adversarial)
# ---------------------------------------------------------------------------

def _models_at(monkeypatch, models_url, resolved=None):
    monkeypatch.setattr("src.endpoint_resolver.build_models_url", lambda base: models_url)
    monkeypatch.setattr(
        "src.endpoint_resolver.resolve_url", lambda url: url if resolved is None else resolved,
    )


async def _forwarded_headers(monkeypatch, endpoint_url, models_url, resolved=None):
    network = _install(monkeypatch, _FakeNetwork({"/models": _catalog("acme-model", max_model_len=8192)}))
    _models_at(monkeypatch, models_url, resolved)
    await resolve_effective_context(endpoint_url, "acme-model", headers=AUTH)
    [(kind, url, headers)] = network.calls
    assert url == models_url
    return headers


@pytest.mark.asyncio
@pytest.mark.parametrize("models_url", [
    "https://provider.test/v1/models",
    "https://PROVIDER.test:443/v1/models",
])
async def test_credentials_reach_the_configured_provider_origin(monkeypatch, models_url):
    headers = await _forwarded_headers(
        monkeypatch, "https://provider.test/v1/chat/completions", models_url,
    )
    assert headers == {"Authorization": "Bearer secret-token"}


@pytest.mark.asyncio
async def test_credentials_reach_only_the_server_resolved_form_of_the_provider(monkeypatch):
    endpoint = "http://gpu-box:8000/v1/chat/completions"
    resolved = "http://100.64.0.9:8000/v1/chat/completions"
    assert await _forwarded_headers(
        monkeypatch, endpoint, "http://100.64.0.9:8000/v1/models", resolved,
    ) == {"Authorization": "Bearer secret-token"}
    cr.clear_probe_cache()
    # The same address is not trusted when the server resolver did not
    # produce it for this endpoint.
    assert await _forwarded_headers(
        monkeypatch, endpoint, "http://100.64.0.9:8000/v1/models",
    ) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("models_url", [
    "http://provider.test/v1/models",               # scheme downgrade
    "https://provider.test:8443/v1/models",         # other port
    "https://provider.test.evil.example/v1/models", # lookalike host
    "https://evil.example/provider.test/v1/models", # host in path
    "https://provider.test@evil.example/v1/models", # host in userinfo
    "/v1/models",                                   # no origin at all
])
async def test_unrelated_models_url_receives_no_credentials(monkeypatch, models_url):
    assert await _forwarded_headers(
        monkeypatch, "https://provider.test/v1/chat/completions", models_url,
    ) == {}


@pytest.mark.asyncio
async def test_probe_client_never_follows_redirects(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({"/models": _Response(302, None)}))
    resolution = await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert network.client_kwargs and all(
        kwargs.get("follow_redirects") is False for kwargs in network.client_kwargs
    )
    assert resolution.probe_errors == ("models:http_302",)
    assert len(network.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    _FakeNetwork(get_error=httpx.ConnectError(
        "connect to https://user:pw-secret@provider.test/v1/models?api_key=query-secret failed")),
    _FakeNetwork(get_error=httpx.ReadTimeout("Bearer secret-token timed out")),
    _FakeNetwork({"/models": _Response(401, None)}),
    _FakeNetwork({"/models": _Response(200, ValueError("api_key=query-secret"))}),
    _FakeNetwork(get_error=RuntimeError("Authorization: Bearer secret-token")),
])
async def test_probe_errors_never_expose_credentials_or_urls(monkeypatch, caplog, failure):
    import logging

    caplog.set_level(logging.DEBUG)
    endpoint = "https://user:pw-secret@provider.test/v1/chat/completions?api_key=query-secret"
    _install(monkeypatch, failure)
    resolution = await resolve_effective_context(endpoint, "acme-model", headers=AUTH)
    assert resolution.probe_errors
    exposed = json.dumps(resolution.to_dict()) + caplog.text
    for secret in ("secret-token", "pw-secret", "query-secret", "provider.test", "Authorization"):
        assert secret not in exposed


@pytest.mark.asyncio
async def test_bound_endpoint_url_stays_out_of_repr_and_metrics(monkeypatch):
    _install(monkeypatch, _FakeNetwork({"/models": _Response(503, None)}))
    endpoint = "https://user:pw-secret@provider.test/v1/chat/completions?api_key=query-secret"
    resolution = await resolve_effective_context(endpoint, "acme-model", headers=AUTH)
    assert resolution.applies_to(endpoint, "acme-model")
    for rendered in (repr(resolution), str(resolution), json.dumps(resolution.to_dict())):
        assert "pw-secret" not in rendered and "query-secret" not in rendered


@pytest.mark.asyncio
async def test_probe_client_trusts_the_extra_ca_bundle(monkeypatch):
    model_trust = object()
    monkeypatch.setattr(cr, "llm_verify", lambda: model_trust)
    network = _install(monkeypatch, _FakeNetwork({"/models": _Response(404, None)}))
    await resolve_effective_context(REMOTE, "acme-model", headers=AUTH)
    assert network.client_kwargs and all(
        kwargs.get("verify") is model_trust for kwargs in network.client_kwargs
    )


# ---------------------------------------------------------------------------
# LM Studio native loaded-context probing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("loaded_ctx", [32768, 262144])
async def test_local_lmstudio_v1_runtime_confirmed_beats_known_table(monkeypatch, loaded_ctx):
    network = _install(monkeypatch, _FakeNetwork({
        "/api/v1/models": _Response(200, {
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
        "/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    resolution = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        loaded_ctx, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v1",
    )
    assert resolution.mismatch
    v1_calls = [(url, hdrs) for _, url, hdrs in network.calls if url.endswith("/api/v1/models")]
    assert len(v1_calls) == 1
    assert v1_calls[0][1] == {"Authorization": "Bearer secret-token"}
    assert not any(url.endswith("/api/v0/models") for _, url, _ in network.calls)
    assert all(kwargs.get("follow_redirects") is False for kwargs in network.client_kwargs)


@pytest.mark.asyncio
async def test_local_lmstudio_v0_fallback_when_v1_is_404(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({
        "/api/v0/models": _Response(200, {
            "object": "list",
            "data": [
                {
                    "id": "qwen3-35b-a3b",
                    "type": "llm",
                    "state": "loaded",
                    "max_context_length": 131072,
                    "loaded_context_length": 100000,
                }
            ],
        }),
        "/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    resolution = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        100000, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v0",
    )
    assert resolution.mismatch
    v0_calls = [(url, hdrs) for _, url, hdrs in network.calls if url.endswith("/api/v0/models")]
    assert len(v0_calls) == 1
    assert v0_calls[0][1] == {"Authorization": "Bearer secret-token"}


@pytest.mark.asyncio
async def test_local_lmstudio_unloaded_model_does_not_emit_max_context_and_skips_v0(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork({
        "/api/v1/models": _Response(200, {
            "models": [
                {
                    "type": "llm",
                    "key": "qwen3-35b-a3b",
                    "max_context_length": 262144,
                    "loaded_instances": [],
                }
            ]
        }),
        "/api/v0/models": _Response(200, {
            "data": [{"id": "qwen3-35b-a3b", "state": "loaded", "loaded_context_length": 49152}]
        }),
        "/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    resolution = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence) == (131072, ContextEvidence.KNOWN_TABLE)
    assert not any(url.endswith("/api/v0/models") for _, url, _ in network.calls)


@pytest.mark.asyncio
async def test_local_lmstudio_unrelated_unloaded_entry_still_probes_v0(monkeypatch):
    _install(monkeypatch, _FakeNetwork({
        "/api/v1/models": _Response(200, {
            "models": [{"key": "other-model", "loaded_instances": []}]
        }),
        "/api/v0/models": _Response(200, {
            "data": [{"id": "qwen3-35b-a3b", "state": "loaded", "loaded_context_length": 40960}]
        }),
        "/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    resolution = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        40960, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v0",
    )


@pytest.mark.asyncio
async def test_local_transport_error_fast_fails_without_probing_lmstudio(monkeypatch):
    network = _install(monkeypatch, _FakeNetwork(get_error=httpx.ConnectError("refused")))
    resolution = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence) == (131072, ContextEvidence.KNOWN_TABLE)
    assert len(network.calls) == 1
    assert network.calls[0][1].endswith("/slots")


@pytest.mark.asyncio
async def test_local_reverse_proxy_prefix_is_preserved_for_lmstudio_probe(monkeypatch):
    endpoint = "http://127.0.0.1:8080/v1-proxy/v1/chat/completions"
    network = _install(monkeypatch, _FakeNetwork({
        "/v1-proxy/api/v1/models": _Response(200, {
            "models": [
                {
                    "key": "qwen3-35b-a3b",
                    "loaded_instances": [{"id": "qwen3-35b-a3b", "config": {"context_length": 24576}}],
                }
            ]
        }),
        "/v1-proxy/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    monkeypatch.setattr(
        "src.endpoint_resolver.build_models_url",
        lambda base: "http://127.0.0.1:8080/v1-proxy/v1/models",
    )
    resolution = await resolve_effective_context(endpoint, "qwen3-35b-a3b", headers=AUTH)
    assert (resolution.effective, resolution.evidence, resolution.source) == (
        24576, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v1",
    )
    assert any(url == "http://127.0.0.1:8080/v1-proxy/api/v1/models" for _, url, _ in network.calls)


@pytest.mark.asyncio
async def test_keyed_tailscale_lmstudio_auto_endpoint_is_uncached_and_observes_reload(monkeypatch):
    import sys
    import types

    tailscale_base = "http://100.64.9.12:1234/v1"
    tailscale_chat = f"{tailscale_base}/chat/completions"

    class _Col:
        def __init__(self, name):
            self.name = name

        def __eq__(self, value):
            return ("eq", self.name, value)

    class _Ep:
        is_enabled = _Col("is_enabled")

    class _Q:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *conds):
            return self

        def all(self):
            return list(self.rows)

    class _Db:
        def __init__(self, rows):
            self.rows = rows

        def query(self, _model):
            return _Q(self.rows)

        def close(self):
            pass

    ep_row = types.SimpleNamespace(
        base_url=tailscale_base,
        endpoint_kind="auto",
        api_key="sk-tailscale-lmstudio",
        is_enabled=True,
    )
    fake_db_mod = types.ModuleType("core.database")
    fake_db_mod.ModelEndpoint = _Ep
    fake_db_mod.SessionLocal = lambda: _Db([ep_row])
    monkeypatch.setitem(sys.modules, "core.database", fake_db_mod)
    # Restore the real should_probe_local_context over the autouse fixture stub.
    monkeypatch.setattr(
        model_context, "should_probe_local_context", _REAL_SHOULD_PROBE_LOCAL_CONTEXT
    )

    loaded = [32768]

    class _DynamicNetwork(_FakeNetwork):
        def client_factory(self):
            network = self

            class Client:
                def __init__(self, **kwargs):
                    network.client_kwargs.append(kwargs)

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def get(self, url, headers=None):
                    network.calls.append(("get", url, dict(headers or {})))
                    if url.endswith("/api/v1/models"):
                        return _Response(200, {
                            "models": [
                                {
                                    "key": "qwen3-35b-a3b",
                                    "loaded_instances": [
                                        {"id": "qwen3-35b-a3b", "config": {"context_length": loaded[0]}},
                                    ],
                                }
                            ]
                        })
                    if url.endswith("/v1/models"):
                        return _catalog("qwen3-35b-a3b")
                    return _Response(404, None)

            return Client

    _install(monkeypatch, _DynamicNetwork())
    first = await resolve_effective_context(tailscale_chat, "qwen3-35b-a3b", headers=AUTH)
    assert (first.effective, first.evidence, first.source, first.cached) == (
        32768, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v1", False,
    )
    loaded[0] = 65536
    second = await resolve_effective_context(tailscale_chat, "qwen3-35b-a3b", headers=AUTH)
    assert (second.effective, second.evidence, second.source, second.cached) == (
        65536, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v1", False,
    )


@pytest.mark.asyncio
async def test_dropped_slots_and_props_timeout_still_read_v1_models(monkeypatch):
    class _SelectiveErrorNetwork(_FakeNetwork):
        def __init__(self, route_errors, routes):
            super().__init__(routes=routes)
            self.route_errors = route_errors

        def client_factory(self):
            network = self

            class Client:
                def __init__(self, **kwargs):
                    network.client_kwargs.append(kwargs)

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def get(self, url, headers=None):
                    network.calls.append(("get", url, dict(headers or {})))
                    for suffix, err in network.route_errors.items():
                        if url.endswith(suffix):
                            raise err
                    for suffix, response in network.routes.items():
                        if url.endswith(suffix):
                            return response
                    return _Response(404, None)

            return Client

    # Server drops unknown /slots with RemoteProtocolError, advertises 8192 on /v1/models.
    net1 = _install(monkeypatch, _SelectiveErrorNetwork(
        {"/slots": httpx.RemoteProtocolError("Server disconnected without sending a response")},
        {"/v1/models": _catalog("qwen3-35b-a3b", context_length=8192)},
    ))
    res1 = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (res1.effective, res1.evidence, res1.source) == (
        8192, ContextEvidence.PROVIDER_ADVERTISED, "models_catalog",
    )
    assert any(url.endswith("/v1/models") for _, url, _ in net1.calls)

    # /slots returns 404, /props times out, /v1/models advertises 8192.
    net2 = _install(monkeypatch, _SelectiveErrorNetwork(
        {"/props": httpx.ReadTimeout("slow /props")},
        {"/v1/models": _catalog("qwen3-35b-a3b", context_length=8192)},
    ))
    res2 = await resolve_effective_context(LOCAL, "qwen3-35b-a3b", headers=AUTH)
    assert (res2.effective, res2.evidence, res2.source) == (
        8192, ContextEvidence.PROVIDER_ADVERTISED, "models_catalog",
    )
    assert any(url.endswith("/v1/models") for _, url, _ in net2.calls)
    assert not any(url.endswith("/api/v1/models") for _, url, _ in net2.calls)


@pytest.mark.asyncio
async def test_keyed_ipv6_ula_lmstudio_auto_endpoint_is_probed_and_uncached(monkeypatch):
    import sys
    import types

    ula_base = "http://[fd00::1]:1234/v1"
    ula_chat = f"{ula_base}/chat/completions"

    class _Col:
        def __init__(self, name):
            self.name = name

        def __eq__(self, value):
            return ("eq", self.name, value)

    class _Ep:
        is_enabled = _Col("is_enabled")

    class _Q:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *conds):
            return self

        def all(self):
            return list(self.rows)

    class _Db:
        def __init__(self, rows):
            self.rows = rows

        def query(self, _model):
            return _Q(self.rows)

        def close(self):
            pass

    ep_row = types.SimpleNamespace(
        base_url=ula_base,
        endpoint_kind="auto",
        api_key="sk-ula-lmstudio",
        is_enabled=True,
    )
    fake_db_mod = types.ModuleType("core.database")
    fake_db_mod.ModelEndpoint = _Ep
    fake_db_mod.SessionLocal = lambda: _Db([ep_row])
    monkeypatch.setitem(sys.modules, "core.database", fake_db_mod)
    monkeypatch.setattr(
        model_context, "should_probe_local_context", _REAL_SHOULD_PROBE_LOCAL_CONTEXT
    )

    _install(monkeypatch, _FakeNetwork({
        "/api/v1/models": _Response(200, {
            "models": [
                {
                    "key": "qwen3-35b-a3b",
                    "loaded_instances": [
                        {"id": "qwen3-35b-a3b", "config": {"context_length": 24576}},
                    ],
                }
            ]
        }),
        "/v1/models": _catalog("qwen3-35b-a3b"),
    }))
    res = await resolve_effective_context(ula_chat, "qwen3-35b-a3b", headers=AUTH)
    assert (res.effective, res.evidence, res.source, res.cached) == (
        24576, ContextEvidence.RUNTIME_CONFIRMED, "lmstudio_api_v1", False,
    )
