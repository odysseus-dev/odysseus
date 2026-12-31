"""Windows CA trust for the DNS-pinned web/PDF fetch transport."""

from __future__ import annotations

import datetime
import http.server
import ipaddress
import ssl
import threading

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src import outbound_fetch


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        pass


class _QuietServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def _certificate(name, issuer=None, issuer_key=None, dns_name=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signing_key = issuer_key or key
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer or subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), critical=False
        )
    )
    if issuer is None:
        builder = builder.add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False
        )
    return builder.sign(signing_key, hashes.SHA256()), key, subject


@pytest.fixture
def https_site(tmp_path, monkeypatch):
    """A site whose root is in the certifi bundle but not in the system store."""
    root, root_key, root_name = _certificate("Test Root")
    leaf, leaf_key, _ = _certificate("site.test", root_name, root_key, "site.test")
    bundle = tmp_path / "certifi.pem"
    bundle.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    chain = tmp_path / "site.pem"
    chain.write_bytes(
        leaf.public_bytes(serialization.Encoding.PEM)
        + leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(chain)
    server = _QuietServer(("127.0.0.1", 0), _Handler)
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(outbound_fetch.certifi, "where", lambda: str(bundle))
    # PROTOCOL_TLS_CLIENT verifies peers and host names but trusts no roots yet.
    monkeypatch.setattr(
        outbound_fetch.ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )

    def fetch(host="site.test"):
        transport = outbound_fetch._PinnedTransport(ipaddress.ip_address("127.0.0.1"))
        with httpx.Client(transport=transport, trust_env=False, timeout=5) as client:
            return client.get(f"https://{host}:{server.server_port}/").text

    try:
        yield fetch
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_windows_fetch_accepts_a_public_root_missing_from_the_system_store(https_site, monkeypatch):
    monkeypatch.setattr(outbound_fetch, "IS_WINDOWS", True)

    assert https_site() == "ok"


def test_windows_fetch_still_rejects_a_certificate_for_another_host(https_site, monkeypatch):
    monkeypatch.setattr(outbound_fetch, "IS_WINDOWS", True)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        https_site("other.test")


@pytest.mark.parametrize("override", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_windows_fetch_does_not_widen_an_explicit_ca_override(https_site, monkeypatch, tmp_path, override):
    monkeypatch.setattr(outbound_fetch, "IS_WINDOWS", True)
    monkeypatch.setenv(override, str(tmp_path / "operator-roots"))

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        https_site()


def test_other_platforms_keep_system_trust_only(https_site, monkeypatch):
    monkeypatch.setattr(outbound_fetch, "IS_WINDOWS", False)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        https_site()
