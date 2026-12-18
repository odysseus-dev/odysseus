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
