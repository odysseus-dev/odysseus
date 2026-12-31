"""SSRF-guarded synchronous HTTP fetching primitives.

This module owns outbound URL classification, one-resolution-per-hop DNS
pinning, redirects, and response-body budgets.  It deliberately has no search
or content-extraction dependencies so callers outside search can reuse the
same transport boundary.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
import zlib
from typing import Callable, Iterable, cast
from urllib.parse import urljoin, urlparse

import httpcore
import httpx

from src.constants import WEB_FETCH_HARD_MAX_BYTES, WEB_FETCH_SOFT_MAX_BYTES


_FETCH_PROXY_ENV = "ODYSSEUS_FETCH_PROXY"
_NUMERIC_HOST_LABEL = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)", re.IGNORECASE)
_BLOCKED_PROXY_HOSTNAMES = frozenset({
    "localhost",
    "metadata",
    "metadata.google.internal",
})
_BLOCKED_PROXY_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".intranet",
)

_PRIVATE_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_private_address(addr: ipaddress._BaseAddress) -> bool:
    from src.url_safety import _classify

    if _classify(addr, block_private=True) is not None:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or any(addr in net for net in _PRIVATE_NETWORKS)
    )


def _resolve_hostname_ips(hostname: str) -> list[ipaddress._BaseAddress]:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return []
    out = []
    for info in infos:
        try:
            out.append(ipaddress.ip_address(info[4][0]))
        except Exception:
            continue
    return out


def _fetch_proxy_url() -> str | None:
    """Return the operator-configured fetch proxy, if any.

    This is deliberately opt-in and separate from HTTP(S)_PROXY: when set, web
    fetches hand destination resolution to the operator's egress proxy, so the
    proxy must reject private destinations after resolving them.
    """

    raw = os.environ.get(_FETCH_PROXY_ENV, "").strip()
    return raw or None


def _validate_fetch_proxy_url(proxy_url: str) -> str:
    if any(ch.isspace() or ord(ch) < 0x20 for ch in proxy_url):
        raise httpx.RequestError(
            f"Invalid {_FETCH_PROXY_ENV}: contains whitespace or control characters"
        )
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname
        parsed.port  # validate a present port eagerly
    except Exception as exc:
        # Do not echo the raw value: it may contain proxy credentials.
        raise httpx.RequestError(f"Invalid {_FETCH_PROXY_ENV}: malformed URL") from exc
    if parsed.scheme not in ("http", "https") or not host:
        raise httpx.RequestError(
            f"Invalid {_FETCH_PROXY_ENV}: expected an http:// or https:// proxy URL"
        )
    if parsed.query or parsed.fragment:
        raise httpx.RequestError(f"Invalid {_FETCH_PROXY_ENV}: query/fragment not allowed")
    return proxy_url


def _validate_proxied_target_url(url: str) -> None:
    """Validate a fetch target without doing local DNS resolution.

    In proxy mode the proxy resolves the destination. We still reject obvious
    private/internal targets in-process: credentials, non-HTTP(S) schemes,
    private IP literals, single-label/container names, internal suffixes and
    legacy numeric IPv4 forms. The proxy remains responsible for rejecting
    private answers after DNS resolution (DNS rebinding).
    """

    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise httpx.RequestError(f"Blocked non-public URL: {url}") from exc
    if parsed.scheme not in ("http", "https"):
        raise httpx.RequestError(f"Blocked non-public URL: {url}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise httpx.RequestError(f"Blocked URL with credentials: {url}")
    try:
        host = (parsed.hostname or "").strip()
    except Exception as exc:
        raise httpx.RequestError(f"Blocked non-public URL: {url}") from exc
    if not host or any(ch.isspace() or ord(ch) < 0x20 for ch in host):
        raise httpx.RequestError(f"Blocked non-public URL: {url}")

    lower = host.rstrip(".").lower()
    if not lower or "%" in lower:
        raise httpx.RequestError(f"Blocked non-public hostname: {host}")
    if lower in _BLOCKED_PROXY_HOSTNAMES or lower.endswith(_BLOCKED_PROXY_SUFFIXES):
        raise httpx.RequestError(f"Blocked non-public hostname: {host}")
    try:
        ip = ipaddress.ip_address(lower)
    except ValueError:
        pass
    else:
        if _is_private_address(ip):
            raise httpx.RequestError(f"Blocked non-public IP literal: {host}")
        return

    labels = lower.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        raise httpx.RequestError(f"Blocked non-public hostname: {host}")
    # A valid public DNS name never has a numeric/hex TLD. Rejecting it also
    # catches legacy IPv4 spellings such as 127.1 and 0x7f000001.
    if _NUMERIC_HOST_LABEL.fullmatch(labels[-1]):
        raise httpx.RequestError(f"Blocked non-public hostname: {host}")


def _proxied_target_url_ok(url: str) -> bool:
    try:
        _validate_proxied_target_url(url)
        return True
    except Exception:
        return False


def _public_http_url(
    url: str,
    *,
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> bool:
    if _fetch_proxy_url():
        return _proxied_target_url_ok(url)
    resolver = resolver or _resolve_hostname_ips
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").strip()
        if not host:
            return False
        lower = host.lower()
        if lower in ("localhost", "metadata", "metadata.google.internal"):
            return False
        if lower.endswith((".local", ".localhost", ".internal", ".lan", ".intranet")):
            return False
        try:
            return not _is_private_address(ipaddress.ip_address(host))
        except ValueError:
            pass
        addrs = resolver(host)
        return bool(addrs) and not any(_is_private_address(a) for a in addrs)
    except Exception:
        return False


def _resolve_public_ips(
    url: str,
    *,
    resolver: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
) -> list[ipaddress._BaseAddress]:
    resolver = resolver or _resolve_hostname_ips
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise httpx.RequestError(f"Blocked non-public URL: {url}")
    host = (parsed.hostname or "").strip().lower()
    if host in ("localhost", "metadata", "metadata.google.internal"):
        raise httpx.RequestError(f"Blocked non-public hostname: {host}")
    try:
        ip = ipaddress.ip_address(host)
        if _is_private_address(ip):
            raise httpx.RequestError(f"Blocked non-public IP literal: {host}")
        return [ip]
    except httpx.RequestError:
        raise
    except ValueError:
        pass
    addrs = resolver(host)
    if not addrs or any(_is_private_address(a) for a in addrs):
        raise httpx.RequestError(f"Blocked non-public URL: {url}")
    return addrs


class _PinnedBackend(httpcore.NetworkBackend):
    """Network backend that connects to a pre-resolved IP."""

    def __init__(self, ip: ipaddress._BaseAddress):
        self._ip = str(ip)
        self._real = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        return self._real.connect_tcp(
            self._ip, port, timeout, local_address, socket_options
        )

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return self._real.connect_unix_socket(path, timeout, socket_options)

    def sleep(self, seconds: float) -> None:
        return self._real.sleep(seconds)


_HTTPCORE_TO_HTTPX_EXC = {
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.NetworkError: httpx.NetworkError,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.ProtocolError: httpx.ProtocolError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
    httpcore.TimeoutException: httpx.TimeoutException,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.WriteError: httpx.WriteError,
    httpcore.WriteTimeout: httpx.WriteTimeout,
}


class BodyTooLargeError(Exception):
    """The response body exceeded the hard fetch ceiling."""

    def __init__(self, url: str, declared_bytes: int):
        self.url = url
        self.declared_bytes = declared_bytes
        super().__init__(
            f"response body is {declared_bytes:,} bytes, over the "
            f"{WEB_FETCH_HARD_MAX_BYTES:,}-byte hard cap"
        )


def _map_httpcore_exception(exc: Exception) -> Exception:
    mapped = _HTTPCORE_TO_HTTPX_EXC.get(type(exc))
    return mapped(str(exc)) if mapped is not None else exc


class _PinnedResponseStream(httpx.SyncByteStream):
    """Expose an httpcore stream without buffering and cap raw input."""

    def __init__(self, stream: Iterable[bytes], url: str):
        self._stream = stream
        self._url = url
        self._closed = False

    def __iter__(self):
        read = 0
        try:
            for chunk in self._stream:
                read += len(chunk)
                if read > WEB_FETCH_HARD_MAX_BYTES:
                    self.close()
                    raise BodyTooLargeError(self._url, read)
                yield chunk
        except BodyTooLargeError:
            raise
        except Exception as exc:
            self.close()
            mapped = _map_httpcore_exception(exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._stream, "close", None)
        if close is not None:
            close()


class _PinnedTransport(httpx.BaseTransport):
    """Transport that pins every TCP connect to a pre-resolved IP."""

    def __init__(self, ip: ipaddress._BaseAddress, *, http2: bool = False):
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl.create_default_context(),
            http1=True,
            http2=http2,
            network_backend=_PinnedBackend(ip),
        )

    def __enter__(self):
        self._pool.__enter__()
        return self

    def __exit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        self._pool.__exit__(exc_type, exc_value, traceback)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        httpcore_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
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
            httpcore_resp = self._pool.handle_request(httpcore_req)
        except Exception as exc:
            mapped = _map_httpcore_exception(exc)
            if mapped is exc:
                raise
            raise mapped from exc

        return httpx.Response(
            status_code=httpcore_resp.status,
            headers=httpcore_resp.headers,
            stream=_PinnedResponseStream(
                cast(Iterable[bytes], httpcore_resp.stream), str(request.url)
            ),
            extensions=httpcore_resp.extensions,
        )

    def close(self) -> None:
        self._pool.close()


class _ProxyTransport(_PinnedTransport):
    """Transport that sends requests through an operator-configured HTTP(S) proxy.

    Destination DNS resolution happens at the proxy. Stream byte caps and
    httpcore error translation are inherited from ``_PinnedTransport``.
    """

    def __init__(self, proxy_url: str, *, http2: bool = False):
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl.create_default_context(),
            http1=True,
            http2=http2,
            proxy=httpcore.Proxy(proxy_url),
        )


class _CappedFetch:
    """Result of a size-capped streaming GET."""

    __slots__ = (
        "status_code",
        "headers",
        "content",
        "truncated",
        "declared_bytes",
        "encoding",
        "url",
    )

    def __init__(
        self,
        status_code,
        headers,
        content,
        truncated,
        declared_bytes,
        encoding,
        url,
    ):
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.truncated = truncated
        self.declared_bytes = declared_bytes
        self.encoding = encoding
        self.url = url

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("GET", self.url)
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code} for {self.url}",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )


def _get_public_url(
    url: str,
    headers: dict,
    timeout: int,
    max_redirects: int = 5,
    max_bytes: int | None = None,
    *,
    resolve_public_ips: Callable[[str], list[ipaddress._BaseAddress]] | None = None,
    transport_factory: Callable[[ipaddress._BaseAddress], httpx.BaseTransport] | None = None,
) -> _CappedFetch:
    """Capped streaming GET with SSRF-guarded, DNS-pinned redirects."""
    resolve_public_ips = resolve_public_ips or _resolve_public_ips
    transport_factory = transport_factory or _PinnedTransport
    proxy_url = _fetch_proxy_url()
    if proxy_url:
        proxy_url = _validate_fetch_proxy_url(proxy_url)
    cap = max(0, min(max_bytes or WEB_FETCH_SOFT_MAX_BYTES, WEB_FETCH_HARD_MAX_BYTES))
    current = url
    for _ in range(max_redirects + 1):
        if proxy_url:
            _validate_proxied_target_url(current)
            transport = _ProxyTransport(proxy_url)
        else:
            ips = resolve_public_ips(current)
            transport = transport_factory(ips[0])
        req_headers = httpx.Headers(headers)
        req_headers["Accept-Encoding"] = "gzip, deflate"

        with httpx.Client(
            headers=req_headers,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        ) as client:
            with client.stream("GET", current) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return _CappedFetch(
                            response.status_code,
                            response.headers,
                            b"",
                            False,
                            None,
                            response.encoding,
                            str(response.url),
                        )
                    current = urljoin(str(response.url), location)
                    continue

                enc = (response.headers.get("content-encoding") or "").strip().lower()

                declared = None
                raw_len = response.headers.get("content-length")
                if raw_len and raw_len.isdigit():
                    declared = int(raw_len)

                if (
                    (not enc or enc == "identity")
                    and declared is not None
                    and declared > WEB_FETCH_HARD_MAX_BYTES
                ):
                    raise BodyTooLargeError(current, declared)

                chunks = []
                read = 0
                truncated = False
                for chunk in _iter_bounded_body(response, enc, cap):
                    read += len(chunk)
                    if read > cap:
                        keep = cap - (read - len(chunk))
                        if keep > 0:
                            chunks.append(chunk[:keep])
                        truncated = True
                        break
                    chunks.append(chunk)

                return _CappedFetch(
                    response.status_code,
                    response.headers,
                    b"".join(chunks),
                    truncated,
                    declared,
                    response.encoding,
                    str(response.url),
                )

    raise httpx.RequestError(
        "Too many redirects", request=httpx.Request("GET", current)
    )


_GZIP_MAGIC = b"\x1f\x8b"


def _iter_bounded_body(
    response: httpx.Response, encoding: str, cap: int
) -> Iterable[bytes]:
    if encoding in ("", "identity"):
        yield from response.iter_raw()
        return
    if encoding not in ("gzip", "deflate"):
        raise httpx.DecodingError("Unsupported response content encoding", request=response.request)

    gzip = encoding == "gzip"
    window = zlib.MAX_WBITS
    decoder = zlib.decompressobj(window | 16 if gzip else window)
    remaining = cap + 1
    started = False
    prefix = b""
    try:
        for chunk in response.iter_raw():
            if not gzip and not started and len(prefix) + len(chunk) < 2:
                prefix += chunk
                continue
            if prefix:
                chunk = prefix + chunk
                prefix = b""
            while chunk:
                if decoder.eof:
                    if not gzip:
                        raise httpx.DecodingError("Unexpected data after deflate stream", request=response.request)
                    magic = _GZIP_MAGIC[: len(chunk)]
                    if not chunk.startswith(magic):
                        # Padding or junk after the last member. httpx ignores
                        # it too, so end the body here instead of failing.
                        return
                    if len(chunk) < len(_GZIP_MAGIC):
                        prefix = chunk
                        break
                    decoder = zlib.decompressobj(window | 16)
                try:
                    decoded = decoder.decompress(chunk, remaining)
                except zlib.error:
                    if gzip or started:
                        raise
                    # Some servers send raw deflate without a zlib wrapper.
                    decoder = zlib.decompressobj(-window)
                    decoded = decoder.decompress(chunk, remaining)
                started = True
                remaining -= len(decoded)
                if decoded:
                    yield decoded
                if remaining == 0:
                    return
                chunk = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
    except zlib.error as exc:
        raise httpx.DecodingError("Invalid compressed response", request=response.request) from exc
    if not decoder.eof and (prefix or started):
        raise httpx.DecodingError("Incomplete compressed response", request=response.request)
