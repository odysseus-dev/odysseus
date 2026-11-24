"""Task output sent by email survives a mail server that isn't reachable yet.

A laptop that wakes with the lid shut runs missed tasks with no network. The
output must not be lost: an unreachable server hands the message to the
scheduled-email queue, which keeps retrying. Any other failure still fails
the run, and nothing that could deliver the message twice is queued.
"""
import asyncio
import errno
import smtplib
import socket
import sqlite3
import types as _types

import pytest

import routes.email_helpers as email_helpers
import routes.email_routes as email_routes
from src.task_scheduler import TaskScheduler


@pytest.fixture
def queue_db(tmp_path, monkeypatch):
    db_path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()
    return db_path


def _queued(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT to_addr, subject, body, account_id, odysseus_kind, owner, status, send_at, created_at "
        "FROM scheduled_emails"
    ).fetchall()
    conn.close()
    return rows


def _deliver(monkeypatch, failure, *, task_owner="admin", account_owner="admin"):
    """Run _deliver_via_email once; the send raises ``failure`` (None = sent)."""
    sends = []

    def fake_send(cfg, from_addr, recipients, message, timeout=30):
        sends.append(recipients)
        if failure is not None:
            raise failure

    monkeypatch.setattr(
        email_routes, "_resolve_send_config",
        lambda account_id=None, owner="": {"from_address": "me@example.com", "account_id": "acct-1",
                                           "owner": account_owner},
    )
    monkeypatch.setattr(email_helpers, "_send_smtp_message", fake_send)
    scheduler = TaskScheduler.__new__(TaskScheduler)
    task = _types.SimpleNamespace(id="task-1", name="Morning Brief", owner=task_owner)
    asyncio.run(scheduler._deliver_via_email("email", task, "Daily brief"))
    return sends


@pytest.mark.parametrize("unreachable", [
    socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known"),
    ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
    OSError(errno.ENETUNREACH, "Network is unreachable"),
    TimeoutError("timed out"),
], ids=["dns-failure", "connection-refused", "network-unreachable", "connect-timeout"])
def test_unreachable_server_queues_the_output_instead_of_failing(monkeypatch, queue_db, unreachable):
    sends = _deliver(monkeypatch, unreachable)

    assert len(sends) == 1
    [(to_addr, subject, body, account_id, kind, owner, status, send_at, created_at)] = _queued(queue_db)
    assert (to_addr, subject, body) == ("me@example.com", "[Task] Morning Brief", "Daily brief")
    assert (account_id, kind, owner, status) == ("acct-1", "task", "admin", "pending")
    # Due at once, so the poller's next pass picks it up.
    assert send_at == created_at


@pytest.mark.parametrize("failure", [
    smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted"),
    smtplib.SMTPServerDisconnected("Connection unexpectedly closed: timed out"),
    email_helpers.OutboundAddressBlocked("mail host resolves to a private address"),
], ids=lambda exc: type(exc).__name__)
def test_other_failures_still_fail_the_run_and_queue_nothing(monkeypatch, queue_db, failure):
    with pytest.raises(type(failure)):
        _deliver(monkeypatch, failure)

    assert _queued(queue_db) == []


def test_delivered_output_is_not_queued(monkeypatch, queue_db):
    assert len(_deliver(monkeypatch, None)) == 1
    assert _queued(queue_db) == []


def test_queued_output_without_a_task_owner_belongs_to_the_account_owner(monkeypatch, queue_db):
    # A task made while auth was off has no owner. The queued email must still
    # show up, and be cancellable, in the account owner's scheduled list.
    _deliver(monkeypatch, socket.gaierror(socket.EAI_NONAME, "not known"), task_owner="", account_owner="alice")

    [row] = _queued(queue_db)
    assert row[5] == "alice"


def test_without_an_in_process_poller_the_run_fails_as_before(monkeypatch, queue_db):
    # With ODYSSEUS_INPROCESS_POLLERS=0 nothing in this process drains the
    # queue, and nothing may run poll-scheduled either. Don't leave the
    # output in a queue no one reads.
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "0")

    with pytest.raises(socket.gaierror):
        _deliver(monkeypatch, socket.gaierror(socket.EAI_NONAME, "not known"))

    assert _queued(queue_db) == []
