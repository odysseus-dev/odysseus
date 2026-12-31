# src/rate_limiter.py
"""Generic in-memory rate limiter - sliding window, keyed by trusted client IP."""

import ipaddress
import os
import threading
import time
from typing import Dict, List, Optional, Tuple


def _parse_ip(raw: str | None) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    text = str(raw or "").strip()
    if not text:
        return None
    # Strip optional brackets around IPv6 literal (e.g., "[::1]")
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def get_trusted_proxy_networks() -> Tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse explicit TRUSTED_PROXIES env var (comma-separated IPs or CIDRs).

    Empty by default so forwarded headers are NEVER trusted unless the operator
    explicitly configures trusted reverse proxy addresses.
    """
    raw = os.getenv("TRUSTED_PROXIES", "").strip()
    if not raw:
        return ()
    nets = []
    for entry in raw.split(","):
        token = entry.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return tuple(nets)


def is_trusted_proxy_peer(peer_host: str | None) -> bool:
    """Return True only when *peer_host* belongs to an explicitly configured TRUSTED_PROXIES entry."""
    addr = _parse_ip(peer_host)
    if addr is None:
        return False
    return any(addr in net for net in get_trusted_proxy_networks())


def extract_client_ip(request) -> str:
    """Extract canonical client IP for rate-limiting.

    Trusts forwarded headers (`X-Forwarded-For`, `CF-Connecting-IP`, `X-Real-IP`)
    ONLY when the direct TCP peer (`request.client.host`) is in `TRUSTED_PROXIES`.
    When trusted, walks `X-Forwarded-For` right-to-left and picks the first valid
    IP that is not itself a trusted proxy so client-prepended spoofed entries
    cannot bypass rate limits.
    """
    client = getattr(request, "client", None)
    peer = (getattr(client, "host", None) or "").strip() or "unknown"
    if not is_trusted_proxy_peer(peer):
        return peer

    headers = getattr(request, "headers", None) or {}
    xff = headers.get("x-forwarded-for") or ""
    if xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        for hop in reversed(hops):
            addr = _parse_ip(hop)
            if addr is None:
                continue
            if not is_trusted_proxy_peer(str(addr)):
                return str(addr)

    for hdr in ("cf-connecting-ip", "x-real-ip"):
        candidate = headers.get(hdr)
        addr = _parse_ip(candidate)
        if addr is not None and not is_trusted_proxy_peer(str(addr)):
            return str(addr)

    return peer


class RateLimiter:
    """Sliding-window rate limiter.

    Usage:
        limiter = RateLimiter(max_requests=5, window_seconds=60)
        if not limiter.check(ip):
            raise HTTPException(429, "Too many requests")
    """

    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window = window_seconds
        self._log: Dict[str, List[float]] = {}
        self._lock = threading.Lock()
        self._last_cleanup = time.monotonic()
        self._cleanup_interval = max(window_seconds * 2, 120)

    def check(self, key: str) -> bool:
        """Return True if the request is allowed, False if rate-limited."""
        now = time.monotonic()
        with self._lock:
            self._maybe_cleanup(now)
            timestamps = self._log.get(key, [])
            cutoff = now - self.window
            timestamps = [t for t in timestamps if t > cutoff]
            if len(timestamps) >= self.max_requests:
                self._log[key] = timestamps
                return False
            timestamps.append(now)
            self._log[key] = timestamps
            return True

    def is_full(self, key: str) -> bool:
        """Return True if the next ``check`` would be refused. Records nothing."""
        cutoff = time.monotonic() - self.window
        with self._lock:
            return sum(t > cutoff for t in self._log.get(key, ())) >= self.max_requests

    def _maybe_cleanup(self, now: float) -> None:
        """Periodically purge stale entries."""
        if now - self._last_cleanup < self._cleanup_interval:
            return
        self._last_cleanup = now
        cutoff = now - self.window
        stale = [k for k, v in self._log.items() if not v or v[-1] <= cutoff]
        for k in stale:
            del self._log[k]
