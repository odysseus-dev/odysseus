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
import os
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
# Cloud metadata endpoints outside link-local (169.254.0.0/16, fe80::/10):
# Alibaba's metadata IP sits in shared space (100.64.0.0/10) and AWS's IPv6
# IMDS sits in ULA space (fc00::/7), so both would otherwise pass local-first
# checks when block_private=False.
_METADATA_IPS = frozenset({
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
})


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
    elif isinstance(ip, ipaddress.IPv6Address):
        # 6to4 (2002::/16) embeds an IPv4 destination; always evaluate under
        # strict policy so transition addresses cannot tunnel into private,
        # shared, loopback, or metadata IPv4 space.
        if ip.sixtofour is not None:
            reason = _classify(ip.sixtofour, block_private=True)
            if reason:
                return f"6to4 translated destination blocked: {reason}"
            if block_private:
                return f"IPv6 transition address blocked: {ip}"
            return None
        # Teredo (2001::/32) embeds (server_v4, client_v4); reject if either
        # embedded IPv4 is non-public.
        if ip.teredo is not None:
            for embedded in ip.teredo:
                reason = _classify(embedded, block_private=True)
                if reason:
                    return f"Teredo translated destination blocked: {reason}"
            if block_private:
                return f"IPv6 transition address blocked: {ip}"
            return None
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

    _HTTPCORE_TO_HTTPX_EXC = {
        _httpcore_mod.ConnectError: _httpx_mod.ConnectError,
        _httpcore_mod.ConnectTimeout: _httpx_mod.ConnectTimeout,
        _httpcore_mod.LocalProtocolError: _httpx_mod.LocalProtocolError,
        _httpcore_mod.NetworkError: _httpx_mod.NetworkError,
        _httpcore_mod.PoolTimeout: _httpx_mod.PoolTimeout,
        _httpcore_mod.ProtocolError: _httpx_mod.ProtocolError,
        _httpcore_mod.ProxyError: _httpx_mod.ProxyError,
        _httpcore_mod.ReadError: _httpx_mod.ReadError,
        _httpcore_mod.ReadTimeout: _httpx_mod.ReadTimeout,
        _httpcore_mod.RemoteProtocolError: _httpx_mod.RemoteProtocolError,
        _httpcore_mod.TimeoutException: _httpx_mod.TimeoutException,
        _httpcore_mod.UnsupportedProtocol: _httpx_mod.UnsupportedProtocol,
        _httpcore_mod.WriteError: _httpx_mod.WriteError,
        _httpcore_mod.WriteTimeout: _httpx_mod.WriteTimeout,
    }
    _BaseTransport = _httpx_mod.BaseTransport
    _AsyncBaseTransport = _httpx_mod.AsyncBaseTransport
    _SyncByteStream = _httpx_mod.SyncByteStream
    _AsyncByteStream = _httpx_mod.AsyncByteStream
    _AsyncNetworkBackend = _httpcore_mod.AsyncNetworkBackend
except Exception:  # pragma: no cover - optional runtime imports
    _httpx_mod = None
    _httpcore_mod = None
    _SyncBackend = object
    _SyncStream = None
    _ConnectError = OSError
    _ConnectTimeout = TimeoutError
    _map_exceptions = None
    _HTTPCORE_TO_HTTPX_EXC = {}
    _BaseTransport = object
    _AsyncBaseTransport = object
    _SyncByteStream = object
    _AsyncByteStream = object
    _AsyncNetworkBackend = object


class SafeOutboundBackend(_SyncBackend):
    """httpcore sync network backend enforcing outbound IP policy at connect time.

    Resolves each host once, validates every resolved IP with ``_classify``
    under ``block_private``, and connects directly to the already-vetted
    ``sockaddr``. This closes DNS-rebinding TOCTOU while keeping TLS SNI and
    certificate verification intact via ``SyncStream.start_tls``.
    """

    def __init__(
        self, *, block_private: bool = False, private_hosts: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.block_private = bool(block_private)
        self._private_hosts = private_hosts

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
        private = None
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0]).split("%")[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise _ConnectError(f"Invalid resolved IP: {ip_str}") from exc
            reason = _classify(ip, block_private=self.block_private)
            if reason:
                raise OutboundAddressBlocked(reason)
            private = private or _classify(ip, block_private=True)
        if private and self._private_hosts and not self._private_hosts(host):
            raise OutboundAddressBlocked(f"{private}. Nobody set up a model server on {host}")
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


def embedding_block_private() -> bool:
    """Use the same address policy for embedding probes and runtime clients."""
    return os.getenv("EMBEDDING_BLOCK_PRIVATE_IPS", "false").lower() == "true"


def validate_outbound_url(url: str, *, block_private: bool = False) -> str:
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


class _SafeSyncResponseStream(_SyncByteStream):
    """Sync httpx byte stream that cleanly closes the underlying httpcore response."""

    def __init__(self, core_response) -> None:
        self._core_response = core_response

    def __iter__(self):
        try:
            for chunk in self._core_response.stream:
                yield chunk
        except Exception as exc:
            mapped = _HTTPCORE_TO_HTTPX_EXC.get(type(exc))
            if mapped is not None:
                raise mapped(str(exc)) from exc
            raise

    def close(self) -> None:
        self._core_response.close()


def _pinned_ssl_context(mod, verify):
    """Build the TLS context for the pinned transports.

    Uses the same CA selection as a default httpx client: certifi, or the
    operator's SSL_CERT_FILE / SSL_CERT_DIR when set. In create_ssl_context,
    trust_env only selects those CA variables. Proxies are unaffected: the
    pinned pool never uses one, and safe_httpx_request's client keeps
    trust_env=False.
    """
    return mod.create_ssl_context(verify=verify, trust_env=True)


class SafeSyncTransport(_BaseTransport):
    """Sync httpx transport backed by a single DNS-pinned ConnectionPool."""

    def __init__(
        self,
        *,
        block_private: bool = False,
        verify=True,
        httpx_module=None,
        private_hosts: Optional[Callable[[str], bool]] = None,
    ) -> None:
        mod = httpx_module or _httpx_mod
        if mod is None:
            import httpx as mod
        self._httpx = mod
        ssl_context = _pinned_ssl_context(mod, verify)
        self._pool = _httpcore_mod.ConnectionPool(
            ssl_context=ssl_context,
            network_backend=SafeOutboundBackend(
                block_private=block_private,
                private_hosts=private_hosts,
            ),
        )

    def handle_request(self, request):
        core_req = _httpcore_mod.Request(
            method=request.method,
            url=_httpcore_mod.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            core_resp = self._pool.handle_request(core_req)
        except Exception as exc:
            mapped = _HTTPCORE_TO_HTTPX_EXC.get(type(exc))
            if mapped is not None:
                raise mapped(str(exc)) from exc
            raise
        return self._httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_SafeSyncResponseStream(core_resp),
            extensions=core_resp.extensions,
        )

    def close(self) -> None:
        self._pool.close()


class SafeAsyncOutboundBackend(_AsyncNetworkBackend):
    """httpcore async network backend enforcing outbound IP policy at connect time.

    When the policy allows private addresses, ``private_hosts`` can limit them to
    the hosts for which it returns True.
    """

    def __init__(
        self, *, block_private: bool = False, private_hosts: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.block_private = bool(block_private)
        self._private_hosts = private_hosts
        self._real = _httpcore_mod.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options=None,
    ):
        import asyncio

        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise _ConnectError(str(exc)) from exc
        if not infos:
            raise _ConnectError(f"Host {host} did not resolve")
        vetted_ips: list[str] = []
        seen: set[str] = set()
        private = None
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0]).split("%")[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError as exc:
                raise _ConnectError(f"Invalid resolved IP: {ip_str}") from exc
            reason = _classify(ip, block_private=self.block_private)
            if reason:
                raise OutboundAddressBlocked(reason)
            private = private or _classify(ip, block_private=True)
            if ip_str not in seen:
                seen.add(ip_str)
                vetted_ips.append(ip_str)
        if private and self._private_hosts and not await asyncio.to_thread(self._private_hosts, host):
            raise OutboundAddressBlocked(f"{private}. Nobody set up a model server on {host}")
        last_err: Optional[Exception] = None
        for ip_str in vetted_ips:
            try:
                return await self._real.connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_err = exc
        if last_err is not None:
            raise last_err
        raise _ConnectError(f"Could not connect to {host}:{port}")

    async def connect_unix_socket(self, path: str, timeout: Optional[float] = None, socket_options=None):
        raise OutboundAddressBlocked("Unix domain sockets are not allowed for outbound HTTP requests")

    async def sleep(self, seconds: float) -> None:
        await self._real.sleep(seconds)


class _SafeAsyncResponseStream(_AsyncByteStream):
    """Async httpx byte stream that cleanly closes the underlying httpcore response."""

    def __init__(self, core_response) -> None:
        self._core_response = core_response

    async def __aiter__(self):
        try:
            async for chunk in self._core_response.stream:
                yield chunk
        except Exception as exc:
            mapped = _HTTPCORE_TO_HTTPX_EXC.get(type(exc))
            if mapped is not None:
                raise mapped(str(exc)) from exc
            raise

    async def aclose(self) -> None:
        await self._core_response.aclose()


class SafeAsyncTransport(_AsyncBaseTransport):
    """Async httpx transport backed by a single DNS-pinned AsyncConnectionPool."""

    def __init__(
        self, *, block_private: bool = False, verify=True, httpx_module=None, limits=None, private_hosts=None,
    ) -> None:
        mod = httpx_module or _httpx_mod
        if mod is None:
            import httpx as mod
        self._httpx = mod
        ssl_context = _pinned_ssl_context(mod, verify)
        pool_options = {}
        if limits is not None:
            pool_options = {
                "max_connections": limits.max_connections,
                "max_keepalive_connections": limits.max_keepalive_connections,
                "keepalive_expiry": limits.keepalive_expiry,
            }
        self._pool = _httpcore_mod.AsyncConnectionPool(
            ssl_context=ssl_context,
            network_backend=SafeAsyncOutboundBackend(block_private=block_private, private_hosts=private_hosts),
            **pool_options,
        )

    async def handle_async_request(self, request):
        core_req = _httpcore_mod.Request(
            method=request.method,
            url=_httpcore_mod.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            core_resp = await self._pool.handle_async_request(core_req)
        except Exception as exc:
            mapped = _HTTPCORE_TO_HTTPX_EXC.get(type(exc))
            if mapped is not None:
                raise mapped(str(exc)) from exc
            raise
        return self._httpx.Response(
            status_code=core_resp.status,
            headers=core_resp.headers,
            stream=_SafeAsyncResponseStream(core_resp),
            extensions=core_resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def image_http_client(*, timeout, model_endpoint=False):
    """Connect directly to image destinations under their outbound policy."""
    import httpx
    from src.tls_overrides import llm_verify

    block_private = os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true"
    if model_endpoint:
        block_private |= os.getenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "false").lower() == "true"
    return httpx.AsyncClient(
        timeout=timeout,
        transport=SafeAsyncTransport(
            block_private=block_private, verify=llm_verify() if model_endpoint else True,
        ),
        trust_env=False,
        follow_redirects=False,
    )


async def post_notification(url: str, *, timeout: float = 10.0, **request):
    """POST to the address of a reminder channel, or raise ValueError when it is not allowed.

    Link-local and metadata addresses are always refused.
    REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS=true also refuses private ones, for
    locked-down deployments.
    """
    import httpx

    block_private = os.getenv("REMINDER_WEBHOOK_BLOCK_PRIVATE_IPS", "false").lower() == "true"
    allowed, reason = check_outbound_url(url, block_private=block_private)
    if not allowed:
        raise ValueError(f"URL rejected: {reason}")
    async with httpx.AsyncClient(
        timeout=timeout,
        transport=SafeAsyncTransport(block_private=block_private),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        return await client.post(url, **request)


def safe_httpx_request(
    method: str,
    url: str,
    *,
    block_private: bool = False,
    private_hosts: Optional[Callable[[str], bool]] = None,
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
    cleaned = validate_outbound_url(url, block_private=block_private)
    method_lower = str(method or "get").strip().lower()
    mod = httpx_module or _httpx_mod
    if mod is None:
        import httpx as mod

    transport = SafeSyncTransport(
        block_private=block_private,
        verify=verify,
        httpx_module=mod,
        private_hosts=private_hosts,
    )
    with mod.Client(
        transport=transport,
        follow_redirects=follow_redirects,
        trust_env=False,
    ) as client:
        return client.request(method_lower.upper(), cleaned, **kwargs)
