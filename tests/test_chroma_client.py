"""Regression tests for the ChromaDB singleton client (issue #326).

Covers the fast-fail preflight (so an unreachable ChromaDB doesn't block
startup for the full OS connection timeout) and the rule that a failed
connection must not poison the cached singleton.
"""
import socket
import time

import pytest

import src.chroma_client as cc


@pytest.fixture
def closed_port():
    """Reserve a port without listening, so another worker cannot take it."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        yield reserved.getsockname()[1]


def test_port_open_false_for_closed_port_and_is_fast(closed_port):
    t0 = time.monotonic()
    assert cc._port_open("127.0.0.1", closed_port, timeout=1.0) is False
    # The whole point: we fail fast, nowhere near the 30-60s OS timeout.
    assert time.monotonic() - t0 < 5.0


def test_port_open_true_for_listening_socket():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    host, port = srv.getsockname()
    try:
        assert cc._port_open(host, port, timeout=1.0) is True
    finally:
        srv.close()


def test_get_chroma_client_does_not_cache_when_unreachable(monkeypatch, closed_port):
    cc.reset_client()
    monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
    monkeypatch.setenv("CHROMADB_PORT", str(closed_port))
    with pytest.raises(RuntimeError):
        cc.get_chroma_client()
    # A failed connection must leave the singleton unset so a later call
    # (once ChromaDB is up) can succeed.
    assert cc._client is None


def test_get_chroma_client_closes_pool_when_heartbeat_fails(monkeypatch):
    cc.reset_client()
    closed = {"count": 0}

    class _FailingClient:
        def __init__(self, **_kwargs):
            pass

        def heartbeat(self):
            raise RuntimeError("server starting")

        def close(self):
            closed["count"] += 1

    monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
    monkeypatch.setenv("CHROMADB_PORT", "8100")
    monkeypatch.setattr(cc, "_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(cc, "ChromaHttpClient", _FailingClient)

    with pytest.raises(RuntimeError, match="server starting"):
        cc.get_chroma_client()

    assert cc._client is None
    assert closed["count"] == 1


def test_reset_client_closes_cached_pool(monkeypatch):
    cc.reset_client()
    closed = {"count": 0}

    class _HealthyClient:
        def __init__(self, **_kwargs):
            pass

        def heartbeat(self):
            return 123456

        def close(self):
            closed["count"] += 1

    monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
    monkeypatch.setenv("CHROMADB_PORT", "8100")
    monkeypatch.setattr(cc, "_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(cc, "ChromaHttpClient", _HealthyClient)

    first = cc.get_chroma_client()
    assert cc.get_chroma_client() is first

    cc.reset_client()
    assert cc._client is None
    assert closed["count"] == 1


@pytest.mark.parametrize("raw_value", ["", "   ", "not-a-number"])
def test_import_survives_blank_or_malformed_connect_timeout(raw_value):
    """Importing src.chroma_client must never fail on blank/malformed CHROMADB_CONNECT_TIMEOUT."""
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env["CHROMADB_CONNECT_TIMEOUT"] = raw_value
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import src.chroma_client as cc; print(cc._CONNECT_TIMEOUT, cc._connect_timeout())",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.strip() == "2.0 2.0"


@pytest.mark.parametrize("bad_value", ["", "   ", "abc", "nan", "NaN", "inf", "+inf", "-inf", "infinity"])
def test_connect_timeout_rejects_malformed_and_non_finite_values(monkeypatch, bad_value):
    monkeypatch.setenv("CHROMADB_CONNECT_TIMEOUT", bad_value)
    assert cc._connect_timeout() == 2.0


def test_connect_timeout_honors_valid_values_and_floor(monkeypatch):
    monkeypatch.delenv("CHROMADB_CONNECT_TIMEOUT", raising=False)
    assert cc._connect_timeout() == 2.0

    monkeypatch.setenv("CHROMADB_CONNECT_TIMEOUT", "4.5")
    assert cc._connect_timeout() == 4.5

    monkeypatch.setenv("CHROMADB_CONNECT_TIMEOUT", "0.02")
    assert cc._connect_timeout() == 0.1

    monkeypatch.setenv("CHROMADB_CONNECT_TIMEOUT", "-3.0")
    assert cc._connect_timeout() == 0.1


def _start_stub_chroma_server(*, block_count_once: bool = False):
    """Start a minimal loopback Chroma v2 HTTP server for lifecycle tests."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {
        "gate_entered": threading.Event(),
        "gate_release": threading.Event(),
        "block_next_count": block_count_once,
        "rows": {},  # collection_id -> {id: (doc, meta, emb)}
        "collections": {},  # name -> id
        "next_id": 1,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8")) if raw else {}

        def do_GET(self):
            if self.path.endswith("/heartbeat"):
                self._send(200, {"nanosecond heartbeat": 123456})
                return
            if self.path.endswith("/pre-flight-checks"):
                self._send(200, {"max_batch_size": 1000, "supports_base64_encoding": False})
                return
            if "/collections/" in self.path and self.path.endswith("/count"):
                cid = self.path.split("/collections/")[1].split("/")[0]
                if state["block_next_count"]:
                    state["block_next_count"] = False
                    state["gate_entered"].set()
                    state["gate_release"].wait(timeout=5.0)
                self._send(200, len(state["rows"].get(cid, {})))
                return
            if "/collections/" in self.path:
                name = self.path.split("/collections/")[1].split("?")[0]
                cid = state["collections"].get(name)
                if cid is None:
                    self._send(404, {"error": "NotFoundError", "message": f"Collection {name} not found"})
                else:
                    self._send(200, {"id": cid, "name": name, "metadata": {}})
                return
            self._send(404, {"error": "NotFoundError", "message": "not found"})

        def do_POST(self):
            body = self._read_json()
            if self.path.endswith("/collections"):
                name = body["name"]
                cid = state["collections"].get(name)
                if cid is None:
                    cid = f"col-{state['next_id']}"
                    state["next_id"] += 1
                    state["collections"][name] = cid
                    state["rows"][cid] = {}
                self._send(200, {"id": cid, "name": name, "metadata": body.get("metadata") or {}})
                return
            if "/collections/" in self.path:
                parts = self.path.split("/collections/")[1].split("/")
                cid, action = parts[0], parts[1]
                store = state["rows"].setdefault(cid, {})
                if action in ("add", "upsert"):
                    ids = body.get("ids") or []
                    docs = body.get("documents") or [None] * len(ids)
                    metas = body.get("metadatas") or [None] * len(ids)
                    embs = body.get("embeddings") or [None] * len(ids)
                    for i, row_id in enumerate(ids):
                        store[row_id] = (docs[i], metas[i], embs[i])
                    self._send(201, True)
                    return
                if action == "get":
                    want = body.get("ids")
                    keys = [k for k in want if k in store] if want is not None else list(store.keys())
                    self._send(
                        200,
                        {
                            "ids": keys,
                            "documents": [store[k][0] for k in keys],
                            "metadatas": [store[k][1] for k in keys],
                            "embeddings": None,
                        },
                    )
                    return
                if action == "query":
                    keys = list(store.keys())[: int(body.get("n_results", 5))]
                    self._send(
                        200,
                        {
                            "ids": [keys],
                            "documents": [[store[k][0] for k in keys]],
                            "metadatas": [[store[k][1] for k in keys]],
                            "distances": [[0.1 for _ in keys]],
                        },
                    )
                    return
            self._send(404, {"error": "NotFoundError", "message": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, srv.server_address[1], state


def test_collection_handle_survives_reset_client_and_closes_old_pool(monkeypatch):
    srv, port, _state = _start_stub_chroma_server()
    try:
        cc.reset_client()
        monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
        monkeypatch.setenv("CHROMADB_PORT", str(port))

        first = cc.get_chroma_client()
        col = first.get_or_create_collection("demo")
        col.add(ids=["row-1"], embeddings=[[0.1, 0.2]], documents=["hello"])
        assert col.count() == 1

        cc.reset_client()
        assert first._http.is_closed is True

        # Held collection handle must transparently resolve the current singleton client.
        assert col.count() == 1
        second = cc.get_chroma_client()
        assert second is not first
        assert second._http.is_closed is False
    finally:
        cc.reset_client()
        srv.shutdown()
        srv.server_close()


def test_inflight_collection_call_completes_across_reset_client_then_closes_old_pool(monkeypatch):
    import threading

    srv, port, state = _start_stub_chroma_server(block_count_once=True)
    try:
        cc.reset_client()
        monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
        monkeypatch.setenv("CHROMADB_PORT", str(port))

        first = cc.get_chroma_client()
        col = first.get_or_create_collection("demo")
        col.add(ids=["row-1"], embeddings=[[0.1, 0.2]], documents=["hello"])

        outcome = {}

        def run_count():
            try:
                outcome["count"] = col.count()
            except Exception as exc:
                outcome["exc"] = exc

        worker = threading.Thread(target=run_count)
        worker.start()
        assert state["gate_entered"].wait(timeout=5.0)

        # Reset while the HTTP call is in flight: must not kill the active socket.
        cc.reset_client()
        assert first._http.is_closed is False

        state["gate_release"].set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert "exc" not in outcome, outcome.get("exc")
        assert outcome["count"] == 1
        # Once the in-flight call finishes, the old pool must be closed (no leak).
        assert first._http.is_closed is True

        # Subsequent call on the same handle must use a fresh singleton client.
        assert col.count() == 1
        assert cc.get_chroma_client() is not first
    finally:
        state["gate_release"].set()
        cc.reset_client()
        srv.shutdown()
        srv.server_close()


def test_memory_vector_store_handle_survives_reset_client_and_closes_old_pool(monkeypatch, tmp_path):
    import src.embedding_lanes as el
    from src.memory_vector import MemoryVectorStore

    class _FakeEmbedder:
        model = "fake-fastembed"
        url = ""

        def get_sentence_embedding_dimension(self):
            return 2

        def encode(self, texts, normalize_embeddings=True):
            return [[0.5, 0.5] for _ in texts]

    srv, port, _state = _start_stub_chroma_server()
    try:
        cc.reset_client()
        monkeypatch.setenv("CHROMADB_HOST", "127.0.0.1")
        monkeypatch.setenv("CHROMADB_PORT", str(port))
        monkeypatch.setattr(el, "_build_custom_client", lambda: None)
        monkeypatch.setattr(el, "_build_fastembed_client", lambda: _FakeEmbedder())

        store = MemoryVectorStore(str(tmp_path))
        assert store.healthy is True
        store.add("mem-1", "User prefers coffee at 93C")
        assert store.count() == 1

        old_client = cc.get_chroma_client()
        # Simulate routes/embedding_routes.py calling reset_client() without resetting MemoryVectorStore.
        cc.reset_client()
        assert old_client._http.is_closed is True

        assert store.count() == 1
        store.add("mem-2", "User prefers tea at 80C")
        assert store.count() == 2
        hits = store.search("coffee", k=2)
        assert any(h["memory_id"] == "mem-1" for h in hits)
        assert cc.get_chroma_client() is not old_client
    finally:
        cc.reset_client()
        srv.shutdown()
        srv.server_close()
