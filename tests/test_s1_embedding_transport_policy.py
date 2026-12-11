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


def test_saved_endpoint_never_inherits_a_different_origin_key(monkeypatch, local_embedding_server):
    from src import embedding_lanes, embeddings

    base, received = local_embedding_server
    environment_url = "http://127.0.0.1:9/embeddings"
    monkeypatch.setenv("EMBEDDING_URL", environment_url)
    monkeypatch.setenv("EMBEDDING_API_KEY", "environment-fixture")
    monkeypatch.setenv("EMBEDDING_BLOCK_PRIVATE_IPS", "false")
    monkeypatch.setattr(embeddings, "_http_embed_down", False)
    monkeypatch.setattr(embeddings, "_load_persisted_endpoint", lambda: {"url": base + "/embeddings"})

    client = embeddings.get_embedding_client()
    try:
        assert received == [("/embeddings", None)]
        assert embedding_lanes._load_custom_endpoint()["api_key"] == ""
        assert embeddings.os.environ["EMBEDDING_URL"] == environment_url
    finally:
        client._client.close()


def test_explicit_embedding_client_scopes_an_environment_key_to_its_origin(monkeypatch, local_embedding_server):
    base, received = local_embedding_server
    monkeypatch.setenv("EMBEDDING_URL", base + "/configured")
    monkeypatch.setenv("EMBEDDING_API_KEY", "environment-fixture")
    monkeypatch.setenv("EMBEDDING_BLOCK_PRIVATE_IPS", "false")

    inherited = EmbeddingClient(url=base + "/embeddings")
    anonymous = EmbeddingClient(url=base + "/embeddings", api_key="")
    try:
        inherited.encode(["fixture"])
        anonymous.encode(["fixture"])
        assert received == [("/embeddings", "Bearer environment-fixture"), ("/embeddings", None)]
    finally:
        inherited._client.close()
        anonymous._client.close()
