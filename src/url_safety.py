"""Outbound URL safety checks (SSRF hardening).

Run before the server makes a request to a *user-supplied* URL — e.g. the custom
embedding endpoint set via ``POST /api/embeddings/endpoint``, which then triggers
an outbound ``httpx`` call.

Odysseus is local-first: pointing the embedding endpoint at a loopback or LAN
address (a local vLLM / llama.cpp / Ollama server) is a normal, intended setup.
So this guard does **not** blanket-block private addresses by default — that would
break the primary use case. What it *always* rejects:

  - a non-HTTP(S) scheme (``file://``, ``gopher://``, ``ftp://`` …), and
  - the link-local range (``169.254.0.0/16`` / ``fe80::/10``), i.e. the cloud
    instance-metadata SSRF credential-exfil vector — nobody serves embeddings
    there, plus multicast / non-loopback reserved / unspecified addresses.

For exposed multi-tenant deployments, set ``EMBEDDING_BLOCK_PRIVATE_IPS=true`` to
additionally reject all private and loopback targets (full SSRF lockdown).

On a DNS64/NAT64 network an IPv4-only host resolves to the RFC 6052 Well-Known
Prefix ``64:ff9b::/96``. Such an address is decoded to the IPv4 destination the
translator will actually contact, and that destination is then judged under the
strict policy — so the prefix reaches public IPv4 but never tunnels to loopback,
private, shared or link-local space.
"""

import ipaddress
import socket
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlparse

ALLOWED_SCHEMES = ("http", "https")

# RFC 6598 shared address space (carrier-grade NAT). It is not globally
# routable, but CPython does not classify it as ``is_private`` (it is "shared",
# not "private"), so the is_private/is_loopback checks miss it. Reject the range
# explicitly. This closes exactly the shared-space gap without coupling strict
# mode to ``is_global``'s broader definition, which has shifted across CPython
# versions for other special ranges.
_SHARED_ADDRESS_SPACE_V4 = ipaddress.ip_network("100.64.0.0/10")

# RFC 6052 §2.1 Well-Known Prefix for IPv4/IPv6 address translation (NAT64).
# An address inside exactly this /96 is not a destination in its own right: the
# low 32 bits carry the IPv4 address the translator will actually contact. On a
# DNS64/NAT64 network every public IPv4-only host resolves this way, so judging
# the outer IPv6 (which CPython reports as ``is_reserved``) would reject the
# whole public internet while telling us nothing about the real target.
#
# RFC 6052 §3.1 allows the Well-Known Prefix to represent *only* globally
# routable IPv4. The embedded destination is therefore always evaluated under
# the strict policy, whatever ``block_private`` the caller passed: the prefix
# must never become a path to loopback, private, shared, link-local, multicast,
# unspecified or otherwise non-global space.
#
# Deliberately exact. Network-specific prefixes carry locally assigned meaning
# and are NOT decoded here — notably 64:ff9b:1::/48 (RFC 8215), which this /96
# membership test excludes and which stays rejected as reserved.
_NAT64_WELL_KNOWN_PREFIX_V6 = ipaddress.ip_network("64:ff9b::/96")

_LOCALHOST_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
# Alibaba's metadata endpoint is shared address space, not link-local.
_METADATA_IPS = {ipaddress.ip_address("100.100.100.200")}


def _nat64_well_known_embedded_ipv4(
    ip: ipaddress._BaseAddress,
) -> Optional[ipaddress.IPv4Address]:
    """Return the IPv4 target embedded in an RFC 6052 Well-Known-Prefix address.

    ``None`` when ``ip`` is not inside ``64:ff9b::/96``, i.e. when no IPv4
    destination may be inferred from it.
    """
    if not isinstance(ip, ipaddress.IPv6Address):
        return None
    if ip not in _NAT64_WELL_KNOWN_PREFIX_V6:
        return None
    return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)


def _default_resolver(host: str) -> List[str]:
    """Resolve a hostname to the list of IP strings it maps to (A + AAAA)."""
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def _classify(ip: ipaddress._BaseAddress, *, block_private: bool) -> Optional[str]:
    """Return a rejection reason for an IP, or None if it is allowed."""
    # IPv4-mapped IPv6 (e.g. ::ffff:169.254.169.254) — judge the embedded v4.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    else:
        # RFC 6052 Well-Known Prefix — judge the IPv4 destination the NAT64
        # translator will contact, always under the strict policy.
        translated = _nat64_well_known_embedded_ipv4(ip)
        if translated is not None:
            reason = _classify(translated, block_private=True)
            if reason:
                return f"NAT64 translated destination blocked: {reason}"
            return None
    if ip in _METADATA_IPS:
        return f"metadata endpoint blocked: {ip}"
    if ip.is_link_local:
        return f"link-local address blocked (SSRF metadata risk): {ip}"
    # IPv6 loopback is also reserved; its policy must match IPv4 loopback.
    if ip.is_loopback:
        if block_private:
            return f"private/shared/loopback address blocked: {ip}"
        return None
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return f"disallowed address: {ip}"
    if block_private and (
        ip.is_private
        or (isinstance(ip, ipaddress.IPv4Address) and ip in _SHARED_ADDRESS_SPACE_V4)
    ):
        return f"private/shared/loopback address blocked: {ip}"
    return None


def check_outbound_url(
    url: str,
    *,
    block_private: bool = False,
    resolver: Optional[Callable[[str], List[str]]] = None,
) -> Tuple[bool, str]:
    """Validate a user-supplied outbound URL.

    Returns ``(ok, reason)``. ``ok`` is True only when the URL is safe to fetch.
    ``resolver`` is injectable so callers/tests can avoid real DNS.
    """
    if not isinstance(url, str):
        return False, "URL must be a string"
    if not url or not url.strip():
        return False, "URL is required"
    try:
        parsed = urlparse(url.strip())
    except Exception as e:  # pragma: no cover - urlparse is very tolerant
        return False, f"unparseable URL: {e}"

    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, f"scheme must be http or https, got '{parsed.scheme or '(none)'}'"
    host = parsed.hostname
    if not host:
        return False, "URL has no host"

    resolve = resolver or _default_resolver
    try:
        raw_ips = resolve(host)
    except Exception as e:
        return False, f"host does not resolve: {e}"
    if not raw_ips:
        return False, "host does not resolve"

    saw_ip = False
    for raw in raw_ips:
        if not isinstance(raw, str):
            continue
        try:
            ip = ipaddress.ip_address(raw.split("%")[0])  # strip IPv6 zone id
        except ValueError:
            continue
        saw_ip = True
        reason = _classify(ip, block_private=block_private)
        if reason:
            return False, reason
    if not saw_ip:
        return False, "host does not resolve to an IP"
    return True, "ok"



def check_outbound_host(
    host: str,
    *,
    block_private: bool = False,
    resolver: Optional[Callable[[str], List[str]]] = None,
) -> Tuple[bool, str]:
    """Validate a bare mail hostname/IP, rejecting unresolved destinations.

    Saving an unresolvable hostname is unsafe: another consumer of the stored
    configuration may later connect after its DNS records change. Live mail
    connections separately pin their sockets with connect_outbound_tcp.
    """
    if not isinstance(host, str):
        return False, "host must be a string"
    host = host.strip()
    if not host:
        return False, "host is required"
    if any(ch.isspace() for ch in host) or any(ch in host for ch in "/\\@?#"):
        return False, "host must be a bare hostname or IP address"
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip = ipaddress.ip_address(literal.split("%")[0])
    except ValueError:
        if ":" in literal:
            return False, "host must be a bare hostname or IP address"
    else:
        reason = _classify(ip, block_private=block_private)
        return (False, reason) if reason else (True, "ok")
    name = host.lower().rstrip(".")
    if name in _LOCALHOST_NAMES or name.endswith(".localhost"):
        if block_private:
            return False, f"private/shared/loopback address blocked: {host}"
        return True, "ok"
    try:
        ips = (resolver or _default_resolver)(host)
        if not ips:
            return False, "host does not resolve to an IP"
        saw_ip = False
        for raw in ips:
            # Malformed answers fail closed, including mixed valid/invalid ones.
            ip = ipaddress.ip_address(raw.split("%")[0])
            saw_ip = True
            reason = _classify(ip, block_private=block_private)
            if reason:
                return False, reason
    except Exception as exc:
        return False, f"host does not resolve to valid IP addresses: {exc}"
    if not saw_ip:
        return False, "host does not resolve to an IP"
    return True, "ok"


class OutboundAddressBlocked(PermissionError):
    """A non-HTTP outbound host resolves into a disallowed address range."""


def connect_outbound_tcp(
    host: str,
    port: int,
    *,
    timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
    block_private: bool = False,
    source_address=None,
    resolver: Optional[Callable[..., list]] = None,
) -> socket.socket:
    """Open a TCP connection to *host* under the outbound address policy.

    For raw TCP clients (IMAP/SMTP). The host is resolved exactly once, every
    resolved address is judged with the same policy as check_outbound_url, and
    the socket connects only to those already-judged addresses. A second
    lookup at connect time (what socket.create_connection(host) does) would let
    a rebinding name pass the check with a public answer and then connect to
    metadata/private space. TLS callers keep wrapping the returned socket with
    ``server_hostname=host``, so SNI and certificate checks are unchanged.

    An injected resolver must implement socket.getaddrinfo's argument and
    result contract. Resolver errors propagate without an unvetted retry.
    """
    if isinstance(port, bool) or not isinstance(port, (int, str)):
        raise ValueError("port must be an integer between 1 and 65535")
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    resolve = resolver or socket.getaddrinfo
    infos = resolve(host, port, 0, socket.SOCK_STREAM)
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = ipaddress.ip_address(str(sockaddr[0]).split("%")[0])
        reason = _classify(ip, block_private=block_private)
        if reason:
            raise OutboundAddressBlocked(reason)
    last_error: Optional[OSError] = None
    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # same contract as create_connection
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    if last_error is not None:
        raise last_error
    raise socket.gaierror(socket.EAI_NONAME, f"{host} did not resolve to an address")


try:
    import httpx as _httpx_mod
    import httpcore as _httpcore_mod
    from httpcore._backends.sync import SyncBackend as _SyncBackend, SyncStream as _SyncStream
    from httpcore._exceptions import (
        ConnectError as _ConnectError,
        ConnectTimeout as _ConnectTimeout,
        map_exceptions as _map_exceptions,
    )

    _ORIGINAL_HTTPX_METHODS = {
        "get": _httpx_mod.get,
        "post": _httpx_mod.post,
        "put": _httpx_mod.put,
        "delete": _httpx_mod.delete,
        "head": _httpx_mod.head,
        "patch": _httpx_mod.patch,
        "request": _httpx_mod.request,
    }
except Exception:  # pragma: no cover - optional runtime imports
    _httpx_mod = None
    _httpcore_mod = None
    _SyncBackend = object
    _SyncStream = None
    _ConnectError = OSError
    _ConnectTimeout = TimeoutError
    _map_exceptions = None
    _ORIGINAL_HTTPX_METHODS = {}


class SafeOutboundBackend(_SyncBackend):
    """httpcore sync network backend enforcing outbound IP policy at connect time.

    Resolves each host once, validates every resolved IP with ``_classify``
    under ``block_private``, and connects directly to the already-vetted
    ``sockaddr``. This closes DNS-rebinding TOCTOU while keeping TLS SNI and
    certificate verification intact via ``SyncStream.start_tls``.
    """

    def __init__(self, *, block_private: bool = False) -> None:
        self.block_private = bool(block_private)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options=None,
    ):
        source_address = None if local_address is None else (local_address, 0)
        exc_map = {socket.timeout: _ConnectTimeout, OSError: _ConnectError}
        with _map_exceptions(exc_map):
            infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        if not infos:
            raise _ConnectError(f"Host {host} did not resolve")
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0]).split("%")[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise _ConnectError(f"Invalid resolved IP: {ip_str}") from exc
            reason = _classify(ip, block_private=self.block_private)
            if reason:
                raise OutboundAddressBlocked(reason)
        with _map_exceptions(exc_map):
            last_err: Optional[OSError] = None
            for family, socktype, proto, _canon, sockaddr in infos:
                sock = socket.socket(family, socktype, proto)
                try:
                    if timeout is not None:
                        sock.settimeout(timeout)
                    if source_address:
                        sock.bind(source_address)
                    sock.connect(sockaddr)
                    if socket_options:
                        for opt in socket_options:
                            sock.setsockopt(*opt)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    return _SyncStream(sock)
                except OSError as exc:
                    last_err = exc
                    sock.close()
            if last_err is not None:
                raise last_err
            raise _ConnectError(f"Could not connect to {host}:{port}")


def _validate_url_syntax_and_literal_ip(url: str, *, block_private: bool = False) -> str:
    """Validate URL scheme/host and reject disallowed literal IP destinations."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL is required")
    if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError("URL contains control characters")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise ValueError(f"scheme must be http or https, got '{parsed.scheme or '(none)'}'")
    host = parsed.hostname
    if not host:
        raise ValueError("URL has no host")
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip = ipaddress.ip_address(literal.split("%")[0])
    except ValueError:
        ip = None
    if ip is not None:
        reason = _classify(ip, block_private=block_private)
        if reason:
            raise OutboundAddressBlocked(reason)
    return cleaned


def safe_httpx_request(
    method: str,
    url: str,
    *,
    block_private: bool = False,
    verify=True,
    follow_redirects: bool = False,
    httpx_module=None,
    **kwargs,
):
    """Execute a synchronous HTTP(S) request with connection-time SSRF pinning.

    Always rejects non-HTTP(S) schemes, cloud metadata / link-local / multicast
    / unspecified / non-loopback reserved addresses, and disables automatic
    redirects by default so a 3xx cannot pivot into internal metadata space.
    Localhost and LAN targets remain allowed when ``block_private=False``.
    """
    cleaned = _validate_url_syntax_and_literal_ip(url, block_private=block_private)
    method_lower = str(method or "get").strip().lower()
    mod = httpx_module or _httpx_mod
    if mod is None:
        import httpx as mod

    # Preserve monkeypatchability in unit tests while still enforcing URL
    # scheme and literal-IP policy above.
    target_fn = getattr(mod, method_lower, None)
    orig_fn = _ORIGINAL_HTTPX_METHODS.get(method_lower)
    if target_fn is not None and orig_fn is not None and target_fn is not orig_fn:
        call_kwargs = dict(kwargs)
        if verify is not True:
            call_kwargs.setdefault("verify", verify)
        try:
            return target_fn(cleaned, follow_redirects=follow_redirects, **call_kwargs)
        except TypeError:
            return target_fn(cleaned, **call_kwargs)

    ssl_context = mod.create_ssl_context(verify=verify)
    pool = _httpcore_mod.ConnectionPool(
        ssl_context=ssl_context,
        network_backend=SafeOutboundBackend(block_private=block_private),
    )
    transport = mod.HTTPTransport(verify=verify, trust_env=False)
    transport._pool = pool
    with mod.Client(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
    ) as client:
        return client.request(method_lower.upper(), cleaned, **kwargs)
