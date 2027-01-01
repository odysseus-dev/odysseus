"""Regression: the reminder ntfy sender must run the same SSRF guard as the
webhook sender.

The webhook branch of dispatch_reminder validates its target with
src.url_safety.check_outbound_url before posting; the ntfy branch posted to
the integration's base_url with no check, so a base_url pointing at the cloud
metadata range (169.254.169.254) was fetched server-side — with the
integration's Authorization header attached — every time a reminder fired.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from routes.note_routes import dispatch_reminder


def _ntfy_integration(base_url):
    return [{
        "preset": "ntfy",
        "enabled": True,
        "base_url": base_url,
        "api_key": "secret-token",
        "name": "ntfy",
    }]


def _settings(**extra):
    return {
        "reminder_channel": "ntfy",
        "reminder_llm_synthesis": False,
        "reminder_ntfy_topic": "reminders",
        **extra,
    }


class _SpyAsyncClient:
    """Stands in for httpx.AsyncClient; records posts, returns success."""
    calls = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def post(self, url, **kw):
        _SpyAsyncClient.calls.append(url)
        resp = MagicMock()
        resp.is_success = True
        resp.status_code = 200
        return resp


def _dispatch():
    return asyncio.run(dispatch_reminder(
        "Title", "Body", note_id="", queue_browser=True,
        settings_override=_settings(),
    ))


def test_metadata_ip_ntfy_base_url_is_rejected_and_not_fetched():
    _SpyAsyncClient.calls = []
    with (
        patch("src.integrations.load_integrations",
              return_value=_ntfy_integration("http://169.254.169.254")),
        patch.object(httpx, "AsyncClient", _SpyAsyncClient),
    ):
        result = _dispatch()

    assert _SpyAsyncClient.calls == [], "metadata address must never be fetched"
    assert result["ntfy_sent"] is False
    assert "rejected" in result["ntfy_error"].lower()


def test_public_ntfy_base_url_still_sends():
    _SpyAsyncClient.calls = []
    with (
        # 93.184.216.34 is a public literal — no DNS resolution involved.
        patch("src.integrations.load_integrations",
              return_value=_ntfy_integration("http://93.184.216.34")),
        patch.object(httpx, "AsyncClient", _SpyAsyncClient),
    ):
        result = _dispatch()

    assert _SpyAsyncClient.calls == ["http://93.184.216.34/reminders"]
    assert result["ntfy_sent"] is True
    assert result["ntfy_error"] == ""


def test_private_ntfy_base_url_blocked_only_with_env_knob(monkeypatch):
    # Default (local-first): a LAN ntfy server is a normal setup and must work.
    _SpyAsyncClient.calls = []
    monkeypatch.delenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", raising=False)
    with (
        patch("src.integrations.load_integrations",
              return_value=_ntfy_integration("http://192.168.1.50")),
        patch.object(httpx, "AsyncClient", _SpyAsyncClient),
    ):
        result = _dispatch()
    assert result["ntfy_sent"] is True

    # Locked-down deployments: the same knob the webhook branch honors.
    _SpyAsyncClient.calls = []
    monkeypatch.setenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", "true")
    with (
        patch("src.integrations.load_integrations",
              return_value=_ntfy_integration("http://192.168.1.50")),
        patch.object(httpx, "AsyncClient", _SpyAsyncClient),
    ):
        result = _dispatch()
    assert _SpyAsyncClient.calls == []
    assert result["ntfy_sent"] is False
    assert "rejected" in result["ntfy_error"].lower()


def _webhook_integration(base_url):
    return [{
        "id": "wh-1",
        "preset": "webhook",
        "enabled": True,
        "base_url": base_url,
        "api_key": "secret-wh-token",
        "auth_type": "bearer",
        "name": "webhook",
    }]


def _webhook_settings(**extra):
    return {
        "reminder_channel": "webhook",
        "reminder_llm_synthesis": False,
        "reminder_webhook_integration_id": "wh-1",
        "reminder_webhook_payload_template": '{"title": "{{title}}", "message": "{{message}}"}',
        **extra,
    }


def test_reminder_clients_use_safe_async_transport_and_disable_redirects_and_env(monkeypatch):
    from src.url_safety import SafeAsyncTransport

    captured = []

    class _InspectingClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, **kw):
            resp = MagicMock()
            resp.is_success = True
            resp.status_code = 200
            return resp

    for env_val, expected_block in (("false", False), ("true", True)):
        captured.clear()
        monkeypatch.setenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", env_val)
        with (
            patch("src.integrations.load_integrations", return_value=_ntfy_integration("http://93.184.216.34")),
            patch.object(httpx, "AsyncClient", _InspectingClient),
        ):
            r_ntfy = _dispatch()
        assert r_ntfy["ntfy_sent"] is True
        assert len(captured) == 1
        kw = captured[0]
        assert isinstance(kw.get("transport"), SafeAsyncTransport)
        assert kw["transport"]._pool._network_backend.block_private is expected_block
        assert kw.get("trust_env") is False
        assert kw.get("follow_redirects") is False

        captured.clear()
        with (
            patch("src.integrations.load_integrations", return_value=_webhook_integration("http://93.184.216.34/hook")),
            patch.object(httpx, "AsyncClient", _InspectingClient),
        ):
            r_wh = asyncio.run(dispatch_reminder(
                "Title", "Body", note_id="", queue_browser=True,
                settings_override=_webhook_settings(),
            ))
        assert r_wh["webhook_sent"] is True
        assert len(captured) == 1
        kw = captured[0]
        assert isinstance(kw.get("transport"), SafeAsyncTransport)
        assert kw["transport"]._pool._network_backend.block_private is expected_block
        assert kw.get("trust_env") is False
        assert kw.get("follow_redirects") is False


def test_reminder_dns_rebinding_is_blocked_at_connect_time(monkeypatch):
    """Pre-flight check sees a public IP; connect-time resolution flips to metadata or private IP."""
    import socket
    from src import url_safety

    real_connect_calls = []

    async def fail_if_connected(self, host, port, **kwargs):
        real_connect_calls.append((host, port))
        raise AssertionError(f"Rebound target reached connect_tcp: {host}:{port}")

    for channel, intg, settings_fn, env_block, rebind_ip in [
        ("ntfy", _ntfy_integration("http://rebind.example.test"), _settings, "false", "169.254.169.254"),
        ("ntfy", _ntfy_integration("http://rebind.example.test"), _settings, "false", "fd00:ec2::254"),
        ("webhook", _webhook_integration("http://rebind.example.test/hook"), _webhook_settings, "false", "169.254.169.254"),
        ("webhook", _webhook_integration("http://rebind.example.test/hook"), _webhook_settings, "true", "10.0.0.5"),
    ]:
        real_connect_calls.clear()
        monkeypatch.setenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", env_block)
        lookup_count = {"n": 0}

        def fake_getaddrinfo(host, port, *args, **kwargs):
            lookup_count["n"] += 1
            if lookup_count["n"] == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))]
            fam = socket.AF_INET6 if ":" in rebind_ip else socket.AF_INET
            sa = (rebind_ip, port or 80, 0, 0) if fam == socket.AF_INET6 else (rebind_ip, port or 80)
            return [(fam, socket.SOCK_STREAM, 6, "", sa)]

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(url_safety._httpcore_mod.AnyIOBackend, "connect_tcp", fail_if_connected)

        with patch("src.integrations.load_integrations", return_value=intg):
            result = asyncio.run(dispatch_reminder(
                "Title", "Body", note_id="", queue_browser=True,
                settings_override=settings_fn(),
            ))

        assert lookup_count["n"] >= 2, f"Expected pre-flight + connect-time DNS lookups, got {lookup_count['n']}"
        assert real_connect_calls == [], f"Connect reached rebound IP {rebind_ip}"
        if channel == "ntfy":
            assert result["ntfy_sent"] is False
            assert result["ntfy_error"]
        else:
            assert result["webhook_sent"] is False
            assert result["webhook_error"]


def test_reminder_private_webhook_and_redirect_non_following(monkeypatch):
    """Explicitly configured private local services stay allowed when block_private=False,
    and 302 redirects to metadata endpoints are never followed."""
    import http.server
    import threading

    received = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.delenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", raising=False)
        # 1. Legitimate local private webhook succeeds under default local-first policy
        with patch("src.integrations.load_integrations", return_value=_webhook_integration(f"http://127.0.0.1:{port}/hook")):
            r_ok = asyncio.run(dispatch_reminder(
                "Title", "Body", note_id="", queue_browser=True,
                settings_override=_webhook_settings(),
            ))
        assert r_ok["webhook_sent"] is True
        assert "/hook" in received

        # 2. 302 redirect to metadata is NOT followed
        with patch("src.integrations.load_integrations", return_value=_webhook_integration(f"http://127.0.0.1:{port}/redirect")):
            r_redir = asyncio.run(dispatch_reminder(
                "Title", "Body", note_id="", queue_browser=True,
                settings_override=_webhook_settings(),
            ))
        assert r_redir["webhook_sent"] is False
        assert "302" in r_redir["webhook_error"]

        # 3. Private local webhook is blocked when REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS=true
        monkeypatch.setenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", "true")
        with patch("src.integrations.load_integrations", return_value=_webhook_integration(f"http://127.0.0.1:{port}/blocked")):
            r_blk = asyncio.run(dispatch_reminder(
                "Title", "Body", note_id="", queue_browser=True,
                settings_override=_webhook_settings(),
            ))
        assert r_blk["webhook_sent"] is False
        assert "rejected" in r_blk["webhook_error"].lower()
        assert "/blocked" not in received
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("preset", ["ntfy", "discord_webhook"])
def test_the_test_button_in_settings_follows_the_same_rule(monkeypatch, preset):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import auth_routes

    monkeypatch.setattr(auth_routes, "migrate_from_settings", lambda: None)
    app = FastAPI()
    app.include_router(auth_routes.setup_auth_routes(SimpleNamespace(
        is_configured=True, get_username_for_token=lambda token: "admin", is_admin=lambda user: True)))
    client = TestClient(app)
    _SpyAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", _SpyAsyncClient)
    monkeypatch.setattr(auth_routes, "_load_settings", lambda: {})
    results = {}
    for address in ("http://169.254.169.254", "http://192.168.1.50"):
        monkeypatch.setattr(auth_routes, "get_integration", lambda _id, address=address: {
            "id": "a", "preset": preset, "base_url": address})
        response = client.post("/api/auth/integrations/a/test")
        assert response.status_code == 200, response.text
        results[address] = response.json()["ok"]
    assert results == {"http://169.254.169.254": False, "http://192.168.1.50": True}
    assert [call for call in _SpyAsyncClient.calls if "169.254" in call] == []
