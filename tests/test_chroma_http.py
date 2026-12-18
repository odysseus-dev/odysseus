"""Contract and boundary tests for the narrow Chroma v2 HTTP client."""

from __future__ import annotations

import base64
import json
import struct

import httpx
import numpy as np
import pytest

from src.chroma_http import (
    ChromaClientError,
    ChromaHttpClient,
    ChromaNotFoundError,
    ChromaVersionError,
    endpoint_uses_env_proxy,
    resolve_chroma_endpoint,
)


def test_resolve_chroma_endpoint_supports_ipv4_ipv6_and_https(monkeypatch):
    monkeypatch.delenv("CHROMA_SERVER_SSL_ENABLED", raising=False)

    assert resolve_chroma_endpoint("localhost", 8100) == (
        "http://localhost:8100/api/v2",
        "localhost",
        8100,
        False,
    )
    assert resolve_chroma_endpoint("::1", 8100) == (
        "http://[::1]:8100/api/v2",
        "::1",
        8100,
        False,
    )
    assert resolve_chroma_endpoint("[::1]", 8100) == (
        "http://[::1]:8100/api/v2",
        "::1",
        8100,
        False,
    )
    assert resolve_chroma_endpoint("https://chroma.example.com", 8100) == (
        "https://chroma.example.com/api/v2",
        "chroma.example.com",
        443,
        True,
    )
    assert resolve_chroma_endpoint("https://[::1]:8443/prefix", 8100) == (
        "https://[::1]:8443/prefix/api/v2",
        "::1",
        8443,
        True,
    )
    assert resolve_chroma_endpoint("https://chroma.example.com/api/v2", 8100) == (
        "https://chroma.example.com/api/v2",
        "chroma.example.com",
        443,
        True,
    )

    monkeypatch.setenv("CHROMA_SERVER_SSL_ENABLED", "true")
    assert resolve_chroma_endpoint("chroma.internal", 8443) == (
        "https://chroma.internal:8443/api/v2",
        "chroma.internal",
        8443,
        True,
    )


@pytest.mark.parametrize("bad_host", ["", "ftp://chroma:8000", "chroma.local/path", "[::1"])
def test_resolve_chroma_endpoint_rejects_malformed_hosts(bad_host):
    with pytest.raises(ValueError):
        resolve_chroma_endpoint(bad_host, 8100)


def test_auth_and_proxy_environment_handling(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    assert endpoint_uses_env_proxy("http://127.0.0.1:8100/api/v2") is False
    assert endpoint_uses_env_proxy("http://chroma.remote:8100/api/v2") is True

    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"nanosecond heartbeat": 42})

    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "chromadb.auth.token_authn.TokenAuthClientProvider")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "secret-tok")
    monkeypatch.delenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", raising=False)
    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        assert client._http._trust_env is True
        assert client.heartbeat() == 42
    assert captured_headers.get("authorization") == "Bearer secret-tok"

    captured_headers.clear()
    monkeypatch.setenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", "X-Chroma-Token")
    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        client.heartbeat()
    assert captured_headers.get("x-chroma-token") == "secret-tok"

    captured_headers.clear()
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "chromadb.auth.basic_authn.BasicAuthClientProvider")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "alice:pw")
    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        client.heartbeat()
    expected_basic = base64.b64encode(b"alice:pw").decode("ascii")
    assert captured_headers.get("authorization") == f"Basic {expected_basic}"

    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "custom.unsupported.AuthProvider")
    with pytest.raises(ValueError, match="Unsupported CHROMA_CLIENT_AUTH_PROVIDER"):
        ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler))


def test_base64_and_json_wire_formats_and_ndarray_shapes():
    requests_seen = []

    def make_handler(supports_b64: bool):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8")) if request.content else None
            requests_seen.append((request.method, request.url.path, body))
            path = request.url.path
            if path.endswith("/pre-flight-checks"):
                return httpx.Response(
                    200,
                    json={"max_batch_size": 100, "supports_base64_encoding": supports_b64},
                )
            if path.endswith("/collections") and request.method == "POST":
                return httpx.Response(
                    200,
                    json={"id": "col-123", "name": body["name"], "metadata": body["metadata"]},
                )
            if path.endswith("/add"):
                return httpx.Response(201, json=None)
            if path.endswith("/get"):
                inc = body["include"]
                return httpx.Response(
                    200,
                    json={
                        "ids": ["id1"],
                        "documents": ["doc1"] if "documents" in inc else None,
                        "metadatas": [{"owner": "alice"}] if "metadatas" in inc else None,
                        "embeddings": [[0.25, 0.75]] if "embeddings" in inc else None,
                    },
                )
            if path.endswith("/query"):
                inc = body["include"]
                return httpx.Response(
                    200,
                    json={
                        "ids": [["id1"]],
                        "documents": [["doc1"]] if "documents" in inc else None,
                        "metadatas": [[{"owner": "alice"}]] if "metadatas" in inc else None,
                        "distances": [[0.1]] if "distances" in inc else None,
                        "embeddings": [[[0.25, 0.75]]] if "embeddings" in inc else None,
                    },
                )
            return httpx.Response(404, json={"error": "NotFoundError", "message": "not found"})

        return handler

    # 1) Server advertises base64 float32 support
    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(make_handler(True))) as client:
        col = client.get_or_create_collection("rag", metadata={"hnsw:space": "cosine"})
        col.add(
            ids=["id1"],
            embeddings=np.array([[0.25, 0.75]], dtype=np.float64),
            documents=["doc1"],
            metadatas=[{"owner": "alice", "chunk": np.int64(0)}],
        )
        add_body = next(b for m, p, b in requests_seen if p.endswith("/add"))
        expected_b64 = base64.b64encode(struct.pack("<2f", 0.25, 0.75)).decode("ascii")
        assert add_body["embeddings"] == [expected_b64]
        assert add_body["metadatas"] == [{"owner": "alice", "chunk": 0}]

        got_with_emb = col.get(include=["documents", "metadatas", "embeddings"])
        assert isinstance(got_with_emb["embeddings"], np.ndarray)
        assert got_with_emb["embeddings"].shape == (1, 2)

        got_without_emb = col.get(include=["documents"])
        assert got_without_emb["embeddings"] is None

        q_with_emb = col.query(query_embeddings=[[0.25, 0.75]], n_results=1, include=["distances", "embeddings"])
        assert isinstance(q_with_emb["embeddings"], list)
        assert isinstance(q_with_emb["embeddings"][0], np.ndarray)
        assert q_with_emb["embeddings"][0].shape == (1, 2)

    # 2) Server does NOT advertise base64 support -> falls back to JSON float lists
    requests_seen.clear()
    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(make_handler(False))) as client:
        col = client.get_or_create_collection("rag", metadata={"hnsw:space": "cosine"})
        col.add(ids=["id1"], embeddings=[[0.25, 0.75]], documents=["doc1"], metadatas=[{"owner": "alice"}])
        add_body = next(b for m, p, b in requests_seen if p.endswith("/add"))
        assert add_body["embeddings"] == [[0.25, 0.75]]


def test_batch_limit_and_non_finite_rejected_before_http_send():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 2, "supports_base64_encoding": True})
        if request.url.path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        return httpx.Response(500, json={"error": "ServerError", "message": "should not be called"})

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        col = client.get_or_create_collection("test")
        calls.clear()

        # Exceeds max_batch_size=2 -> rejected before any /add request
        with pytest.raises(ValueError, match="exceeds maximum batch size 2"):
            col.add(
                ids=["1", "2", "3"],
                embeddings=[[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
                documents=["a", "b", "c"],
            )
        assert [p for _, p in calls if p.endswith("/add")] == []

        # Non-finite embeddings (Python float, NumPy float64, float32 overflow, bool)
        for bad_emb in (
            [[float("nan"), 0.1]],
            [[float("inf"), 0.1]],
            [[float("-inf"), 0.1]],
            np.array([[np.nan, 0.1]], dtype=np.float32),
            [[1e300, 0.1]],
            [[True, 0.1]],
        ):
            with pytest.raises(ValueError):
                col.add(ids=["1"], embeddings=bad_emb, documents=["a"])

        # Non-finite metadata float rejected before HTTP send
        with pytest.raises(ValueError, match="Non-finite"):
            col.add(ids=["1"], embeddings=[[0.1, 0.2]], documents=["a"], metadatas=[{"score": float("nan")}])

        assert [p for _, p in calls if p.endswith("/add")] == []


def test_error_mapping_and_no_write_retries():
    write_attempts = {"add": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/heartbeat"):
            return httpx.Response(410, text="v1 API deprecated")
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith("/collections/missing"):
            return httpx.Response(
                404,
                json={"error": "NotFoundError", "message": "Collection missing does not exist"},
            )
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/add"):
            write_attempts["add"] += 1
            return httpx.Response(
                503,
                headers={"chroma-trace-id": "trace-xyz"},
                json={"error": "InternalError", "message": "temporary overload"},
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaVersionError):
            client.heartbeat()

        with pytest.raises(ChromaNotFoundError):
            client.get_collection("missing")

        col = client.get_or_create_collection("test")
        with pytest.raises(ChromaClientError) as exc_info:
            col.add(ids=["1"], embeddings=[[0.1, 0.2]], documents=["a"])
        assert exc_info.value.status_code == 503
        assert exc_info.value.trace_id == "trace-xyz"
        assert "trace-xyz" in str(exc_info.value)
        # Must never retry ambiguous writes automatically.
        assert write_attempts["add"] == 1
