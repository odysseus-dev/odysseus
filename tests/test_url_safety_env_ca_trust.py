"""Pinned outbound clients must honour an operator CA set via SSL_CERT_FILE / SSL_CERT_DIR.

CardDAV, embeddings and model probing moved from plain httpx calls (which load
SSL_CERT_FILE / SSL_CERT_DIR through trust_env) to the DNS-pinned transports in
src/url_safety.py. Those transports must keep the same CA selection, while
still ignoring proxy settings from the environment.

Each test runs a real TLS server on 127.0.0.1 with a certificate issued by a
throwaway private CA, and drives the public helpers end to end.
"""

import asyncio
import datetime
import http.server
import ipaddress
import shutil
import ssl
import subprocess
import threading
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from src.url_safety import SafeAsyncTransport, safe_httpx_request

_LOOPBACK = "127.0.0.1"
_BODY = b'{"ok": true}'


def _write_private_ca_chain(tmp_path: Path):
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Odysseus-Test-Private-CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _LOOPBACK)]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(_LOOPBACK))]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = tmp_path / "private-ca.pem"
    cert_path = tmp_path / "leaf.pem"
    key_path = tmp_path / "leaf.key"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_path, cert_path, key_path


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 (http.server API)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(_BODY)))
        self.end_headers()
        self.wfile.write(_BODY)

    def log_message(self, *args):
        pass


@pytest.fixture
def private_ca_server(tmp_path):
    ca_path, cert_path, key_path = _write_private_ca_chain(tmp_path)
    server = http.server.ThreadingHTTPServer((_LOOPBACK, 0), _Handler)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(str(cert_path), str(key_path))
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://{_LOOPBACK}:{server.server_address[1]}/health", ca_path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def clean_ca_env(monkeypatch):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)


def _hashed_ca_dir(tmp_path: Path, ca_path: Path) -> Path:
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl CLI not available to compute the subject hash")
    subject_hash = subprocess.run(
        [openssl, "x509", "-noout", "-subject_hash", "-in", str(ca_path)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    ca_dir = tmp_path / "ca-dir"
    ca_dir.mkdir()
    (ca_dir / f"{subject_hash}.0").write_bytes(ca_path.read_bytes())
    return ca_dir


def test_private_ca_is_rejected_without_env_trust(private_ca_server, clean_ca_env):
    url, _ca_path = private_ca_server
    with pytest.raises(httpx.ConnectError):
        safe_httpx_request("GET", url, timeout=5)


def test_sync_pinned_request_trusts_ssl_cert_file(private_ca_server, clean_ca_env, monkeypatch):
    url, ca_path = private_ca_server
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    response = safe_httpx_request("GET", url, timeout=5)
    assert response.status_code == 200
    assert response.content == _BODY


def test_sync_pinned_request_trusts_ssl_cert_dir(private_ca_server, clean_ca_env, monkeypatch, tmp_path):
    url, ca_path = private_ca_server
    monkeypatch.setenv("SSL_CERT_DIR", str(_hashed_ca_dir(tmp_path, ca_path)))
    response = safe_httpx_request("GET", url, timeout=5)
    assert response.status_code == 200


def test_async_pinned_transport_trusts_ssl_cert_file(private_ca_server, clean_ca_env, monkeypatch):
    url, ca_path = private_ca_server
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))

    async def _fetch():
        async with httpx.AsyncClient(
            transport=SafeAsyncTransport(block_private=False),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            return await client.get(url, timeout=5)

    response = asyncio.run(_fetch())
    assert response.status_code == 200
    assert response.content == _BODY


def test_env_ca_trust_does_not_enable_env_proxies(private_ca_server, clean_ca_env, monkeypatch):
    """Loading the env CA must not turn proxy env vars back on: a dead proxy
    in HTTPS_PROXY would make the request fail if it were honoured."""
    url, ca_path = private_ca_server
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    response = safe_httpx_request("GET", url, timeout=5)
    assert response.status_code == 200


def test_explicit_verify_false_is_unchanged(private_ca_server, clean_ca_env):
    url, _ca_path = private_ca_server
    response = safe_httpx_request("GET", url, verify=False, timeout=5)
    assert response.status_code == 200
