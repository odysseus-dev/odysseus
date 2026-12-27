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


def test_tls_configuration_rejects_conflicting_http_url_and_preserves_https(monkeypatch):
    requests_sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_sent.append(str(request.url))
        return httpx.Response(200, json={"nanosecond heartbeat": 99})

    # Full http:// URL with CHROMA_SERVER_SSL_ENABLED=true must fail closed before any request.
    monkeypatch.setenv("CHROMA_SERVER_SSL_ENABLED", "true")
    with pytest.raises(ValueError, match="Conflicting Chroma TLS configuration"):
        ChromaHttpClient("http://chroma.internal:8100", 8100, transport=httpx.MockTransport(handler))
    assert requests_sent == []

    # Explicit ssl_enabled=True with http:// URL must also fail closed.
    monkeypatch.delenv("CHROMA_SERVER_SSL_ENABLED", raising=False)
    with pytest.raises(ValueError, match="Conflicting Chroma TLS configuration"):
        ChromaHttpClient(
            "http://chroma.internal:8100",
            8100,
            ssl_enabled=True,
            transport=httpx.MockTransport(handler),
        )
    assert requests_sent == []

    # Explicit https:// URL must never be silently downgraded.
    with pytest.raises(ValueError, match="Conflicting Chroma TLS configuration"):
        ChromaHttpClient(
            "https://chroma.internal:8443/prefix",
            8100,
            ssl_enabled=False,
            transport=httpx.MockTransport(handler),
        )
    assert requests_sent == []

    # Explicit https:// URL with CHROMA_SERVER_SSL_ENABLED=false keeps https://, IPv6, and path prefix.
    monkeypatch.setenv("CHROMA_SERVER_SSL_ENABLED", "false")
    with ChromaHttpClient(
        "https://[::1]:8443/chroma",
        8100,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.heartbeat() == 99
    assert requests_sent == ["https://[::1]:8443/chroma/api/v2/heartbeat"]


def test_redirects_and_non_2xx_responses_raise_without_following_or_retrying():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/delete"):
            return httpx.Response(
                307,
                headers={"Location": "https://other.example/api/v2/delete", "chroma-trace-id": "redir-1"},
                text="",
            )
        if path.endswith("/count"):
            return httpx.Response(102, text="")
        return httpx.Response(200, json={})

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        assert client._http.follow_redirects is False
        col = client.get_or_create_collection("test")
        calls.clear()

        with pytest.raises(ChromaClientError) as exc_info:
            col.delete(ids=["doc-1"])
        assert exc_info.value.status_code == 307
        assert exc_info.value.error_type == "RedirectError"
        assert "other.example" in str(exc_info.value)
        assert "redir-1" in str(exc_info.value)
        assert len(calls) == 1
        assert calls[0][0] == "POST"
        assert calls[0][1].endswith("/delete")

        calls.clear()
        with pytest.raises(ChromaClientError) as non_2xx_exc:
            col.count()
        assert non_2xx_exc.value.status_code == 102
        assert len(calls) == 1


def test_float32_overflow_rejected_for_json_writes_and_queries():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if request.url.path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        return httpx.Response(500, text="operation should not be sent")

    overflow_cases = (
        [[1e39, 0.0]],
        [[-1e39, 0.0]],
        [[1e300, 0.0]],
        np.array([[1e39, 0.0]], dtype=np.float64),
        np.array([[-1e300, 0.0]], dtype=np.float64),
    )

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        col = client.get_or_create_collection("test")
        calls.clear()

        for bad_emb in overflow_cases:
            with pytest.raises(ValueError, match="float32 range"):
                col.add(ids=["1"], embeddings=bad_emb, documents=["doc"])
            with pytest.raises(ValueError, match="float32 range"):
                col.upsert(ids=["1"], embeddings=bad_emb, documents=["doc"])
            with pytest.raises(ValueError, match="float32 range"):
                col.query(query_embeddings=bad_emb, n_results=1)

        # Capability preflight may run once; zero /add, /upsert, or /query requests may be sent.
        operation_paths = [p for _, p in calls if p.endswith(("/add", "/upsert", "/update", "/query"))]
        assert operation_paths == []


@pytest.mark.parametrize("status_code", [401, 403, 500, 503])
def test_non_404_does_not_exist_responses_do_not_map_to_not_found(status_code):
    """401/403/5xx errors containing 'does not exist' must stay ChromaClientError, never ChromaNotFoundError."""
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/heartbeat"):
            return httpx.Response(404, text="v1 only")
        if path.endswith("/collections/missing"):
            return httpx.Response(
                404,
                json={"error": "NotFoundError", "message": "Collection missing does not exist"},
            )
        return httpx.Response(
            status_code,
            json={"error": "NotFoundError", "message": "Token or backend resource does not exist"},
        )

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaClientError) as exc_info:
            client.get_collection("protected")
        assert not isinstance(exc_info.value, ChromaNotFoundError)
        assert exc_info.value.status_code == status_code

        # Existing 404 not-found and heartbeat version mapping must remain intact.
        with pytest.raises(ChromaNotFoundError) as nf_exc:
            client.get_collection("missing")
        assert nf_exc.value.status_code == 404

        with pytest.raises(ChromaVersionError) as ver_exc:
            client.heartbeat()
        assert ver_exc.value.status_code == 404


@pytest.mark.parametrize("status_code", [401, 403, 500, 503])
def test_failed_preflight_is_not_cached_as_empty_capabilities(status_code):
    """401/403/5xx preflight failures (even with 'does not exist') must raise and never poison _preflight."""
    state = {"calls": 0, "fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/pre-flight-checks")
        state["calls"] += 1
        if state["fail"]:
            return httpx.Response(
                status_code,
                json={"error": "AuthOrServerError", "message": "Requested tenant does not exist"},
            )
        return httpx.Response(200, json={"max_batch_size": 250, "supports_base64_encoding": True})

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaClientError) as exc_info:
            client.get_pre_flight_checks()
        assert not isinstance(exc_info.value, ChromaNotFoundError)
        assert exc_info.value.status_code == status_code
        assert client._preflight is None

        # Transient wrapper calls must also leave _preflight uncached on failure.
        assert client.supports_base64_encoding() is False
        assert client.get_max_batch_size() is None
        assert client._preflight is None

        # Once the server recovers, preflight succeeds and caches real capabilities.
        state["fail"] = False
        caps = client.get_pre_flight_checks()
        assert caps == {"max_batch_size": 250, "supports_base64_encoding": True}
        assert client.supports_base64_encoding() is True
        assert client.get_max_batch_size() == 250
        assert state["calls"] == 4


def test_404_preflight_still_caches_empty_capabilities():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(404, text="Not Found")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        assert client.get_pre_flight_checks() == {}
        assert client.get_pre_flight_checks() == {}
        assert calls["count"] == 1
        assert client.supports_base64_encoding() is False
        assert client.get_max_batch_size() is None


def test_http_400_not_found_error_types_and_preflight_behavior():
    """HTTP 400 maps to ChromaNotFoundError only for explicit Chroma not-found error types, and never caches preflight."""
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections/invalid-col"):
            return httpx.Response(
                400,
                json={"error": "InvalidCollectionException", "message": "Collection invalid-col missing"},
            )
        if path.endswith("/collections/nf-col"):
            return httpx.Response(
                400,
                json={"error": "NotFoundError", "message": "Collection nf-col missing"},
            )
        if path.endswith("/collections/bad-req"):
            return httpx.Response(
                400,
                json={"error": "ValidationError", "message": "Invalid collection name"},
            )
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(
                400,
                json={"error": "NotFoundError", "message": "Bad preflight request"},
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaNotFoundError) as exc1:
            client.get_collection("invalid-col")
        assert exc1.value.status_code == 400
        assert exc1.value.error_type == "InvalidCollectionException"

        with pytest.raises(ChromaNotFoundError) as exc2:
            client.get_collection("nf-col")
        assert exc2.value.status_code == 400
        assert exc2.value.error_type == "NotFoundError"

        with pytest.raises(ChromaClientError) as exc3:
            client.get_collection("bad-req")
        assert not isinstance(exc3.value, ChromaNotFoundError)
        assert exc3.value.status_code == 400

        with pytest.raises(ChromaNotFoundError) as pf_exc:
            client.get_pre_flight_checks()
        assert pf_exc.value.status_code == 400
        assert client._preflight is None


def test_closed_standalone_client_raises_chroma_client_error_not_runtime_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        return httpx.Response(200, json=0)

    client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler))
    col = client.get_or_create_collection("test")
    client.close()

    with pytest.raises(ChromaClientError) as exc_info:
        col.count()
    assert not isinstance(exc_info.value, ChromaNotFoundError)
    assert exc_info.value.error_type == "ClientClosedError"


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_write_reset_between_preflight_and_send_recomputes_capabilities_and_batch_limit(method_name):
    """Resetting the client between capability preflight and send must recompute encoding and batch limit for the fresh client."""
    # Case A: old advertises base64=True, closes during preflight; fresh advertises base64=False.
    old_writes = []
    fresh_writes = []
    old_client_box = {}

    def old_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            old_client_box["client"].close()
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            old_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            fresh_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))
    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=lambda: fresh_client,
    )
    old_client_box["client"] = old_client
    try:
        col = old_client.get_or_create_collection("test")
        getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])
        assert old_writes == []
        assert len(fresh_writes) == 1
        assert fresh_writes[0]["embeddings"] == [[0.25, 0.5]]
    finally:
        old_client.close()
        fresh_client.close()

    # Case B: old advertises max_batch_size=100, closes during preflight; fresh enforces max_batch_size=1.
    old_writes_b = []
    fresh_writes_b = []
    old_client_box_b = {}

    def old_handler_b(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            old_client_box_b["client"].close()
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            old_writes_b.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    def fresh_handler_b(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 1, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            fresh_writes_b.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client_b = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler_b))
    old_client_b = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler_b),
        client_resolver=lambda: fresh_client_b,
    )
    old_client_box_b["client"] = old_client_b
    try:
        col_b = old_client_b.get_or_create_collection("test")
        with pytest.raises(ValueError, match="exceeds maximum batch size 1"):
            getattr(col_b, method_name)(
                ids=["1", "2"],
                embeddings=[[0.25, 0.5], [0.75, 1.0]],
                documents=["a", "b"],
            )
        assert old_writes_b == []
        assert fresh_writes_b == []
    finally:
        old_client_b.close()
        fresh_client_b.close()

    # Case C: old advertises max_batch_size=1 & base64=False, closes during preflight; fresh allows 100 & base64=True.
    old_writes_c = []
    fresh_writes_c = []
    old_client_box_c = {}

    def old_handler_c(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            old_client_box_c["client"].close()
            return httpx.Response(200, json={"max_batch_size": 1, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            old_writes_c.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    def fresh_handler_c(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            fresh_writes_c.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client_c = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler_c))
    old_client_c = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler_c),
        client_resolver=lambda: fresh_client_c,
    )
    old_client_box_c["client"] = old_client_c
    try:
        col_c = old_client_c.get_or_create_collection("test")
        getattr(col_c, method_name)(
            ids=["1", "2"],
            embeddings=[[0.25, 0.5], [0.75, 1.0]],
            documents=["a", "b"],
        )
        assert old_writes_c == []
        assert len(fresh_writes_c) == 1
        assert all(isinstance(emb, str) for emb in fresh_writes_c[0]["embeddings"])
    finally:
        old_client_c.close()
        fresh_client_c.close()


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_write_client_closed_error_before_send_retries_once_without_duplicate(method_name):
    """A ClientClosedError raised right before send must retry once on the fresh client with recomputed encoding and no duplicate write."""
    old_writes = []
    fresh_writes = []
    resolver_calls = {"count": 0}

    def old_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            old_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            fresh_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))

    def resolve_fresh() -> ChromaHttpClient:
        resolver_calls["count"] += 1
        return fresh_client

    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=resolve_fresh,
    )
    try:
        col = old_client.get_or_create_collection("test")
        # Warm old client's preflight cleanly before simulating a concurrent close right before send.
        assert old_client.supports_base64_encoding() is False

        real_old_request = old_client._request

        def close_right_before_send(method: str, path: str, **kwargs):
            if path.endswith(f"/{method_name}"):
                old_client.close()
            return real_old_request(method, path, **kwargs)

        old_client._request = close_right_before_send  # type: ignore[method-assign]

        getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])

        assert old_writes == []
        assert resolver_calls["count"] == 1
        assert len(fresh_writes) == 1
        assert isinstance(fresh_writes[0]["embeddings"][0], str)
    finally:
        old_client.close()
        fresh_client.close()


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_write_timeout_after_send_start_is_not_retried(method_name):
    """A failure after bytes may have been sent (e.g. timeout) must never be retried."""
    old_write_attempts = {"count": 0}
    fresh_write_attempts = {"count": 0}
    resolver_calls = {"count": 0}

    def old_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            old_write_attempts["count"] += 1
            raise httpx.ReadTimeout("timed out after request was sent", request=request)
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        fresh_write_attempts["count"] += 1
        return httpx.Response(201, json=True)

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))

    def resolve_fresh() -> ChromaHttpClient:
        resolver_calls["count"] += 1
        return fresh_client

    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=resolve_fresh,
    )
    try:
        col = old_client.get_or_create_collection("test")
        with pytest.raises(ChromaClientError) as exc_info:
            getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])
        assert not isinstance(exc_info.value, ChromaNotFoundError)
        assert exc_info.value.error_type is None
        assert old_write_attempts["count"] == 1
        assert resolver_calls["count"] == 0
        assert fresh_write_attempts["count"] == 0
    finally:
        old_client.close()
        fresh_client.close()


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_write_closed_standalone_client_without_resolver_raises_chroma_client_error(method_name):
    """A standalone closed client with no resolver must raise ChromaClientError on writes, never RuntimeError."""
    write_attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            write_attempts["count"] += 1
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler))
    col = client.get_or_create_collection("test")
    assert client.supports_base64_encoding() is True
    client.close()

    with pytest.raises(ChromaClientError) as exc_info:
        getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])
    assert not isinstance(exc_info.value, ChromaNotFoundError)
    assert exc_info.value.error_type == "ClientClosedError"
    assert write_attempts["count"] == 0


@pytest.mark.parametrize("method_name", ["add", "upsert", "delete"])
def test_server_error_named_client_closed_error_is_never_retried(method_name):
    """A server HTTP error whose JSON 'error' field is 'ClientClosedError' must never trigger a post-send retry."""
    old_attempts = {"count": 0}
    fresh_attempts = {"count": 0}
    resolver_calls = {"count": 0}

    def old_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            old_attempts["count"] += 1
            return httpx.Response(
                500,
                json={"error": "ClientClosedError", "message": "upstream closed after receiving request"},
            )
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        fresh_attempts["count"] += 1
        return httpx.Response(201, json=True)

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))

    def resolve_fresh() -> ChromaHttpClient:
        resolver_calls["count"] += 1
        return fresh_client

    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=resolve_fresh,
    )
    try:
        col = old_client.get_or_create_collection("test")
        with pytest.raises(ChromaClientError) as exc_info:
            if method_name == "delete":
                col.delete(ids=["1"])
            else:
                getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])
        assert exc_info.value.status_code == 500
        assert exc_info.value.error_type == "ClientClosedError"
        assert old_attempts["count"] == 1
        assert resolver_calls["count"] == 0
        assert fresh_attempts["count"] == 0
    finally:
        old_client.close()
        fresh_client.close()


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_closed_client_preflight_order_does_no_io_and_retries_even_with_malformed_cached_batch_size(method_name):
    """A real closed client must fail with pre-send ClientClosedError before touching cached preflight or network I/O."""
    old_requests_after_close = []
    fresh_writes = []
    closed_flag = {"closed": False}

    def old_handler(request: httpx.Request) -> httpx.Response:
        if closed_flag["closed"]:
            old_requests_after_close.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(
                200,
                json={"max_batch_size": "not-an-int", "supports_base64_encoding": False},
            )
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            fresh_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))
    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=lambda: fresh_client,
    )
    try:
        col = old_client.get_or_create_collection("test")
        # Populate real _preflight cache from the server while open, then close the real client.
        assert old_client.get_pre_flight_checks() == {
            "max_batch_size": "not-an-int",
            "supports_base64_encoding": False,
        }
        # Simulate handle holding a client that becomes closed right after _resolve_client() returns it.
        real_resolve = col._resolve_client

        def resolve_then_close(*, force_refresh: bool = False) -> ChromaHttpClient:
            resolved = real_resolve(force_refresh=force_refresh)
            if not force_refresh and resolved is old_client:
                old_client.close()
                closed_flag["closed"] = True
            return resolved

        col._resolve_client = resolve_then_close  # type: ignore[method-assign]

        getattr(col, method_name)(ids=["1"], embeddings=[[0.25, 0.5]], documents=["doc"])
        assert old_requests_after_close == []
        assert len(fresh_writes) == 1
        assert fresh_writes[0]["embeddings"] == [[0.25, 0.5]]
    finally:
        old_client.close()
        fresh_client.close()


@pytest.mark.parametrize("method_name", ["add", "upsert"])
def test_write_client_closes_between_is_closing_check_and_send(method_name):
    """Closing a real client strictly between is_closing and send must surface ClientClosedError without resolver and retry once with resolver."""

    class _CloseOnFloat:
        def __init__(self, value: float, target: ChromaHttpClient) -> None:
            self._value = value
            self._target = target
            self._triggered = False

        def __float__(self) -> float:
            if not self._triggered:
                self._triggered = True
                self._target.close()
            return self._value

    # Case 1: With client_resolver, closing during encoding (after is_closing passed) triggers ClientClosedError
    # inside ChromaHttpClient._request before _http.request starts, retrying once on the fresh client.
    old_writes = []
    fresh_writes = []
    resolver_calls = {"count": 0}

    def old_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            old_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    def fresh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": True})
        if path.endswith(f"/{method_name}"):
            fresh_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    fresh_client = ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(fresh_handler))

    def resolve_fresh() -> ChromaHttpClient:
        resolver_calls["count"] += 1
        return fresh_client

    old_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(old_handler),
        client_resolver=resolve_fresh,
    )
    try:
        col = old_client.get_or_create_collection("test")
        getattr(col, method_name)(
            ids=["1"],
            embeddings=[[_CloseOnFloat(0.25, old_client), 0.5]],
            documents=["doc"],
        )
        assert old_client.is_closing is True
        assert old_writes == []
        assert resolver_calls["count"] == 1
        assert len(fresh_writes) == 1
        assert isinstance(fresh_writes[0]["embeddings"][0], str)
    finally:
        old_client.close()
        fresh_client.close()

    # Case 2: Standalone client (no resolver) closing strictly between is_closing and send surfaces
    # ChromaClientError(error_type="ClientClosedError", status_code=None) with zero retries and zero writes.
    standalone_writes = []

    def standalone_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": 100, "supports_base64_encoding": False})
        if path.endswith(f"/{method_name}"):
            standalone_writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    standalone_client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(standalone_handler),
    )
    try:
        standalone_col = standalone_client.get_or_create_collection("test")
        with pytest.raises(ChromaClientError) as exc_info:
            getattr(standalone_col, method_name)(
                ids=["1"],
                embeddings=[[_CloseOnFloat(0.25, standalone_client), 0.5]],
                documents=["doc"],
            )
        assert not isinstance(exc_info.value, ChromaNotFoundError)
        assert exc_info.value.error_type == "ClientClosedError"
        assert exc_info.value.status_code is None
        assert standalone_writes == []
    finally:
        standalone_client.close()


@pytest.mark.parametrize("bad_batch", ["not-an-int", True, 1.5, {"limit": 10}, [10], 0, -5])
def test_open_client_malformed_max_batch_size_treated_as_no_limit(bad_batch):
    """On an open client, malformed or non-positive max_batch_size must be treated as no limit, not raise ValueError/TypeError."""
    writes = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections") and request.method == "POST":
            return httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        if path.endswith("/pre-flight-checks"):
            return httpx.Response(200, json={"max_batch_size": bad_batch, "supports_base64_encoding": False})
        if path.endswith("/add"):
            writes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=True)
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        assert client.get_max_batch_size() is None
        col = client.get_or_create_collection("test")
        col.add(ids=["1", "2"], embeddings=[[0.1, 0.2], [0.3, 0.4]], documents=["a", "b"])
        assert len(writes) == 1
        assert writes[0]["ids"] == ["1", "2"]


def test_malformed_2xx_response_shapes_raise_chroma_client_error():
    """Malformed 2xx bodies (empty, wrong JSON type, missing required keys) must raise ChromaClientError."""
    responses = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for suffix, resp in responses.items():
            if path.endswith(suffix):
                return resp
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        # Heartbeat with non-integer value
        responses["/heartbeat"] = httpx.Response(200, json={"nanosecond heartbeat": "bad-ts"})
        with pytest.raises(ChromaClientError):
            client.heartbeat()
        responses["/heartbeat"] = httpx.Response(200, json={"nanosecond heartbeat": True})
        with pytest.raises(ChromaClientError):
            client.heartbeat()

        # get_collection with empty body, list, or missing keys
        for bad_resp in (
            httpx.Response(200, content=b""),
            httpx.Response(200, json=["not-a-dict"]),
            httpx.Response(200, json={"name": "only-name"}),
            httpx.Response(200, json={"id": "col-1"}),
            httpx.Response(200, json={"id": "", "name": "test"}),
        ):
            responses["/collections/bad"] = bad_resp
            with pytest.raises(ChromaClientError):
                client.get_collection("bad")

        # get_or_create_collection with empty body or missing id
        responses["/collections"] = httpx.Response(200, content=b"")
        with pytest.raises(ChromaClientError):
            client.get_or_create_collection("bad")
        responses["/collections"] = httpx.Response(200, json={"name": "missing-id"})
        with pytest.raises(ChromaClientError):
            client.get_or_create_collection("bad")

        # Valid collection handle for method checks
        responses["/collections"] = httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        col = client.get_or_create_collection("test")

        # count() with empty body, bool, or non-int
        for bad_count in (
            httpx.Response(200, content=b""),
            httpx.Response(200, json=True),
            httpx.Response(200, json="not-an-int"),
            httpx.Response(200, json={"count": 1}),
        ):
            responses["/count"] = bad_count
            with pytest.raises(ChromaClientError):
                col.count()

        # get() with empty body or non-dict
        for bad_get in (httpx.Response(200, content=b""), httpx.Response(200, json=["bad"])):
            responses["/get"] = bad_get
            with pytest.raises(ChromaClientError):
                col.get(ids=["1"])

        # query() with empty body, non-dict, or non-list embeddings when embeddings requested
        for bad_query in (
            httpx.Response(200, content=b""),
            httpx.Response(200, json=["bad"]),
            httpx.Response(200, json={"ids": [["1"]], "embeddings": 42}),
        ):
            responses["/query"] = bad_query
            with pytest.raises(ChromaClientError):
                col.query(query_embeddings=[[0.1, 0.2]], include=["embeddings"])

        # delete() keeps empty/None returning 0, but wraps malformed deleted field in ChromaClientError
        responses["/delete"] = httpx.Response(200, content=b"")
        assert col.delete(ids=["1"]) == {"deleted": 0}
        for bad_del in (
            httpx.Response(200, json={"deleted": "bad"}),
            httpx.Response(200, json={"deleted": True}),
        ):
            responses["/delete"] = bad_del
            with pytest.raises(ChromaClientError):
                col.delete(ids=["1"])


def test_endpoint_rejects_userinfo_and_redacts_secrets_in_errors():
    """Embedded credentials must be rejected without echoing secrets, and error/redirect secrets must be scrubbed."""
    for bad_host in (
        "http://admin:supersecret@chroma.internal:8100",
        "https://admin:supersecret@chroma.internal:8443",
        "admin:supersecret@chroma.internal",
        "https://chroma.internal:8443/api?token=supersecret",
        "https://chroma.internal:8443/api#supersecret",
    ):
        with pytest.raises(ValueError) as exc_info:
            resolve_chroma_endpoint(bad_host, 8100)
        assert "supersecret" not in str(exc_info.value)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/collections/redir"):
            return httpx.Response(
                307,
                headers={"Location": "https://user:redirsecret@other.example/api?token=qsecret"},
                text="",
            )
        if path.endswith("/collections/echo"):
            huge = "X" * 2000
            return httpx.Response(
                502,
                text=f"Upstream rejected Authorization: Bearer tokensecret123 and Basic dXNlcjpwYXNz {huge}",
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaClientError) as redir_exc:
            client.get_collection("redir")
        msg = str(redir_exc.value)
        assert "redirsecret" not in msg
        assert "qsecret" not in msg
        assert "other.example" in msg

        with pytest.raises(ChromaClientError) as echo_exc:
            client.get_collection("echo")
        echo_msg = str(echo_exc.value)
        assert "tokensecret123" not in echo_msg
        assert "dXNlcjpwYXNz" not in echo_msg
        assert len(echo_msg) < 700


def test_2xx_shape_errors_scrub_secrets_and_report_type(monkeypatch):
    """2xx shape-guard errors must report payload type and scrub/truncate echoed secrets."""
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "token")
    monkeypatch.setenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", "X-Chroma-Token")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "custom-tok-secret-999")

    responses = {}
    pad = "Z" * 800
    secret_str = f"echoed custom-tok-secret-999 and Bearer bearer-leak-888 {pad}"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for suffix, resp in responses.items():
            if path.endswith(suffix):
                return resp
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        responses["/heartbeat"] = httpx.Response(200, json=[secret_str])
        with pytest.raises(ChromaClientError) as exc:
            client.heartbeat()
        assert "type=list" in str(exc.value)
        assert "custom-tok-secret-999" not in str(exc.value)
        assert "bearer-leak-888" not in str(exc.value)
        assert len(str(exc.value)) < 450

        responses["/collections/bad"] = httpx.Response(200, json={"id": "", "name": secret_str})
        with pytest.raises(ChromaClientError) as exc:
            client.get_collection("bad")
        assert "type=dict" in str(exc.value)
        assert "custom-tok-secret-999" not in str(exc.value)
        assert "bearer-leak-888" not in str(exc.value)
        assert len(str(exc.value)) < 450

        responses["/collections"] = httpx.Response(200, json={"id": "col-1", "name": "test", "metadata": {}})
        col = client.get_or_create_collection("test")

        for suffix, bad_payload, call in (
            ("/count", secret_str, lambda: col.count()),
            ("/get", [secret_str], lambda: col.get(ids=["1"])),
            ("/query", [secret_str], lambda: col.query(query_embeddings=[[0.1, 0.2]])),
            ("/delete", {"deleted": secret_str}, lambda: col.delete(ids=["1"])),
        ):
            responses[suffix] = httpx.Response(200, json=bad_payload)
            with pytest.raises(ChromaClientError) as exc:
                call()
            msg = str(exc.value)
            assert "type=" in msg
            assert "custom-tok-secret-999" not in msg
            assert "bearer-leak-888" not in msg
            assert len(msg) < 450


def test_error_scrubbing_preserves_basic_prose_and_redacts_custom_header_credentials(monkeypatch):
    """Ordinary prose like 'basic information' must not be mangled, while configured custom/Basic/Bearer credentials are scrubbed."""
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "token")
    monkeypatch.setenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", "X-Chroma-Token")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "custom-header-secret-777")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/collections/prose"):
            return httpx.Response(
                500,
                text=(
                    "Please provide basic information and basic auth details; "
                    "X-Chroma-Token=custom-header-secret-777 "
                    "X-Extra-Key=direct-header-secret-555 "
                    "Authorization: Bearer bearer-secret-666 "
                    "Basic dXNlcjpwYXNz"
                ),
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient(
        "127.0.0.1",
        8100,
        headers={"X-Extra-Key": "direct-header-secret-555"},
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ChromaClientError) as exc:
            client.get_collection("prose")
        msg = str(exc.value)
        assert "basic information" in msg
        assert "basic auth" in msg
        assert "custom-header-secret-777" not in msg
        assert "direct-header-secret-555" not in msg
        assert "bearer-secret-666" not in msg
        assert "dXNlcjpwYXNz" not in msg

    # BasicAuthClientProvider must scrub both raw credentials and base64-encoded form.
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "basic")
    monkeypatch.delenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", raising=False)
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "alice:basicpass123")

    def basic_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text="Rejected basic credentials alice:basicpass123 (encoded YWxpY2U6YmFzaWNwYXNzMTIz)",
        )

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(basic_handler)) as client:
        with pytest.raises(ChromaClientError) as exc:
            client.get_collection("any")
        msg = str(exc.value)
        assert "basic credentials" in msg
        assert "alice:basicpass123" not in msg
        assert "YWxpY2U6YmFzaWNwYXNzMTIz" not in msg


@pytest.mark.parametrize(
    "bad_response",
    [
        httpx.Response(200, content=b""),
        httpx.Response(200, json=None),
        httpx.Response(200, json=[]),
        httpx.Response(200, json="not-an-object"),
        httpx.Response(200, json=123),
    ],
)
def test_preflight_non_object_2xx_raises_uncached_while_404_still_caches_empty(bad_response):
    """A 2xx non-object preflight body must raise ChromaClientError without caching, while 404 still caches {}."""
    state = {"bad": True, "calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["bad"]:
            return bad_response
        return httpx.Response(200, json={"max_batch_size": 128, "supports_base64_encoding": True})

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ChromaClientError) as exc:
            client.get_pre_flight_checks()
        assert "type=" in str(exc.value)
        assert client._preflight is None

        assert client.supports_base64_encoding() is False
        assert client.get_max_batch_size() is None
        assert client._preflight is None

        state["bad"] = False
        caps = client.get_pre_flight_checks()
        assert caps == {"max_batch_size": 128, "supports_base64_encoding": True}
        assert client.supports_base64_encoding() is True
        assert client.get_max_batch_size() == 128
        assert state["calls"] == 4


def test_endpoint_and_redirect_edge_cases():
    """Verify last-@ redirect redaction, IPv6 %25 zone-ID decoding for probe_host, bare host:abc rejection, and URL control-char rejection."""
    # 1. Redirect Location with multiple '@' signs must redact up to the LAST '@' in authority (matching urllib).
    def redir_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/collections/multi-at"):
            return httpx.Response(
                307,
                headers={"Location": "https://alice@corp:mysecret@other.example/api?token=qsecret"},
                text="",
            )
        if request.url.path.endswith("/collections/path-at"):
            return httpx.Response(
                307,
                headers={"Location": "https://other.example/@user/path?token=qsecret"},
                text="",
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(redir_handler)) as client:
        with pytest.raises(ChromaClientError) as exc1:
            client.get_collection("multi-at")
        msg1 = str(exc1.value)
        assert "alice" not in msg1
        assert "corp" not in msg1
        assert "mysecret" not in msg1
        assert "qsecret" not in msg1
        assert "other.example/api" in msg1

        with pytest.raises(ChromaClientError) as exc2:
            client.get_collection("path-at")
        msg2 = str(exc2.value)
        assert "qsecret" not in msg2
        assert "https://other.example/@user/path" in msg2

    # 2. Percent-encoded IPv6 zone ID must decode %25 -> % for socket probe_host while keeping RFC 6874 %25 in api_url.
    api_url, probe_host, probe_port, use_ssl = resolve_chroma_endpoint("http://[fe80::1%25eth0]:8100", 8100)
    assert api_url == "http://[fe80::1%25eth0]:8100/api/v2"
    assert probe_host == "fe80::1%eth0"
    assert probe_port == 8100
    assert use_ssl is False

    api_url2, probe_host2, probe_port2, _ = resolve_chroma_endpoint("[fe80::1%25eth0]:8200", 8100)
    assert api_url2 == "http://[fe80::1%25eth0]:8200/api/v2"
    assert probe_host2 == "fe80::1%eth0"
    assert probe_port2 == 8200

    api_url3, probe_host3, probe_port3, _ = resolve_chroma_endpoint("fe80::1%eth0", 8100)
    assert api_url3 == "http://[fe80::1%25eth0]:8100/api/v2"
    assert probe_host3 == "fe80::1%eth0"
    assert probe_port3 == 8100

    # 3. Bare host:abc (non-numeric port) and empty host :8100 must be rejected.
    for bad_port_host in ("chroma:abc", ":8100", "chroma:"):
        with pytest.raises(ValueError):
            resolve_chroma_endpoint(bad_port_host, 8100)

    # 4. Control characters and whitespace must be rejected in full URLs as well as bare hosts.
    for ctrl_url in (
        "http://chroma:8100/a\r\nb",
        "http://chroma\x00.local:8100",
        "https://chroma:8443/path with space",
        "http://chroma:8100/tab\there",
    ):
        with pytest.raises(ValueError):
            resolve_chroma_endpoint(ctrl_url, 8100)


def test_redact_url_for_error_handles_hash_and_question_in_userinfo():
    """A1: Credentials containing '#' or '?' must be redacted before query/fragment stripping."""
    from src.chroma_http import _redact_url_for_error

    # Direct helper coverage: '#' and '?' in userinfo, multiple '@', '@' in path, IPv6, no-scheme.
    cases = [
        ("https://admin:sup#ersecret@host:8443", "https://***@host:8443"),
        ("https://admin:sup?ersecret@host:8443/api?tok=qsecret#frag", "https://***@host:8443/api"),
        ("https://admin:sup#er/secret@host:8443/api?tok=qsecret", "https://***@host:8443/api"),
        (
            "https://alice@corp:p#w?x@other.example:8443/@user/path?token=qsecret",
            "https://***@other.example:8443/@user/path",
        ),
        ("https://other.example/@user/path?token=qsecret", "https://other.example/@user/path"),
        ("https://admin:sup#ersecret@[::1]:8443/v2?k=v", "https://***@[::1]:8443/v2"),
        (
            "https://admin:sup?ersecret@[fe80::1%25eth0]:8443?q=1",
            "https://***@[fe80::1%25eth0]:8443",
        ),
        ("admin:sup#ersecret@host:8443", "***@host:8443"),
        ("admin:sup?ersecret@[::1]:8443", "***@[::1]:8443"),
        ("other.example/@user/path?q=1", "other.example/@user/path"),
    ]
    for raw, expected in cases:
        redacted = _redact_url_for_error(raw)
        assert redacted == expected, f"raw={raw!r} got={redacted!r} expected={expected!r}"
        for leaked in ("admin", "sup", "ersecret", "alice", "corp", "qsecret"):
            assert leaked not in redacted

    # resolve_chroma_endpoint ValueError must not echo any credential fragment.
    for bad_url in (
        "https://admin:sup#ersecret@host:8443",
        "https://admin:sup?ersecret@host:8443",
        "https://admin:sup#ersecret@[::1]:8443",
        "http://admin:sup#ersecret@host:8100/a\r\nb",
    ):
        with pytest.raises(ValueError) as exc:
            resolve_chroma_endpoint(bad_url, 8100)
        msg = str(exc.value)
        for leaked in ("admin", "sup", "ersecret"):
            assert leaked not in msg, f"leaked {leaked!r} in {msg!r}"

    # Redirect Location containing '#' or '?' inside userinfo must also redact cleanly
    # (both when httpx rejects the Location header before _raise_for_response and when _raise_for_response handles it).
    def redir_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/collections/hash-pw"):
            return httpx.Response(
                307,
                headers={"Location": "https://admin:sup#ersecret@evil.example/api?tok=qsecret"},
                text="",
            )
        if request.url.path.endswith("/collections/hash-num-pw"):
            return httpx.Response(
                307,
                headers={"Location": "https://admin:9999#ersecret@evil.example/api?tok=qsecret"},
                text="",
            )
        if request.url.path.endswith("/collections/qmark-ipv6"):
            return httpx.Response(
                307,
                headers={"Location": "https://admin:9999?ersecret@[::1]:8443/@user/path?tok=qsecret"},
                text="",
            )
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(redir_handler)) as client:
        with pytest.raises(ChromaClientError) as exc1:
            client.get_collection("hash-pw")
        msg1 = str(exc1.value)
        for leaked in ("admin", "sup", "ersecret", "qsecret"):
            assert leaked not in msg1

        with pytest.raises(ChromaClientError) as exc1b:
            client.get_collection("hash-num-pw")
        msg1b = str(exc1b.value)
        for leaked in ("admin", "9999", "ersecret", "qsecret"):
            assert leaked not in msg1b
        assert "https://***@evil.example/api" in msg1b

        with pytest.raises(ChromaClientError) as exc2:
            client.get_collection("qmark-ipv6")
        msg2 = str(exc2.value)
        for leaked in ("admin", "9999", "ersecret", "qsecret"):
            assert leaked not in msg2
        assert "https://***@[::1]:8443/@user/path" in msg2


def test_exception_chains_do_not_leak_secrets_in_formatted_traceback(monkeypatch):
    """A2: Chained causes must not expose raw server text or configured secrets in tracebacks."""
    import traceback

    secret = "tb-secret-998877"
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "token")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", secret)
    monkeypatch.delenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", raising=False)

    # 1. heartbeat() non-integer value containing secret
    def hb_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"nanosecond heartbeat": f"bad-hb-{secret}"})

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(hb_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_hb:
            client.heartbeat()
        tb_hb = "".join(traceback.format_exception(type(exc_hb.value), exc_hb.value, exc_hb.value.__traceback__))
        assert exc_hb.value.__cause__ is None
        assert secret not in tb_hb

    # 2. _decode_json_body() invalid UTF-8 / malformed JSON echoing secret
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"not-json-{secret}".encode("utf-8"))

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(bad_json_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_json:
            client.heartbeat()
        tb_json = "".join(
            traceback.format_exception(type(exc_json.value), exc_json.value, exc_json.value.__traceback__)
        )
        assert exc_json.value.__cause__ is None
        assert secret not in tb_json

    # 3. _request() httpx.HTTPError carrying secret in transport message
    def err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"dial failed with {secret}")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(err_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_req:
            client.heartbeat()
        tb_req = "".join(
            traceback.format_exception(type(exc_req.value), exc_req.value, exc_req.value.__traceback__)
        )
        assert exc_req.value.__cause__ is None
        assert secret not in tb_req

    # 4. ChromaCollection._resolve_client() failure carrying secret
    def col_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "c1", "name": "test", "metadata": {}})

    def broken_resolver() -> ChromaHttpClient:
        raise RuntimeError(f"resolver exploded with {secret}")

    client = ChromaHttpClient(
        "127.0.0.1",
        8100,
        transport=httpx.MockTransport(col_handler),
        client_resolver=broken_resolver,
    )
    col = client.get_collection("test")
    client.close()
    with pytest.raises(ChromaClientError) as exc_res:
        col.count()
    tb_res = "".join(
        traceback.format_exception(type(exc_res.value), exc_res.value, exc_res.value.__traceback__)
    )
    assert exc_res.value.__cause__ is None
    assert secret not in tb_res


def test_scrubbing_handles_repr_escaped_secrets_and_basic_auth_parts(monkeypatch):
    """A3: Secrets with backslashes/quotes must not bypass repr/JSON scrubbing; Basic user/pass scrubbed individually."""
    # 1. Secrets containing backslash, single quote, and double quote
    for raw_secret in (
        r"tok\backslash-111",
        "tok'single-222",
        'tok"double-333',
        "tok\\mix'and\"444",
    ):
        monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "token")
        monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", raw_secret)
        monkeypatch.delenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", raising=False)

        def handler(request: httpx.Request, s: str = raw_secret) -> httpx.Response:
            if request.url.path.endswith("/collections/malformed"):
                # Both single and double quotes present in same string to force repr escaping
                return httpx.Response(200, json=[f"quote ' and \" with {s}"])
            return httpx.Response(401, text=json.dumps({"echo": s}))

        with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ChromaClientError) as exc_m:
                client.get_collection("malformed")
            msg_m = str(exc_m.value)
            assert raw_secret not in msg_m
            assert repr(raw_secret)[1:-1] not in msg_m
            assert json.dumps(raw_secret)[1:-1] not in msg_m
            assert "[REDACTED]" in msg_m

            with pytest.raises(ChromaClientError) as exc_e:
                client.get_collection("err")
            msg_e = str(exc_e.value)
            assert raw_secret not in msg_e
            assert json.dumps(raw_secret)[1:-1] not in msg_e
            assert "[REDACTED]" in msg_e

    # 2. Basic auth: password and username echoed alone (including quotes/backslash in password)
    basic_user = "alice99"
    basic_pass = "p\\ass'wo\"rd88"
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "basic")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", f"{basic_user}:{basic_pass}")

    def basic_parts_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/collections/pass-only"):
            return httpx.Response(401, text=f"Rejected password {basic_pass}")
        if request.url.path.endswith("/collections/user-only"):
            return httpx.Response(200, json=[f"user={basic_user} pw={basic_pass}"])
        return httpx.Response(500, text="unexpected")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(basic_parts_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_p:
            client.get_collection("pass-only")
        msg_p = str(exc_p.value)
        assert basic_pass not in msg_p
        assert "p\\ass" not in msg_p
        assert "[REDACTED]" in msg_p

        with pytest.raises(ChromaClientError) as exc_u:
            client.get_collection("user-only")
        msg_u = str(exc_u.value)
        assert basic_user not in msg_u
        assert basic_pass not in msg_u
        assert repr(basic_pass)[1:-1] not in msg_u
        assert "[REDACTED]" in msg_u

    # 3. Direct Authorization: Basic header without env vars must also scrub user/pass parts
    monkeypatch.delenv("CHROMA_CLIENT_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("CHROMA_CLIENT_AUTH_CREDENTIALS", raising=False)
    raw_hdr_b64 = base64.b64encode(b"hdruser7:hdrpass9").decode("ascii")

    def hdr_basic_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="denied hdruser7 and hdrpass9")

    with ChromaHttpClient(
        "127.0.0.1",
        8100,
        headers={"Authorization": f"Basic {raw_hdr_b64}"},
        transport=httpx.MockTransport(hdr_basic_handler),
    ) as client:
        with pytest.raises(ChromaClientError) as exc_h:
            client.get_collection("hdr")
        msg_h = str(exc_h.value)
        assert "hdruser7" not in msg_h
        assert "hdrpass9" not in msg_h

    # 4. Short (< 3 chars) Basic username must NOT mangle unrelated text
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "basic")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "ab:longpass777")

    def short_user_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="about ab_unrelated longpass777")

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(short_user_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_s:
            client.get_collection("short")
        msg_s = str(exc_s.value)
        assert "about" in msg_s
        assert "longpass777" not in msg_s


def test_malformed_payload_is_bounded_without_full_repr_and_trace_id_is_scrubbed_and_bounded(monkeypatch):
    """A4: Large malformed 2xx bodies are bounded without full repr; chroma-trace-id is scrubbed and bounded."""
    from src.chroma_http import _format_malformed_payload

    class _BoomRepr:
        def __repr__(self) -> str:
            raise AssertionError("_BoomRepr.__repr__ must not be called for elements past the bound")

    huge_list = [f"item-{i}" for i in range(10)] + [_BoomRepr()] + [f"tail-{i}" for i in range(1000)]
    formatted_list = _format_malformed_payload("Unexpected list", huge_list)
    assert "(type=list)" in formatted_list
    assert len(formatted_list) <= 350

    huge_dict = {f"k{i}": i for i in range(10)}
    huge_dict["boom"] = _BoomRepr()
    formatted_dict = _format_malformed_payload("Unexpected dict", huge_dict)
    assert "(type=dict)" in formatted_dict
    assert len(formatted_dict) <= 350

    # chroma-trace-id scrubbing and bounding
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_PROVIDER", "token")
    monkeypatch.setenv("CHROMA_CLIENT_AUTH_CREDENTIALS", "trace-secret-4242")
    monkeypatch.delenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER", raising=False)

    def trace_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            headers={
                "chroma-trace-id": f"Bearer bearer-leak-999 trace-secret-4242 {'z' * 500}",
            },
            text="server error",
        )

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(trace_handler)) as client:
        with pytest.raises(ChromaClientError) as exc:
            client.get_collection("trace-test")
        msg = str(exc.value)
        tid = exc.value.trace_id or ""
        assert "trace-secret-4242" not in msg
        assert "trace-secret-4242" not in tid
        assert "bearer-leak-999" not in msg
        assert "bearer-leak-999" not in tid
        assert "...(truncated)" in tid
        assert len(tid) <= 160


def test_unencoded_slash_in_userinfo_does_not_leak_partial_credentials():
    """Unencoded '/' in userinfo must not leak partial credentials from parsed.port or _redact_url_for_error."""
    from src.chroma_http import _redact_url_for_error

    # 1. resolve_chroma_endpoint("https://user:pa/ss@host:8443", 8000) must not leak user, pa, or ss
    with pytest.raises(ValueError) as exc:
        resolve_chroma_endpoint("https://user:pa/ss@host:8443", 8000)
    msg = str(exc.value)
    assert msg == "Invalid Chroma port in URL"
    assert exc.value.__cause__ is None
    for leaked in ("user", "pa", "ss"):
        assert leaked not in msg

    # 2. _redact_url_for_error must redact unencoded '/' in userinfo while preserving host:port and IPv6 URLs
    assert _redact_url_for_error("https://user:pa/ss@host:8443") == "https://***@host:8443"
    assert _redact_url_for_error("https://user:pa/ss@evil.example/") == "https://***@evil.example/"
    assert _redact_url_for_error("user:pa/ss@host:8443") == "***@host:8443"
    assert _redact_url_for_error("host:8443/users/a@b") == "host:8443/users/a@b"
    assert _redact_url_for_error("https://host:8443/users/a@b") == "https://host:8443/users/a@b"
    assert _redact_url_for_error("https://[::1]:8443/users/a@b") == "https://[::1]:8443/users/a@b"
    assert _redact_url_for_error("https://[::1]/users/a@b") == "https://[::1]/users/a@b"
    assert _redact_url_for_error("https://host:8443/api") == "https://host:8443/api"

    # 3. 3xx Location header of https://user:pa/ss@evil.example/ must not echo pa or ss
    def redir_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            307,
            headers={"Location": "https://user:pa/ss@evil.example/"},
            text="",
        )

    with ChromaHttpClient("127.0.0.1", 8100, transport=httpx.MockTransport(redir_handler)) as client:
        with pytest.raises(ChromaClientError) as exc_redir:
            client.get_collection("slash-redir")
        msg_redir = str(exc_redir.value)
        for leaked in ("user", "pa", "ss"):
            assert leaked not in msg_redir

        # Also exercise _raise_for_response directly with the same Location header
        raw_resp = httpx.Response(307, headers={"Location": "https://user:pa/ss@evil.example/"}, text="")
        with pytest.raises(ChromaClientError) as exc_direct:
            client._raise_for_response(raw_resp)
        msg_direct = str(exc_direct.value)
        for leaked in ("user", "pa", "ss"):
            assert leaked not in msg_direct
        assert "https://***@evil.example/" in msg_direct
