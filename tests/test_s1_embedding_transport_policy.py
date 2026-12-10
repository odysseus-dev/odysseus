"""The configured embedding endpoint and its runtime must obey the same policy."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.embeddings import EmbeddingClient


@pytest.fixture
def local_embedding_server():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/embeddings")
                self.end_headers()
                return
            body = json.dumps({"data": [{"index": 0, "embedding": [1.0, 0.0]}]}).encode()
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
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_runtime_embedding_uses_pinned_direct_transport(monkeypatch, local_embedding_server):
    base, received = local_embedding_server
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("EMBEDDING_BLOCK_PRIVATE_IPS", "false")

    client = EmbeddingClient(url=base + "/embeddings", model="test", api_key="fixture-key")
    try:
        assert client.encode(["fixture"]).tolist() == [[1.0, 0.0]]
        assert received == [("/embeddings", "Bearer fixture-key")]
    finally:
        client._client.close()


def test_runtime_embedding_blocks_private_when_configured(monkeypatch, local_embedding_server):
    from src.url_safety import OutboundAddressBlocked

    base, received = local_embedding_server
    monkeypatch.setenv("EMBEDDING_BLOCK_PRIVATE_IPS", "true")
    with pytest.raises(OutboundAddressBlocked):
        client = EmbeddingClient(url=base + "/embeddings", model="test", api_key="fixture-key")
        try:
            client.encode(["fixture"])
        finally:
            client._client.close()
    assert received == []


def test_runtime_embedding_does_not_follow_redirect(monkeypatch, local_embedding_server):
    import httpx

    base, received = local_embedding_server
    monkeypatch.setenv("EMBEDDING_BLOCK_PRIVATE_IPS", "false")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    client = EmbeddingClient(url=base + "/redirect", model="test", api_key="fixture-key")
    try:
        with pytest.raises(httpx.HTTPStatusError):
            client.encode(["fixture"])
        assert received == [("/redirect", "Bearer fixture-key")]
    finally:
        client._client.close()
