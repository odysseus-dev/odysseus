"""Regression tests for sending email through local/private SMTP servers.

Administrators (and single-user deployments) may configure a local mail bridge
such as Proton Mail Bridge on 127.0.0.1/localhost or a LAN server. Non-admin
users in multi-user mode must remain blocked from connecting to loopback or
private RFC1918 addresses, and EMAIL_BLOCK_PRIVATE_IPS=true must deny private
destinations for everyone.
"""

from __future__ import annotations

import logging
import socket
import threading
from contextlib import contextmanager

import pytest
from fastapi import BackgroundTasks


class _LocalPlainSMTPServer:
    """Minimal loopback SMTP server (plain TCP) for local delivery tests."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self.connections = 0
        self.messages: list[dict] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            self._handle_client(conn)

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        try:
            conn.sendall(b"220 local.test ESMTP\r\n")
            reader = conn.makefile("rb")
            mail_from = ""
            rcpt_to: list[str] = []
            while True:
                raw_line = reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                upper = line.upper()
                if upper.startswith("EHLO") or upper.startswith("HELO"):
                    conn.sendall(b"250-local.test\r\n250 AUTH PLAIN LOGIN\r\n")
                elif upper.startswith("AUTH PLAIN"):
                    if len(line.split()) < 3:
                        conn.sendall(b"334 \r\n")
                        reader.readline()
                    conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                elif upper.startswith("AUTH LOGIN"):
                    conn.sendall(b"334 VXNlcm5hbWU6\r\n")
                    reader.readline()
                    conn.sendall(b"334 UGFzc3dvcmQ6\r\n")
                    reader.readline()
                    conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                elif upper.startswith("MAIL FROM:"):
                    mail_from = line.split(":", 1)[1].strip()
                    rcpt_to = []
                    conn.sendall(b"250 2.1.0 OK\r\n")
                elif upper.startswith("RCPT TO:"):
                    rcpt_to.append(line.split(":", 1)[1].strip())
                    conn.sendall(b"250 2.1.5 OK\r\n")
                elif upper == "DATA":
                    conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    chunks: list[bytes] = []
                    while True:
                        data_line = reader.readline()
                        if not data_line or data_line in (b".\r\n", b".\n"):
                            break
                        chunks.append(data_line)
                    self.messages.append({
                        "mail_from": mail_from,
                        "rcpt_to": list(rcpt_to),
                        "data": b"".join(chunks).decode("utf-8", errors="replace"),
                    })
                    conn.sendall(b"250 2.0.0 Queued\r\n")
                elif upper == "RSET" or upper == "NOOP":
                    conn.sendall(b"250 2.0.0 OK\r\n")
                elif upper == "QUIT":
                    conn.sendall(b"221 2.0.0 Bye\r\n")
                    break
                else:
                    conn.sendall(b"250 OK\r\n")
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=5.0)


@pytest.fixture
def local_smtp_server():
    server = _LocalPlainSMTPServer()
    try:
        yield server
    finally:
        server.close()


def _send_endpoint(email_routes):
    router = email_routes.setup_email_routes()
    return next(
        r.endpoint
        for r in router.routes
        if r.path == "/api/email/send" and "POST" in getattr(r, "methods", set())
    )


def _setup_send_env(monkeypatch, *, smtp_host: str, smtp_port: int, owner_name: str):
    import routes.email.email_routes as email_routes
    import src.tool_security as tool_security

    for key in ("EMAIL_ALLOW_PRIVATE_IPS", "EMAIL_BLOCK_PRIVATE_IPS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(
        tool_security,
        "owner_is_admin_or_single_user",
        lambda o: bool(o and o.strip().lower() == "admin"),
    )

    cfg = {
        "account_id": "acct-local-1",
        "account_name": "Local Bridge",
        "owner": owner_name,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": "none",
        "smtp_user": f"{owner_name}@local.test",
        "smtp_password": "bridge-password",
        "from_address": f"{owner_name}@local.test",
        "display_name": owner_name.title(),
    }
    monkeypatch.setattr(email_routes, "_resolve_send_config", lambda account_id=None, owner="": dict(cfg))

    imap_calls: list[tuple[str | None, str]] = []

    @contextmanager
    def _fake_imap(account_id=None, owner=""):
        imap_calls.append((account_id, owner))

        class _StubIMAP:
            def append(self, *args, **kwargs):
                return ("OK", [b"[APPENDUID 1 42]"])

            def select(self, *args, **kwargs):
                return ("OK", [b"1"])

            def uid(self, *args, **kwargs):
                return ("OK", [b"42"])

        yield _StubIMAP()

    monkeypatch.setattr(email_routes, "_imap", _fake_imap)
    monkeypatch.setattr(email_routes, "_detect_sent_folder", lambda imap: "Sent")
    return email_routes, _send_endpoint(email_routes), imap_calls


@pytest.mark.asyncio
async def test_admin_can_send_queued_mail_through_local_smtp_server(monkeypatch, local_smtp_server):
    email_routes, endpoint, imap_calls = _setup_send_env(
        monkeypatch,
        smtp_host="127.0.0.1",
        smtp_port=local_smtp_server.port,
        owner_name="admin",
    )
    req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Local bridge queued send",
        body="Hello from local bridge",
        wait_for_delivery=False,
    )
    bg = BackgroundTasks()
    res = await endpoint(req=req, background_tasks=bg, owner="admin")
    assert res["success"] is True
    assert res["queued"] is True

    await bg()

    assert local_smtp_server.connections == 1
    assert len(local_smtp_server.messages) == 1
    delivered = local_smtp_server.messages[0]
    assert delivered["mail_from"] == "<admin@local.test>"
    assert delivered["rcpt_to"] == ["<recipient@example.com>"]
    assert "Local bridge queued send" in delivered["data"]
    assert imap_calls == [("acct-local-1", "admin")]


@pytest.mark.asyncio
async def test_admin_can_send_sync_mail_through_local_smtp_server(monkeypatch, local_smtp_server):
    email_routes, endpoint, imap_calls = _setup_send_env(
        monkeypatch,
        smtp_host="127.0.0.1",
        smtp_port=local_smtp_server.port,
        owner_name="admin",
    )
    req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Local bridge sync send",
        body="Hello synchronously",
        wait_for_delivery=True,
    )
    res = await endpoint(req=req, background_tasks=BackgroundTasks(), owner="admin")

    assert res["success"] is True
    assert res["queued"] is False
    assert local_smtp_server.connections == 1
    assert len(local_smtp_server.messages) == 1
    assert "Local bridge sync send" in local_smtp_server.messages[0]["data"]
    assert imap_calls == [("acct-local-1", "admin")]


@pytest.mark.asyncio
async def test_non_admin_is_blocked_from_sending_through_local_smtp_server(
    monkeypatch, local_smtp_server, caplog
):
    email_routes, endpoint, imap_calls = _setup_send_env(
        monkeypatch,
        smtp_host="127.0.0.1",
        smtp_port=local_smtp_server.port,
        owner_name="bob",
    )

    sync_req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Blocked sync send",
        body="Should not connect",
        wait_for_delivery=True,
    )
    sync_res = await endpoint(req=sync_req, background_tasks=BackgroundTasks(), owner="bob")
    assert sync_res["success"] is False
    assert "private/shared/loopback address blocked" in sync_res["error"]
    assert local_smtp_server.connections == 0
    assert local_smtp_server.messages == []
    assert imap_calls == []

    queued_req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Blocked queued send",
        body="Should not connect in background",
        wait_for_delivery=False,
    )
    bg = BackgroundTasks()
    with caplog.at_level(logging.ERROR):
        queued_res = await endpoint(req=queued_req, background_tasks=bg, owner="bob")
        assert queued_res["success"] is True
        assert queued_res["queued"] is True
        await bg()

    assert local_smtp_server.connections == 0
    assert local_smtp_server.messages == []
    assert any("private/shared/loopback address blocked" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("private_host", ["10.0.0.5", "192.168.1.25", "127.0.0.1", "localhost"])
async def test_non_admin_is_blocked_for_private_and_local_smtp_hosts(monkeypatch, private_host):
    email_routes, endpoint, imap_calls = _setup_send_env(
        monkeypatch,
        smtp_host=private_host,
        smtp_port=2525,
        owner_name="bob",
    )
    req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Blocked private host",
        body="Should be refused before TCP connect",
        wait_for_delivery=True,
    )
    res = await endpoint(req=req, background_tasks=BackgroundTasks(), owner="bob")

    assert res["success"] is False
    assert "private/shared/loopback address blocked" in res["error"]
    assert imap_calls == []


@pytest.mark.asyncio
async def test_email_block_private_ips_env_blocks_even_admin(monkeypatch, local_smtp_server):
    email_routes, endpoint, imap_calls = _setup_send_env(
        monkeypatch,
        smtp_host="127.0.0.1",
        smtp_port=local_smtp_server.port,
        owner_name="admin",
    )
    monkeypatch.setenv("EMAIL_BLOCK_PRIVATE_IPS", "true")

    req = email_routes.SendEmailRequest(
        to="recipient@example.com",
        subject="Lockdown blocks admin",
        body="Should be refused under EMAIL_BLOCK_PRIVATE_IPS=true",
        wait_for_delivery=True,
    )
    res = await endpoint(req=req, background_tasks=BackgroundTasks(), owner="admin")

    assert res["success"] is False
    assert "private/shared/loopback address blocked" in res["error"]
    assert local_smtp_server.connections == 0
    assert local_smtp_server.messages == []
    assert imap_calls == []
