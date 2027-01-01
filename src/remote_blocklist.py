"""Admin-managed remote blocklist for the private browser."""

from __future__ import annotations

import ipaddress
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from src.url_safety import OutboundAddressBlocked, SafeAsyncTransport, check_outbound_url

MAX_DOMAINS = 1000
MAX_BYTES = 2_000_000
CACHE_TTL = 6 * 3600
_FAILURE_TTL = 300
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_cache: dict[str, tuple[float, frozenset[str]]] = {}
_failures: dict[str, tuple[float, str]] = {}


class BlocklistError(ValueError):
    """Invalid blocklist URL or payload."""


def normalize_blocklist_url(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 2048:
        raise BlocklistError("Blocklist URL is too long")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise BlocklistError("Enter a full http or https URL")
    if parsed.username or parsed.password:
        raise BlocklistError("Blocklist URL cannot contain credentials")
    return raw


def _domain_from_token(token: str) -> str:
    token = token.strip().strip("\"'").lower().rstrip(".")
    if not token:
        return ""
    if "://" in token:
        try:
            token = urlsplit(token).hostname or ""
        except ValueError:
            return ""
    token = token.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in token:
        token = token.split(":", 1)[0]
    token = token.lstrip("*.").lstrip(".")
    if not token or len(token) > 253:
        return ""
    try:
        ipaddress.ip_address(token)
        return ""
    except ValueError:
        pass
    if token in {"localhost", "localhost.localdomain"}:
        return ""
    if not _DOMAIN_RE.match(token):
        return ""
    return token


def parse_blocklist(text: str) -> frozenset[str]:
    domains: set[str] = set()
    for line in str(text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("!"):
            continue
        for token in re.split(r"[\s,]+", line):
            domain = _domain_from_token(token)
            if domain:
                domains.add(domain)
    if len(domains) > MAX_DOMAINS:
        raise BlocklistError(f"Blocklist has too many domains (max {MAX_DOMAINS})")
    return frozenset(domains)


async def fetch_blocklist(url: str, *, force: bool = False) -> frozenset[str]:
    url = normalize_blocklist_url(url)
    if not url:
        return frozenset()
    now = time.monotonic()
    cached = _cache.get(url)
    if not force and cached and now - cached[0] < CACHE_TTL:
        return cached[1]
    failed = _failures.get(url)
    if not force and failed and now - failed[0] < _FAILURE_TTL:
        raise BlocklistError(failed[1])

    try:
        domains = await _download_blocklist(url)
    except BlocklistError as exc:
        _failures[url] = (now, str(exc))
        raise
    _failures.pop(url, None)
    _cache[url] = (now, domains)
    return domains


async def _download_blocklist(url: str) -> frozenset[str]:
    current = url
    # The transport checks the address again at connect time, after the name lookup.
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(8.0, connect=5.0), trust_env=False,
        transport=SafeAsyncTransport(block_private=True),
    ) as client:
        for _ in range(4):
            ok, reason = check_outbound_url(current, block_private=True)
            if not ok:
                raise BlocklistError(f"Blocklist URL is not allowed: {reason}")
            try:
                response = await client.get(current, follow_redirects=False)
            except OutboundAddressBlocked as exc:
                raise BlocklistError(f"Blocklist URL is not allowed: {exc}") from exc
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location") or ""
                if not location:
                    raise BlocklistError("Blocklist URL redirected without a location")
                current = urljoin(current, location)
                continue
            if response.status_code >= 400:
                raise BlocklistError(f"Blocklist URL returned HTTP {response.status_code}")
            content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content_type and not (
                content_type.startswith("text/")
                or content_type in {"application/octet-stream", "application/text"}
            ):
                raise BlocklistError("Blocklist URL must return a plain-text list")
            data = response.content
            if len(data) > MAX_BYTES:
                raise BlocklistError("Blocklist is too large")
            return parse_blocklist(data.decode("utf-8", errors="replace"))
    raise BlocklistError("Blocklist URL redirected too many times")


def clear_cache(url: str | None = None) -> None:
    if url:
        _cache.pop(url, None)
        _failures.pop(url, None)
    else:
        _cache.clear()
        _failures.clear()
