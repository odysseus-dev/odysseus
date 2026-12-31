"""Opt-in ODYSSEUS_FETCH_PROXY handling for guarded webpage fetches."""

from __future__ import annotations

import http.server
import threading

import httpx
import pytest

from src import outbound_fetch


def _resolver_must_not_run(_url):
    raise AssertionError("proxy mode must not resolve target hosts locally")


def _transport_must_not_be_used(_ip):
    raise AssertionError("proxy mode must not use the direct pinned transport")


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path.endswith("/redirect-meta"):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.endswith("/large"):
            body = b"x" * 4096
        else:
            body = b"proxied ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, _format, *args):
        return


@pytest.fixture
def proxy(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    server.seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv(
        "ODYSSEUS_FETCH_PROXY",
        f"http://127.0.0.1:{server.server_address[1]}",
    )
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://[::1]/",
        "http://[fd00:ec2::254]/",
        "http://[::ffff:169.254.169.254]/",
        "http://localhost/",
        "http://foo.localhost/",
        "http://service.internal/",
        "http://nas.local/",
        "http://metadata/",
        "http://metadata.google.internal/",
        "http://squid:3128/",
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "https://example.123/",
        "https://example.0x1/",
        "http://user:pass@example.com/",
        "http://@example.com/",
        "file:///etc/passwd/",
    ],
)
def test_proxy_target_validation_blocks_private_and_local_forms_without_dns(monkeypatch, url):
    monkeypatch.setenv("ODYSSEUS_FETCH_PROXY", "http://squid:3128")
    assert outbound_fetch._public_http_url(url, resolver=_resolver_must_not_run) is False
    with pytest.raises(httpx.RequestError):
        outbound_fetch._validate_proxied_target_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/page",
        "http://example.com./page",
        "http://93.184.216.34/",
        "https://[2606:4700:4700::1111]/",
    ],
)
def test_proxy_target_validation_allows_public_names_without_dns(monkeypatch, url):
    monkeypatch.setenv("ODYSSEUS_FETCH_PROXY", "http://squid:3128")
    assert outbound_fetch._public_http_url(url, resolver=_resolver_must_not_run) is True


def test_fetch_through_proxy_skips_dns_and_direct_transport(proxy):
    result = outbound_fetch._get_public_url(
        "http://unresolvable.example.test/page",
        headers={},
        timeout=5,
        resolve_public_ips=_resolver_must_not_run,
        transport_factory=_transport_must_not_be_used,
    )
    assert result.status_code == 200
    assert result.content == b"proxied ok"
    assert proxy.seen == ["http://unresolvable.example.test/page"]


def test_fetch_through_proxy_keeps_byte_cap(proxy):
    result = outbound_fetch._get_public_url(
        "http://unresolvable.example.test/large",
        headers={},
        timeout=5,
        max_bytes=100,
        resolve_public_ips=_resolver_must_not_run,
        transport_factory=_transport_must_not_be_used,
    )
    assert result.content == b"x" * 100
    assert result.truncated is True


def test_fetch_through_proxy_validates_each_redirect_hop_locally(proxy):
    with pytest.raises(httpx.RequestError, match="Blocked"):
        outbound_fetch._get_public_url(
            "http://unresolvable.example.test/redirect-meta",
            headers={},
            timeout=5,
            resolve_public_ips=_resolver_must_not_run,
            transport_factory=_transport_must_not_be_used,
        )
    assert proxy.seen == ["http://unresolvable.example.test/redirect-meta"]


@pytest.mark.parametrize(
    "proxy_url",
    [
        "socks5://127.0.0.1:1080",
        "not-a-url",
        "http://127.0.0.1:3128/?bad=1",
        "http://127.0.0.1:3128/#fragment",
        "http://127.0.0.1:3128/ bad",
        "http://127.0.0.1:notaport",
    ],
)
def test_invalid_proxy_setting_fails_closed(monkeypatch, proxy_url):
    monkeypatch.setenv("ODYSSEUS_FETCH_PROXY", proxy_url)
    with pytest.raises(httpx.RequestError, match="ODYSSEUS_FETCH_PROXY"):
        outbound_fetch._get_public_url(
            "https://example.com/",
            headers={},
            timeout=1,
            resolve_public_ips=_resolver_must_not_run,
            transport_factory=_transport_must_not_be_used,
        )


def test_malformed_proxy_error_does_not_leak_credentials(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_FETCH_PROXY", "http://proxyuser:supersecret@[::1/")
    with pytest.raises(httpx.RequestError, match="ODYSSEUS_FETCH_PROXY") as excinfo:
        outbound_fetch._get_public_url(
            "https://example.com/",
            headers={},
            timeout=1,
            resolve_public_ips=_resolver_must_not_run,
            transport_factory=_transport_must_not_be_used,
        )
    assert "supersecret" not in str(excinfo.value)
