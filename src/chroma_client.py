"""
chroma_client.py

Singleton ChromaDB v2 HTTP client.
Connects to a ChromaDB instance running as a standalone service without
importing the third-party ``chromadb`` Python SDK.
"""

import logging
import math
import os
import socket
import threading

from src.chroma_http import (
    ChromaHttpClient,
    endpoint_uses_env_proxy,
    resolve_chroma_endpoint,
)

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

# A short connect probe so an unreachable ChromaDB fails fast instead of
# blocking on the OS connection timeout (~30-60s, WinError 10060 on Windows),
# which otherwise stalls app startup. Tunable via CHROMADB_CONNECT_TIMEOUT.
_CONNECT_TIMEOUT = 2.0


def _connect_timeout() -> float:
    raw = os.getenv("CHROMADB_CONNECT_TIMEOUT")
    if raw is None or not raw.strip():
        return _CONNECT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return _CONNECT_TIMEOUT
    if not math.isfinite(value):
        return _CONNECT_TIMEOUT
    return max(0.1, value)


def _port_open(host: str, port: int, timeout: float = None) -> bool:
    """Return True if a TCP connection to host:port succeeds within timeout."""
    probe_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        with socket.create_connection((probe_host, port), timeout=timeout or _connect_timeout()):
            return True
    except OSError:
        return False


def get_chroma_client():
    """Get or create the singleton ChromaDB v2 HTTP client."""
    global _client
    with _client_lock:
        if _client is not None:
            return _client

        host = os.getenv("CHROMADB_HOST", "localhost")
        port = int(os.getenv("CHROMADB_PORT", "8100"))
        timeout = _connect_timeout()
        api_url, probe_host, probe_port, _use_ssl = resolve_chroma_endpoint(host, port)

        if not endpoint_uses_env_proxy(api_url) and not _port_open(probe_host, probe_port, timeout=timeout):
            raise RuntimeError(
                f"ChromaDB is not reachable at {probe_host}:{probe_port}. Start the ChromaDB "
                f"service (e.g. `docker compose up chromadb`) or set CHROMADB_HOST / "
                f"CHROMADB_PORT to point at a running instance."
            )

        client = ChromaHttpClient(
            host=host,
            port=port,
            connect_timeout=timeout,
            client_resolver=get_chroma_client,
        )
        try:
            # Health check before caching: if the port is open but the service
            # is not healthy yet (e.g. still starting), close the pool and
            # leave _client unset so the next call retries cleanly.
            client.heartbeat()
        except Exception:
            client.close()
            raise

        _client = client
        logger.info("ChromaDB connected: %s", api_url)
        return _client


def reset_client():
    """Close and reset the singleton client (e.g. after config change)."""
    global _client
    with _client_lock:
        old = _client
        _client = None
    if old is not None and hasattr(old, "close"):
        try:
            old.close()
        except Exception:
            logger.debug("Ignoring error while closing ChromaDB client pool", exc_info=True)
