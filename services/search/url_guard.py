"""Strict public HTTP(S) URL validation for search results and snippet expansion."""

import ipaddress
import re
import socket
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from src.url_safety import (
    OutboundAddressBlocked,
    _LOCALHOST_NAMES,
    _classify,
    check_outbound_url,
    validate_outbound_url,
)

_EXTRA_LOCAL_HOSTNAMES = frozenset({"metadata", "metadata.google.internal"})
_BLOCKED_HOSTNAMES = _LOCALHOST_NAMES | _EXTRA_LOCAL_HOSTNAMES
_LOCAL_SUFFIXES = (
    ".local",
    ".localhost",
    ".localdomain",
    ".internal",
    ".lan",
    ".intranet",
    ".home.arpa",
)
_ALPHA_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")


def _parse_canonical_ip(host: str) -> Optional[ipaddress._BaseAddress]:
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        return ipaddress.ip_address(literal.split("%")[0])
    except ValueError:
        return None


def _is_noncanonical_ipv4(host: str) -> bool:
    """Detect shorthand, integer, octal, or hex IPv4 encodings (e.g. 127.1, 2130706433, 0x7f000001, 0177.0.0.1)."""
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return False
    canonical = str(ipaddress.IPv4Address(packed))
    return canonical != host


def _is_disallowed_hostname(host: str) -> bool:
    if not host:
        return True
    if host in _BLOCKED_HOSTNAMES:
        return True
    if any(host.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
        return True

    # Reject legacy/non-canonical numeric IPv4 forms outright.
    if _is_noncanonical_ipv4(host):
        return True

    ip = _parse_canonical_ip(host)
    if ip is not None:
        return _classify(ip, block_private=True) is not None

    # Reject single-label internal/Docker hostnames (e.g. "searxng", "internal-host")
    # and hosts without a valid alphabetic/punycode TLD.
    labels = host.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        return True
    if not _ALPHA_TLD_RE.match(labels[-1]):
        return True
    return False


def clean_public_http_url(
    value: Any,
    *,
    resolve_dns: bool = False,
    resolver: Optional[Callable[[str], List[str]]] = None,
    host_cache: Optional[Dict[str, bool]] = None,
) -> str:
    """Return a validated public http(s) URL, or '' if private, local, or invalid."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        cleaned = validate_outbound_url(raw, block_private=True)
        parsed = urlparse(cleaned)
    except (ValueError, OutboundAddressBlocked):
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if _is_disallowed_hostname(host):
        return ""
    if resolve_dns:
        if host_cache is not None and host in host_cache:
            return cleaned if host_cache[host] else ""
        ok, _reason = check_outbound_url(cleaned, block_private=True, resolver=resolver)
        if host_cache is not None:
            host_cache[host] = ok
        if not ok:
            return ""
    return cleaned
