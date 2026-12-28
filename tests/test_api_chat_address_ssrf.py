"""The client for model servers reaches private addresses only on hosts that the operator named.

``/api/v1/chat`` takes a public address from the request and keeps it in the chat, where
compacting, rewriting and others use it later. By then its name can lead somewhere else.
"""
import socket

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

        def register(base_url):
            with database.SessionLocal() as db:
                db.add(database.ModelEndpoint(id="ep", name="ep", base_url=base_url, is_enabled=True))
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
    monkeypatch.setattr(httpx, "get", lambda address, **options: asked.append(address) or httpx.Response(
        200, json={"data": [{"id": "m1", "context_length": 4096}], "version": "1"}))
    monkeypatch.setattr(model_context, "_context_cache", {})
    monkeypatch.setattr(model_context, "_recent_context_cache", {})

    if registered:
        llm_core._identify_ollama(url)
        assert model_context.get_context_length(url, "m1") == 4096
        assert [httpx.URL(address).path for address in asked] == ["/api/version", "/v1/models"]
    else:
        with pytest.raises(url_safety.OutboundAddressBlocked):
            llm_core._identify_ollama(url)
        assert model_context.get_context_length(url, "m1") == model_context.DEFAULT_CONTEXT
        assert asked == []
