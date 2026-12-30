"""Regression coverage for certificate validation and TLS negotiation across email transports."""

import datetime
import imaplib
import ipaddress
import os
import smtplib
import socket
import ssl
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

_tmp_data = Path(tempfile.mkdtemp(prefix="odysseus-email-tls-verify-"))
os.environ.setdefault("DATA_DIR", str(_tmp_data))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp_data / 'app.db'}")


def _make_cert_bundle(tmp_path: Path, cn: str, san_dns: list[str], *, self_signed: bool = False):
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Odysseus-Test-CA" if not self_signed else cn)])
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    if self_signed:
        leaf_key, leaf_cert = ca_key, ca_cert
    else:
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        sans = [x509.DNSName(d) for d in san_dns]
        if "localhost" in san_dns:
            sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(ca_name)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=7))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            # Python 3.13+ verifies strictly and rejects a leaf without this.
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
    tag = f"{cn}-{'ss' if self_signed else 'ca'}"
    ca_path = tmp_path / f"ca-{tag}.pem"
    cert_path = tmp_path / f"cert-{tag}.pem"
    key_path = tmp_path / f"key-{tag}.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return str(ca_path), str(cert_path), str(key_path)


class _LocalMailServer:
    def __init__(self, proto: str, mode: str, cert_path: str, key_path: str, *, allow_starttls: bool = True):
        self.proto = proto
        self.mode = mode
        self.allow_starttls = allow_starttls
        self.received_credentials: list[str] = []
        self.tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                client, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        conn.settimeout(5)
        try:
            if self.mode == "ssl":
                conn = self.tls_ctx.wrap_socket(conn, server_side=True)
            if self.proto == "imap":
                self._handle_imap(conn)
            else:
                self._handle_smtp(conn)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _handle_imap(self, conn):
        caps = "IMAP4rev1 STARTTLS AUTH=PLAIN" if (self.mode == "starttls" and self.allow_starttls) else "IMAP4rev1 AUTH=PLAIN"
        conn.sendall(f"* OK [CAPABILITY {caps}] Mock IMAP ready\r\n".encode())
        buf = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                parts = line.decode("utf-8", "replace").split(" ", 2)
                if len(parts) < 2:
                    continue
                tag, cmd = parts[0], parts[1].upper()
                if cmd == "CAPABILITY":
                    conn.sendall(f"* CAPABILITY {caps}\r\n{tag} OK CAPABILITY\r\n".encode())
                elif cmd == "STARTTLS":
                    if not self.allow_starttls:
                        conn.sendall(f"{tag} NO STARTTLS unavailable\r\n".encode())
                        continue
                    conn.sendall(f"{tag} OK Begin TLS\r\n".encode())
                    conn = self.tls_ctx.wrap_socket(conn, server_side=True)
                    caps = "IMAP4rev1 AUTH=PLAIN"
                elif cmd == "LOGIN":
                    self.received_credentials.append(line.decode("utf-8", "replace"))
                    conn.sendall(f"{tag} OK LOGIN\r\n".encode())
                elif cmd == "LOGOUT":
                    conn.sendall(f"* BYE\r\n{tag} OK LOGOUT\r\n".encode())
                    return
                else:
                    conn.sendall(f"{tag} OK\r\n".encode())

    def _handle_smtp(self, conn):
        conn.sendall(b"220 mock.smtp ESMTP ready\r\n")
        buf = b""
        in_data = False
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
            if in_data:
                if b"\r\n.\r\n" in buf:
                    _, buf = buf.split(b"\r\n.\r\n", 1)
                    in_data = False
                    conn.sendall(b"250 OK\r\n")
                continue
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                text = line.decode("utf-8", "replace")
                cmd = text.split(" ", 1)[0].upper()
                if cmd == "EHLO":
                    if self.mode == "starttls" and self.allow_starttls:
                        conn.sendall(b"250-mock.smtp\r\n250-STARTTLS\r\n250 AUTH PLAIN LOGIN\r\n")
                    else:
                        conn.sendall(b"250-mock.smtp\r\n250 AUTH PLAIN LOGIN\r\n")
                elif cmd == "STARTTLS":
                    if not self.allow_starttls:
                        conn.sendall(b"454 TLS not available\r\n")
                        continue
                    conn.sendall(b"220 Ready to start TLS\r\n")
                    conn = self.tls_ctx.wrap_socket(conn, server_side=True)
                elif cmd == "AUTH":
                    self.received_credentials.append(text)
                    conn.sendall(b"235 OK\r\n")
                elif cmd in ("MAIL", "RCPT", "RSET", "NOOP"):
                    conn.sendall(b"250 OK\r\n")
                elif cmd == "DATA":
                    conn.sendall(b"354 End data\r\n")
                    in_data = True
                    break
                elif cmd == "QUIT":
                    conn.sendall(b"221 Bye\r\n")
                    return
                else:
                    conn.sendall(b"250 OK\r\n")

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass
        self._thread.join(timeout=2)


@pytest.fixture
def cert_fixtures(tmp_path):
    _, ss_cert, ss_key = _make_cert_bundle(tmp_path, "evil.test", ["evil.test"], self_signed=True)
    bad_ca, bad_host_cert, bad_host_key = _make_cert_bundle(tmp_path, "wrong.example.test", ["wrong.example.test"])
    good_ca, good_cert, good_key = _make_cert_bundle(tmp_path, "localhost", ["localhost"])
    return {
        "self_signed": (None, ss_cert, ss_key),
        "mismatch": (bad_ca, bad_host_cert, bad_host_key),
        "valid": (good_ca, good_cert, good_key),
    }


@pytest.mark.parametrize("mode", ["ssl", "starttls"])
def test_email_helpers_imap_rejects_untrusted_and_mismatched_certs(monkeypatch, cert_fixtures, mode):
    from routes.email import email_helpers

    monkeypatch.setenv("EMAIL_ALLOW_PRIVATE_IPS", "true")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)

    # Untrusted self-signed cert rejected before any credentials are sent
    _, ss_cert, ss_key = cert_fixtures["self_signed"]
    srv = _LocalMailServer("imap", mode, ss_cert, ss_key)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            if mode == "ssl":
                email_helpers._PolicyIMAP4_SSL("localhost", srv.port, block_private=False, timeout=5)
            else:
                email_helpers._open_imap_connection("localhost", srv.port, starttls=True, timeout=5, owner=None)
        assert srv.received_credentials == []
    finally:
        srv.close()

    # Trusted CA with hostname mismatch rejected
    ca, cert, key = cert_fixtures["mismatch"]
    monkeypatch.setenv("SSL_CERT_FILE", ca)
    srv = _LocalMailServer("imap", mode, cert, key)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            if mode == "ssl":
                email_helpers._PolicyIMAP4_SSL("localhost", srv.port, block_private=False, timeout=5)
            else:
                email_helpers._open_imap_connection("localhost", srv.port, starttls=True, timeout=5, owner=None)
        assert srv.received_credentials == []
    finally:
        srv.close()

    # Valid CA + matching hostname succeeds
    ca, cert, key = cert_fixtures["valid"]
    monkeypatch.setenv("SSL_CERT_FILE", ca)
    srv = _LocalMailServer("imap", mode, cert, key)
    try:
        if mode == "ssl":
            conn = email_helpers._PolicyIMAP4_SSL("localhost", srv.port, block_private=False, timeout=5)
        else:
            conn = email_helpers._open_imap_connection("localhost", srv.port, starttls=True, timeout=5, owner=None)
        conn.login("alice", "pw")
        conn.logout()
        assert len(srv.received_credentials) == 1
    finally:
        srv.close()


@pytest.mark.parametrize("mode", ["ssl", "starttls"])
def test_email_helpers_smtp_rejects_untrusted_and_mismatched_certs(monkeypatch, cert_fixtures, mode):
    from routes.email import email_helpers

    monkeypatch.setenv("EMAIL_ALLOW_PRIVATE_IPS", "true")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)

    def _cfg(port):
        return {
            "smtp_host": "localhost",
            "smtp_port": port,
            "smtp_security": mode,
            "smtp_user": "alice",
            "smtp_password": "secret",
            "owner": None,
        }

    _, ss_cert, ss_key = cert_fixtures["self_signed"]
    srv = _LocalMailServer("smtp", mode, ss_cert, ss_key)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            email_helpers._send_smtp_message(_cfg(srv.port), "a@example.com", ["b@example.com"], "Subject: t\r\n\r\nhi", timeout=5)
        assert srv.received_credentials == []
    finally:
        srv.close()

    ca, cert, key = cert_fixtures["mismatch"]
    monkeypatch.setenv("SSL_CERT_FILE", ca)
    srv = _LocalMailServer("smtp", mode, cert, key)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            email_helpers._send_smtp_message(_cfg(srv.port), "a@example.com", ["b@example.com"], "Subject: t\r\n\r\nhi", timeout=5)
        assert srv.received_credentials == []
    finally:
        srv.close()

    ca, cert, key = cert_fixtures["valid"]
    monkeypatch.setenv("SSL_CERT_FILE", ca)
    srv = _LocalMailServer("smtp", mode, cert, key)
    try:
        email_helpers._send_smtp_message(_cfg(srv.port), "a@example.com", ["b@example.com"], "Subject: t\r\n\r\nhi", timeout=5)
        assert len(srv.received_credentials) == 1
    finally:
        srv.close()


def test_starttls_downgrade_fails_closed_without_sending_credentials(monkeypatch, cert_fixtures):
    from routes.email import email_helpers

    monkeypatch.setenv("EMAIL_ALLOW_PRIVATE_IPS", "true")
    _, cert, key = cert_fixtures["valid"]

    imap_srv = _LocalMailServer("imap", "starttls", cert, key, allow_starttls=False)
    try:
        with pytest.raises(imaplib.IMAP4.abort):
            email_helpers._open_imap_connection("localhost", imap_srv.port, starttls=True, timeout=5, owner=None)
        assert imap_srv.received_credentials == []
    finally:
        imap_srv.close()

    smtp_srv = _LocalMailServer("smtp", "starttls", cert, key, allow_starttls=False)
    try:
        cfg = {
            "smtp_host": "localhost",
            "smtp_port": smtp_srv.port,
            "smtp_security": "starttls",
            "smtp_user": "alice",
            "smtp_password": "secret",
            "owner": None,
        }
        with pytest.raises(smtplib.SMTPNotSupportedError):
            email_helpers._send_smtp_message(cfg, "a@example.com", ["b@example.com"], "Subject: t\r\n\r\nhi", timeout=5)
        assert smtp_srv.received_credentials == []
    finally:
        smtp_srv.close()


@pytest.mark.parametrize("mode", ["ssl", "starttls"])
def test_mcp_email_server_enforces_tls_verification(monkeypatch, cert_fixtures, mode):
    import mcp_servers.email_server as mcp_email

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    _, ss_cert, ss_key = cert_fixtures["self_signed"]

    imap_srv = _LocalMailServer("imap", mode, ss_cert, ss_key)
    try:
        monkeypatch.setattr(
            mcp_email,
            "_load_config",
            lambda account=None: {
                "imap_host": "localhost",
                "imap_port": imap_srv.port,
                "imap_ssl": mode == "ssl",
                "imap_starttls": mode == "starttls",
                "imap_user": "alice",
                "imap_password": "secret",
            },
        )
        with pytest.raises(ssl.SSLCertVerificationError):
            mcp_email._imap_connect()
        assert imap_srv.received_credentials == []
    finally:
        imap_srv.close()

    smtp_srv = _LocalMailServer("smtp", mode, ss_cert, ss_key)
    try:
        cfg = {
            "smtp_host": "localhost",
            "smtp_port": smtp_srv.port,
            "smtp_security": mode,
            "smtp_user": "alice",
            "smtp_password": "secret",
            "account_name": "test",
        }
        with pytest.raises(ssl.SSLCertVerificationError):
            mcp_email._smtp_connect(cfg=cfg)
        assert smtp_srv.received_credentials == []
    finally:
        smtp_srv.close()

    # Valid CA + matching hostname succeeds on MCP server too
    ca, cert, key = cert_fixtures["valid"]
    monkeypatch.setenv("SSL_CERT_FILE", ca)

    imap_srv = _LocalMailServer("imap", mode, cert, key)
    try:
        monkeypatch.setattr(
            mcp_email,
            "_load_config",
            lambda account=None: {
                "imap_host": "localhost",
                "imap_port": imap_srv.port,
                "imap_ssl": mode == "ssl",
                "imap_starttls": mode == "starttls",
                "imap_user": "alice",
                "imap_password": "secret",
            },
        )
        conn = mcp_email._imap_connect()
        conn.logout()
        assert len(imap_srv.received_credentials) == 1
    finally:
        imap_srv.close()

    smtp_srv = _LocalMailServer("smtp", mode, cert, key)
    try:
        cfg = {
            "smtp_host": "localhost",
            "smtp_port": smtp_srv.port,
            "smtp_security": mode,
            "smtp_user": "alice",
            "smtp_password": "secret",
            "account_name": "test",
        }
        conn = mcp_email._smtp_connect(cfg=cfg)
        conn.quit()
        assert len(smtp_srv.received_credentials) == 1
    finally:
        smtp_srv.close()


@pytest.mark.asyncio
async def test_non_google_account_test_enforces_tls_verification(monkeypatch, cert_fixtures):
    from routes.email_routes import setup_email_routes

    monkeypatch.setenv("EMAIL_ALLOW_PRIVATE_IPS", "true")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    _, ss_cert, ss_key = cert_fixtures["self_signed"]

    imap_srv = _LocalMailServer("imap", "starttls", ss_cert, ss_key)
    smtp_srv = _LocalMailServer("smtp", "starttls", ss_cert, ss_key)
    try:
        router = setup_email_routes()
        endpoint = next(
            r.endpoint
            for r in router.routes
            if r.path == "/api/email/accounts/test" and "POST" in getattr(r, "methods", set())
        )

        class _Req:
            async def json(self):
                return {
                    "imap_host": "localhost",
                    "imap_port": imap_srv.port,
                    "imap_user": "alice",
                    "imap_password": "secret",
                    "imap_starttls": True,
                    "smtp_host": "localhost",
                    "smtp_port": smtp_srv.port,
                    "smtp_security": "starttls",
                    "smtp_user": "alice",
                    "smtp_password": "secret",
                }

        result = await endpoint(req=_Req(), owner="alice")
        assert result["ok"] is False
        assert result["imap"]["ok"] is False
        assert "TLS certificate verification failed" in result["imap"]["error"]
        assert result["smtp"]["ok"] is False
        assert "TLS certificate verification failed" in result["smtp"]["error"]
        assert imap_srv.received_credentials == []
        assert smtp_srv.received_credentials == []
    finally:
        imap_srv.close()
        smtp_srv.close()


def test_odysseus_mail_cli_send_enforces_tls_verification(monkeypatch, cert_fixtures):
    """SEC-6A CLI follow-up: scripts/odysseus-mail cmd_send must verify TLS
    certificates and hostnames before transmitting SMTP credentials."""
    import importlib.machinery
    import importlib.util
    import io
    from types import SimpleNamespace

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "odysseus-mail"
    loader = importlib.machinery.SourceFileLoader("odysseus_mail_cli_under_test", str(script_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    cli_mod = importlib.util.module_from_spec(spec)
    loader.exec_module(cli_mod)

    ca_valid, cert_valid, key_valid = cert_fixtures["valid"]
    _, cert_ss, key_ss = cert_fixtures["self_signed"]
    ca_wrong, cert_wrong, key_wrong = cert_fixtures["mismatch"]

    def _run_send(port: int):
        monkeypatch.setattr(cli_mod, "_get_email_config", lambda _acct=None, owner="": {
            "account_name": "cli-test",
            "smtp_host": "localhost",
            "smtp_port": port,
            "smtp_user": "alice@example.com",
            "smtp_password": "cli-secret-password",
            "from_address": "alice@example.com",
        })
        monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO("Hello from CLI"))
        emitted = []
        monkeypatch.setattr(cli_mod, "emit", lambda obj, _args: emitted.append(obj))
        args = SimpleNamespace(
            account=None,
            owner=None,
            to="bob@example.com",
            cc="",
            bcc="",
            subject="TLS check",
            allow_empty=False,
            dry_run=False,
            pretty=False,
        )
        cli_mod.cmd_send(args)
        return emitted

    # 1. Self-signed untrusted certificate must be rejected before AUTH.
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    ss_srv = _LocalMailServer("smtp", "ssl", cert_ss, key_ss)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            _run_send(ss_srv.port)
        assert ss_srv.received_credentials == []
    finally:
        ss_srv.close()

    # 2. Hostname mismatch must be rejected even when CA is trusted.
    monkeypatch.setenv("SSL_CERT_FILE", ca_wrong)
    wrong_srv = _LocalMailServer("smtp", "ssl", cert_wrong, key_wrong)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            _run_send(wrong_srv.port)
        assert wrong_srv.received_credentials == []
    finally:
        wrong_srv.close()

    # 3. Valid CA + matching hostname succeeds.
    monkeypatch.setenv("SSL_CERT_FILE", ca_valid)
    valid_srv = _LocalMailServer("smtp", "ssl", cert_valid, key_valid)
    try:
        emitted = _run_send(valid_srv.port)
        assert emitted == [{"ok": True, "from": "alice@example.com", "recipients": ["bob@example.com"]}]
    finally:
        valid_srv.close()
