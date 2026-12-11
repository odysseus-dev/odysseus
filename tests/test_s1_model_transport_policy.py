"""Verify model probes and shared inference transport use the same direct policy."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src import llm_core
from src.url_safety import OutboundAddressBlocked


@pytest.fixture
def model_server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.respond()

        def respond(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _set_proxy(monkeypatch, url):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")


@pytest.mark.parametrize("block_private", [False, True])
def test_model_probe_and_sync_runtime_share_address_policy(monkeypatch, model_server, block_private):
    url, seen = model_server
    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", str(block_private).lower())
    _set_proxy(monkeypatch, "http://127.0.0.1:1")
    headers = {"Authorization": "Bearer fixture-key"}

    if block_private:
        with pytest.raises(OutboundAddressBlocked):
            llm_core.httpx_get_kimi_aware(url + "/models", headers, timeout=2)
        with pytest.raises(OutboundAddressBlocked):
            llm_core.httpx_post_kimi_aware(url + "/chat", headers, json={}, timeout=2)
        assert seen == []
    else:
        assert llm_core.httpx_get_kimi_aware(url + "/models", headers, timeout=2).status_code == 200
        assert llm_core.httpx_post_kimi_aware(url + "/chat", headers, json={}, timeout=2).status_code == 200
        assert seen == [
            ("GET", "/models", "Bearer fixture-key"),
            ("POST", "/chat", "Bearer fixture-key"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("block_private", [False, True])
async def test_shared_async_model_runtime_matches_probe(monkeypatch, model_server, block_private):
    url, seen = model_server
    monkeypatch.setenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", str(block_private).lower())
    _set_proxy(monkeypatch, "http://127.0.0.1:1")
    monkeypatch.setattr(llm_core, "_http_client", None)
    client = llm_core._get_http_client()
    try:
        headers = {"Authorization": "Bearer fixture-key"}
        if block_private:
            with pytest.raises(OutboundAddressBlocked):
                await llm_core.httpx_post_kimi_aware_async(client, url + "/chat", headers, json={}, timeout=2)
            assert seen == []
        else:
            result = await llm_core.httpx_post_kimi_aware_async(client, url + "/chat", headers, json={}, timeout=2)
            assert result.status_code == 200
            assert seen == [("POST", "/chat", "Bearer fixture-key")]
    finally:
        await client.aclose()
