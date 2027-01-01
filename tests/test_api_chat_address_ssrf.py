"""The client for model servers reaches private addresses only on hosts that the operator named.

``/api/v1/chat`` takes a public address from the request and keeps it in the chat, where
compacting, rewriting and others use it later. By then its name can lead somewhere else.
"""
import http.server
import socket
import threading

import httpcore
import httpx
import pytest

from src import endpoint_resolver, llm_core, model_context, settings, url_safety
from tests.helpers.database import isolated_session_database

URL = "https://direct.example/v1/chat/completions"
PUBLIC, PRIVATE, LOOPBACK = "93.184.215.14", "10.0.0.5", "127.0.0.1"


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """Model endpoints in a real database, names that lead where the test says, and no network."""
    with isolated_session_database(tmp_path) as (manager, database):
        monkeypatch.setattr(endpoint_resolver, "SessionLocal", database.SessionLocal)
        monkeypatch.setattr(settings, "load_settings", lambda: {})
        connections = []

        async def connect(self, host, port, **options):
            connections.append(host)
            raise httpcore.ConnectError("no network in this test")

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)

        def lead_to(address):
            monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *args, **options: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 443))])

        def register(base_url, ep_id="ep"):
            with database.SessionLocal() as db:
                db.add(database.ModelEndpoint(id=ep_id, name=ep_id, base_url=base_url, is_enabled=True))
                db.commit()

        manager.lead_to, manager.register, manager.connections = lead_to, register, connections
        yield manager


async def _ask(url):
    async with llm_core._new_http_client() as client:
        await client.post(url, json={})


@pytest.mark.parametrize("address", [PRIVATE, LOOPBACK])
@pytest.mark.parametrize("url", [URL, "https://b\u00fccher.example/v1/chat/completions"], ids=["ascii", "international"])
async def test_a_name_that_nobody_set_up_leads_to_no_private_address(servers, monkeypatch, url, address):
    monkeypatch.setenv("LLM_HOSTS", "not-direct.example, direct.example.org")
    host = httpx.URL(url).raw_host.decode("ascii")
    # Any account can write this one, for its own mailbox.
    monkeypatch.setattr(settings, "load_settings", lambda: {"email_writing_styles_by_account": {"a1": f"See https://{host}/"}})
    servers.register("https://sub.direct.example/v1")
    servers.create_session("s1", "API Chat", url, "m1", owner="alice")
    servers.lead_to(address)

    with pytest.raises(url_safety.OutboundAddressBlocked):
        await _ask(url)
    assert servers.connections == []


@pytest.mark.parametrize(("setup", "url", "address"), [
    ("nothing", URL, PUBLIC),
    ("endpoint", URL, PRIVATE),
    ("environment", URL, PRIVATE),
    ("settings", URL, PRIVATE),
    ("nothing", "http://localhost:11434/v1/chat/completions", LOOPBACK),
    ("nothing", "http://host.docker.internal:11434/v1/chat/completions", PRIVATE),
    ("nothing", "http://10.0.0.5:8000/v1/chat/completions", PRIVATE),
], ids=["public", "endpoint", "environment", "settings", "local name", "docker", "address"])
async def test_other_model_servers_connect_as_before(servers, monkeypatch, setup, url, address):
    if setup == "endpoint":
        servers.register("https://Direct.example/v1")
    elif setup == "environment":
        monkeypatch.setenv("ODYSSEUS_EDITOR_AGENT_BASES", "http://gpu.example:8000/v1,https://direct.example/v1")
    elif setup == "settings":
        monkeypatch.setattr(settings, "load_settings", lambda: {"editor_agent_base_url": "https://direct.example:8000/v1"})
    servers.lead_to(address)

    with pytest.raises(httpx.ConnectError):
        await _ask(url)
    assert servers.connections == [address]


@pytest.mark.parametrize("registered", [False, True])
def test_helper_requests_follow_the_same_rule(servers, monkeypatch, registered):
    """The size of the context and the kind of server are asked before the model."""
    url = "https://direct.example:11434/v1/chat/completions"
    if registered:
        servers.register("https://direct.example:11434/v1")
    servers.lead_to(PRIVATE)
    asked = []
    real_safe = url_safety.safe_httpx_request

    def fake_safe(method, address, **options):
        asked.append((method, address, options.get("private_hosts")))
        assert options.get("private_hosts") is endpoint_resolver.is_known_model_host
        host = httpx.URL(address).raw_host.decode("ascii")
        if not endpoint_resolver.is_known_model_host(host):
            raise url_safety.OutboundAddressBlocked("private host blocked")
        return httpx.Response(200, json={"data": [{"id": "m1", "context_length": 4096}], "version": "1"})

    monkeypatch.setattr(url_safety, "safe_httpx_request", fake_safe)
    monkeypatch.setattr(model_context, "_context_cache", {})
    monkeypatch.setattr(model_context, "_recent_context_cache", {})
    assert real_safe is not fake_safe

    if registered:
        llm_core._identify_ollama(url)
        assert model_context.get_context_length(url, "m1") == 4096
        assert [httpx.URL(address).path for _, address, _ in asked] == ["/api/version", "/v1/models"]
    else:
        with pytest.raises(url_safety.OutboundAddressBlocked):
            llm_core._identify_ollama(url)
        assert model_context.get_context_length(url, "m1") == model_context.DEFAULT_CONTEXT
        assert [httpx.URL(address).path for _, address, _ in asked] == ["/api/version", "/v1/models"]


@pytest.mark.parametrize("address", [PRIVATE, LOOPBACK])
def test_sync_model_helpers_block_unregistered_private_hosts(servers, monkeypatch, address):
    url = "https://rebind.example/v1/chat/completions"
    models_url = "https://rebind.example/v1/models"
    servers.lead_to(address)
    sync_connections = []

    def sync_connect(self, host, port, **options):
        sync_connections.append(host)
        raise httpcore.ConnectError("no network in this test")

    monkeypatch.setattr(url_safety.SafeOutboundBackend, "connect_tcp", url_safety.SafeOutboundBackend.connect_tcp)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", sync_connect, raising=False)
    monkeypatch.setattr(url_safety, "socket", socket)
    monkeypatch.delenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", raising=False)

    with pytest.raises(url_safety.OutboundAddressBlocked):
        llm_core.httpx_get_kimi_aware(models_url, {})
    with pytest.raises(url_safety.OutboundAddressBlocked):
        llm_core.httpx_post_kimi_aware(url, {}, json={})
    assert llm_core.list_model_ids(url) == []
    assert sync_connections == []


def test_sync_model_helpers_allow_registered_private_host(servers, monkeypatch):
    url = "https://direct.example/v1/chat/completions"
    servers.register("https://direct.example/v1")
    servers.lead_to(PRIVATE)
    monkeypatch.delenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", raising=False)

    attempted = []
    real_socket = socket.socket

    class _NoNetSocket:
        def __init__(self, *args, **kwargs):
            pass

        def settimeout(self, timeout):
            pass

        def connect(self, sockaddr):
            attempted.append(sockaddr[0])
            raise OSError("no network in this test")

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", _NoNetSocket)
    with pytest.raises(httpx.ConnectError):
        llm_core.httpx_post_kimi_aware(url, {}, json={})
    assert attempted == [PRIVATE]
    assert real_socket is not _NoNetSocket


@pytest.mark.parametrize("address, models", [(LOOPBACK, ["m1"]), ("169.254.169.254", [])], ids=["private", "metadata"])
def test_an_administrator_can_probe_a_private_name_before_it_is_saved(servers, monkeypatch, address, models):
    """Test and Add ask a server that is in no setting yet. Only that request may reach it."""
    from routes import model_routes

    class ModelServer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"data": [{"id": "m1"}]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    monkeypatch.delenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", raising=False)
    with http.server.ThreadingHTTPServer((LOOPBACK, 0), ModelServer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            servers.lead_to(address)
            base = f"http://gpubox:{server.server_port}/v1"
            assert model_routes._probe_endpoint(base, timeout=2) == models
            with pytest.raises(url_safety.OutboundAddressBlocked):
                llm_core.httpx_get_kimi_aware(f"{base}/models", {}, timeout=2)
        finally:
            server.shutdown()


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
])
def test_get_from_model_server_blocks_metadata_targets(servers, monkeypatch, target):
    monkeypatch.delenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", raising=False)
    servers.lead_to("169.254.169.254")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("raw httpx.get must not be called"))
    with pytest.raises((ValueError, url_safety.OutboundAddressBlocked)):
        endpoint_resolver.get_from_model_server(target)


def test_get_from_model_server_honors_block_private_for_registered_host(servers, monkeypatch):
    url = "https://direct.example/v1/models"
    servers.register("https://direct.example/v1")
    servers.lead_to(PRIVATE)
    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "true")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("raw httpx.get must not be called"))

    with pytest.raises(url_safety.OutboundAddressBlocked):
        endpoint_resolver.get_from_model_server(url)


def test_is_known_model_host_and_get_tolerate_hostless_urls(servers):
    servers.register("", ep_id="ep-empty")
    servers.register("/relative/path", ep_id="ep-rel")
    assert endpoint_resolver.is_known_model_host("unknown.example") is False
    assert endpoint_resolver.is_known_model_host("") is False
    with pytest.raises(ValueError):
        endpoint_resolver.get_from_model_server("")


def test_outbound_fake_consumes_private_hosts_without_weakening_production(servers, monkeypatch):
    from tests.helpers.outbound_fakes import route_safe_requests_to_patched_httpx

    url = "https://unregistered.example/v1/models"
    servers.lead_to(PRIVATE)
    monkeypatch.delenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", raising=False)
    with pytest.raises(url_safety.OutboundAddressBlocked):
        endpoint_resolver.get_from_model_server(url)

    seen = []

    def fake_get(target, **kwargs):
        assert "private_hosts" not in kwargs
        seen.append(("GET", target))
        return httpx.Response(200, json={"data": []})

    def fake_post(target, **kwargs):
        assert "private_hosts" not in kwargs
        seen.append(("POST", target))
        return httpx.Response(200, json={})

    route_safe_requests_to_patched_httpx(monkeypatch)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)

    assert url_safety.safe_httpx_request(
        "GET", url, private_hosts=endpoint_resolver.is_known_model_host
    ).status_code == 200
    assert url_safety.safe_httpx_request(
        "POST", url, private_hosts=endpoint_resolver.is_known_model_host
    ).status_code == 200
    assert seen == [("GET", url), ("POST", url)]
