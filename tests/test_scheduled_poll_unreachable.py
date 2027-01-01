"""The scheduled-email poller keeps a send pending while the server is unreachable.

A laptop that wakes with the lid shut has no network for its first seconds,
and with the lid still shut it wakes like that every 15 minutes or so. A due
email that can't reach the server must stay pending and go out on a later
pass, once, instead of being marked failed after one try. Every other
failure is still final, and so is a server that stays unreachable for about
a day of passes.
"""
import asyncio
import errno
import logging
import smtplib
import socket
import sqlite3
import ssl
import types
from datetime import datetime, timedelta

import pytest

import routes.email_helpers as email_helpers
import routes.email_pollers as email_pollers
import routes.email_routes as email_routes

DNS_FAILURE = socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")


@pytest.mark.parametrize("exc, unreachable", [
    (DNS_FAILURE, True),
    (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), True),
    (OSError(errno.ENETUNREACH, "Network is unreachable"), True),
    (OSError(errno.EHOSTUNREACH, "No route to host"), True),
    (OSError(errno.EHOSTDOWN, "Host is down"), True),
    (OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"), True),
    # Raw socket errors only come from connecting or the TLS handshake:
    # smtplib wraps everything after that in SMTPServerDisconnected.
    (TimeoutError("timed out"), True),
    (OSError(errno.ECONNRESET, "Connection reset by peer"), True),
    (ConnectionAbortedError(errno.ECONNABORTED, "Software caused connection abort"), True),
    # The server answered, so waiting won't help.
    (smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted"), False),
    (smtplib.SMTPRecipientsRefused({"me@example.com": (550, b"no such user")}), False),
    # Lost mid-conversation: the server may already have it.
    (smtplib.SMTPServerDisconnected("Connection unexpectedly closed: timed out"), False),
    # A certificate problem won't fix itself.
    (ssl.SSLCertVerificationError(1, "certificate verify failed"), False),
    # Policy refusals are final.
    (email_helpers.OutboundAddressBlocked("mail host resolves to a private address"), False),
    (RuntimeError("Google OAuth token unavailable"), False),
], ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else str(value))
def test_only_failures_before_a_connection_count_as_unreachable(exc, unreachable):
    assert email_helpers._smtp_server_unreachable(exc) is unreachable


@pytest.fixture
def poller(tmp_path, monkeypatch):
    db_path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_pollers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_routes, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()

    state = types.SimpleNamespace(
        db_path=db_path, outcomes=[], sends=[], during_send=None,
        config={"from_address": "me@example.com"},
    )

    def fake_send(cfg, from_addr, recipients, message, timeout=30):
        state.sends.append((from_addr, message))
        if state.during_send:
            state.during_send()
        outcome = state.outcomes.pop(0) if state.outcomes else None
        if outcome is not None:
            raise outcome

    class FakeImap:
        def __init__(self, account_id=None, owner=""):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def append(self, folder, flags, date_time, message):
            pass

    monkeypatch.setattr(email_pollers, "_get_email_config", lambda account_id=None, owner="": dict(state.config))
    monkeypatch.setattr(email_pollers, "_send_smtp_message", fake_send)
    monkeypatch.setattr(email_pollers, "_imap", FakeImap)
    monkeypatch.setattr(email_pollers, "_detect_sent_folder", lambda imap: "Sent")
    monkeypatch.setattr(email_pollers, "_cleanup_compose_uploads", lambda attachments: None)
    return state


def _schedule(db_path, sid, *, due_ago=timedelta(minutes=1), attempts=0, account_id="acct-1",
              owner="admin", attachments="[]"):
    due = (datetime.utcnow() - due_ago).isoformat()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO scheduled_emails (id, to_addr, subject, body, attachments, send_at, created_at, status, "
        "account_id, owner, unreachable_attempts) "
        "VALUES (?, 'me@example.com', 'Subject', 'Body', ?, ?, ?, 'pending', ?, ?, ?)",
        (sid, attachments, due, due, account_id, owner, attempts),
    )
    conn.commit()
    conn.close()


def _row(db_path, sid):
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT status, error, unreachable_attempts FROM scheduled_emails WHERE id=?", (sid,)
    ).fetchone()
    conn.close()
    return row


def test_unreachable_send_stays_pending_and_goes_out_once_on_a_later_pass(poller):
    _schedule(poller.db_path, "s1")
    poller.outcomes.extend([DNS_FAILURE, DNS_FAILURE, None])

    for attempt in (1, 2):
        assert email_pollers._scheduled_poll_once() == {"sent": [], "failed": []}
        # Still due, and no error shown: the scheduled list paints any error
        # red, which reads as a failure.
        assert _row(poller.db_path, "s1") == ("pending", None, attempt)

    assert email_pollers._scheduled_poll_once() == {"sent": ["s1"], "failed": []}
    assert _row(poller.db_path, "s1")[:2] == ("sent", None)
    assert len(poller.sends) == 3
    # Nothing is resent after it went out.
    assert email_pollers._scheduled_poll_once() == {"sent": [], "failed": []}
    assert len(poller.sends) == 3


def test_a_long_sleep_does_not_use_up_the_retry_budget(poller):
    # Queued on Friday night, laptop shut until Monday: the first pass after
    # wake still has no network, and that must not be the end of it.
    _schedule(poller.db_path, "weekend", due_ago=timedelta(hours=58))
    poller.outcomes.append(DNS_FAILURE)

    assert email_pollers._scheduled_poll_once() == {"sent": [], "failed": []}
    assert _row(poller.db_path, "weekend")[:1] == ("pending",)


def test_still_unreachable_after_the_last_attempt_fails_as_before(poller):
    _schedule(poller.db_path, "spent", attempts=email_pollers._UNREACHABLE_MAX_ATTEMPTS - 1)
    poller.outcomes.append(DNS_FAILURE)

    result = email_pollers._scheduled_poll_once()

    assert [item["id"] for item in result["failed"]] == ["spent"]
    assert _row(poller.db_path, "spent")[0] == "failed"


@pytest.mark.parametrize("failure", [
    smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted"),
    smtplib.SMTPServerDisconnected("Connection unexpectedly closed: timed out"),
], ids=lambda exc: type(exc).__name__)
def test_other_failures_are_still_final(poller, failure):
    _schedule(poller.db_path, "s2")
    poller.outcomes.append(failure)

    result = email_pollers._scheduled_poll_once()

    assert [item["id"] for item in result["failed"]] == ["s2"]
    assert _row(poller.db_path, "s2")[0] == "failed"
    email_pollers._scheduled_poll_once()
    assert len(poller.sends) == 1


def test_only_the_first_unreachable_pass_is_logged(poller, caplog):
    _schedule(poller.db_path, "s3")
    poller.outcomes.extend([DNS_FAILURE] * 3)

    with caplog.at_level(logging.WARNING, logger=email_pollers.logger.name):
        for _ in range(3):
            email_pollers._scheduled_poll_once()

    warnings = [r for r in caplog.records if "s3" in r.getMessage()]
    assert len(warnings) == 1
    assert "unreachable" in warnings[0].getMessage()


def _cancel_endpoint():
    router = email_routes.setup_email_routes()
    return next(route.endpoint for route in router.routes
                if route.path == "/api/email/scheduled/{sid}" and "DELETE" in route.methods)


def test_cancel_during_an_unreachable_attempt_sticks(poller):
    cancel = _cancel_endpoint()
    _schedule(poller.db_path, "s4")
    # The user cancels while the poller holds the row and waits on DNS.
    poller.during_send = lambda: asyncio.run(cancel("s4", owner="admin"))
    poller.outcomes.append(DNS_FAILURE)

    email_pollers._scheduled_poll_once()
    poller.during_send = None

    assert _row(poller.db_path, "s4")[0] == "cancelled"
    email_pollers._scheduled_poll_once()
    assert len(poller.sends) == 1


def test_cancel_during_a_send_that_goes_through_keeps_the_row_cancelled(poller):
    cancel = _cancel_endpoint()
    _schedule(poller.db_path, "s6")
    poller.during_send = lambda: asyncio.run(cancel("s6", owner="admin"))

    # The message already went out, so the pass reports it. The poller only
    # records 'sent' on a row that is still 'sending', so the cancel stays,
    # and the row never goes back to the queue.
    assert email_pollers._scheduled_poll_once() == {"sent": ["s6"], "failed": []}
    assert _row(poller.db_path, "s6")[0] == "cancelled"
    assert email_pollers._scheduled_poll_once() == {"sent": [], "failed": []}
    assert len(poller.sends) == 1


def test_a_cancel_of_a_pending_row_still_removes_it(poller):
    _schedule(poller.db_path, "s7", due_ago=timedelta(minutes=-60))

    asyncio.run(_cancel_endpoint()("s7", owner="admin"))

    assert _row(poller.db_path, "s7") is None


def test_an_older_table_without_the_attempts_column_still_works(poller):
    conn = sqlite3.connect(poller.db_path)
    conn.execute("ALTER TABLE scheduled_emails DROP COLUMN unreachable_attempts")
    conn.execute(
        "INSERT INTO scheduled_emails (id, to_addr, subject, body, attachments, send_at, created_at, status, account_id, owner) "
        "VALUES ('old', 'me@example.com', 'Subject', 'Body', '[]', '2000-01-01T00:00:00', '2000-01-01T00:00:00', 'pending', 'acct-1', 'admin')"
    )
    conn.commit()
    conn.close()
    poller.outcomes.extend([DNS_FAILURE, None])

    # Without the column the retries can't be bounded, so it fails at once
    # as it did before.
    result = email_pollers._scheduled_poll_once()
    assert [item["id"] for item in result["failed"]] == ["old"]


def test_a_failed_reset_does_not_end_the_pass(poller, monkeypatch):
    # Two accounts on different mail servers, so the second isn't skipped as
    # the same unreachable server.
    _schedule(poller.db_path, "a", due_ago=timedelta(minutes=2), account_id="acct-a")
    _schedule(poller.db_path, "b", due_ago=timedelta(minutes=1), account_id="acct-b")
    monkeypatch.setattr(email_pollers, "_get_email_config", lambda account_id=None, owner="": {
        "from_address": "me@example.com", "smtp_host": f"smtp.{account_id}.example", "smtp_port": 465})
    poller.outcomes.extend([DNS_FAILURE, None])
    real_connect = sqlite3.connect

    class LockedOnReset:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if "unreachable_attempts=COALESCE" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: LockedOnReset(real_connect(*a, **k)))
    result = email_pollers._scheduled_poll_once()
    monkeypatch.setattr(sqlite3, "connect", real_connect)

    # The row whose reset failed doesn't stop the other one going out.
    assert len(poller.sends) == 2
    assert result["failed"] == []
    assert len(result["sent"]) == 1


def test_from_falls_back_to_the_smtp_user(poller):
    poller.config = {"from_address": "", "smtp_user": "me@example.com"}
    _schedule(poller.db_path, "s5")

    assert email_pollers._scheduled_poll_once() == {"sent": ["s5"], "failed": []}
    [(from_addr, message)] = poller.sends
    assert from_addr == "me@example.com"
    assert "From: me@example.com" in message


def test_queued_task_output_keeps_its_task_kind(poller):
    email_helpers._queue_unsent_email(
        to_addr="me@example.com", subject="[Task] Morning Brief", body="Daily brief",
        account_id="acct-1", owner="admin", odysseus_kind="task",
    )

    result = email_pollers._scheduled_poll_once()

    assert len(result["sent"]) == 1 and result["failed"] == []
    [(_, message)] = poller.sends
    assert "X-Odysseus-Kind: task" in message
    assert "X-Odysseus-Origin: odysseus-ui" in message
    assert "Subject: [Task] Morning Brief" in message


def test_one_unreachable_server_costs_one_attempt_per_pass(poller):
    # Twenty queued emails for a server that times out must not mean twenty
    # timeouts per pass. Later rows wait without using up their budget.
    for i in range(3):
        _schedule(poller.db_path, f"q{i}", due_ago=timedelta(minutes=10 - i))
    poller.outcomes.append(TimeoutError("timed out"))

    assert email_pollers._scheduled_poll_once() == {"sent": [], "failed": []}

    assert len(poller.sends) == 1
    # The server was unreachable for all three on this pass, so each counts it.
    assert [_row(poller.db_path, f"q{i}") for i in range(3)] == [("pending", None, 1)] * 3

    # Once the server answers, the next pass sends all of them.
    assert sorted(email_pollers._scheduled_poll_once()["sent"]) == ["q0", "q1", "q2"]


def test_the_attempt_count_adds_to_what_is_stored(poller):
    # Another poller (cron, say) counted an attempt after this pass read the
    # row. Writing back the count this pass read would lose that attempt.
    _schedule(poller.db_path, "s9")

    def other_poller_counts_one():
        conn = sqlite3.connect(poller.db_path)
        conn.execute("UPDATE scheduled_emails SET unreachable_attempts = unreachable_attempts + 1 WHERE id='s9'")
        conn.commit()
        conn.close()

    poller.during_send = other_poller_counts_one
    poller.outcomes.append(DNS_FAILURE)

    email_pollers._scheduled_poll_once()

    assert _row(poller.db_path, "s9")[2] == 2


def test_a_row_waiting_behind_an_unreachable_server_still_runs_out(poller):
    _schedule(poller.db_path, "front", due_ago=timedelta(minutes=2))
    _schedule(poller.db_path, "behind", due_ago=timedelta(minutes=1),
              attempts=email_pollers._UNREACHABLE_MAX_ATTEMPTS - 1)
    poller.outcomes.append(DNS_FAILURE)

    result = email_pollers._scheduled_poll_once()

    assert [item["id"] for item in result["failed"]] == ["behind"]
    assert "nodename nor servname" in _row(poller.db_path, "behind")[1]
    assert len(poller.sends) == 1


def test_a_row_being_tried_still_shows_in_the_scheduled_list(poller):
    router = email_routes.setup_email_routes()
    list_scheduled = next(route.endpoint for route in router.routes
                          if route.path == "/api/email/scheduled" and "GET" in route.methods)
    _schedule(poller.db_path, "s10")
    seen = []
    poller.during_send = lambda: seen.append(asyncio.run(list_scheduled(owner="admin")))
    poller.outcomes.append(TimeoutError("timed out"))

    email_pollers._scheduled_poll_once()

    assert [(item["id"], item["status"]) for item in seen[0]["scheduled"]] == [("s10", "sending")]


@pytest.mark.skipif(not hasattr(errno, "WSAENETUNREACH"), reason="Windows socket error codes")
def test_windows_socket_codes_count_as_unreachable():
    assert email_helpers._smtp_server_unreachable(OSError(errno.WSAENETUNREACH, "unreachable"))


def test_the_same_server_for_another_owner_gets_its_own_attempt(poller):
    # The outbound address policy depends on the owner, so one owner's
    # unreachable result says nothing about another's.
    _schedule(poller.db_path, "alice-row", due_ago=timedelta(minutes=2), owner="alice")
    _schedule(poller.db_path, "bob-row", due_ago=timedelta(minutes=1), owner="bob")
    poller.outcomes.extend([DNS_FAILURE, DNS_FAILURE])

    email_pollers._scheduled_poll_once()

    assert len(poller.sends) == 2


def test_a_row_skipped_behind_an_unreachable_server_logs_its_first_miss(poller, caplog):
    _schedule(poller.db_path, "tries", due_ago=timedelta(minutes=2))
    _schedule(poller.db_path, "skipped", due_ago=timedelta(minutes=1))
    poller.outcomes.extend([DNS_FAILURE] * 2)

    with caplog.at_level(logging.WARNING, logger=email_pollers.logger.name):
        for _ in range(2):
            email_pollers._scheduled_poll_once()

    lines = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    assert len(lines) == 1 and "unreachable" in lines[0]


def test_cancelling_during_an_attempt_removes_the_staged_attachments(poller, monkeypatch):
    cleaned = []
    monkeypatch.setattr(email_pollers, "_cleanup_compose_uploads", lambda attachments: cleaned.append(attachments))
    monkeypatch.setattr(email_pollers, "_attach_compose_uploads", lambda outer, attachments: None)
    cancel = _cancel_endpoint()
    _schedule(poller.db_path, "with-file", attachments='[{"path": "upload-1"}]')
    poller.during_send = lambda: asyncio.run(cancel("with-file", owner="admin"))
    poller.outcomes.append(DNS_FAILURE)

    email_pollers._scheduled_poll_once()

    assert _row(poller.db_path, "with-file")[0] == "cancelled"
    assert cleaned == [[{"path": "upload-1"}]]


def test_a_cancel_during_an_attempt_that_fails_removes_the_staged_attachments(poller, monkeypatch):
    # The attempt ends in a final error, not an unreachable server. The
    # cancelled row stays cancelled and nothing sends it again, so its staged
    # files go. A failed row that nobody cancelled keeps its files, as before.
    cleaned = []
    monkeypatch.setattr(email_pollers, "_cleanup_compose_uploads", lambda attachments: cleaned.append(attachments))
    monkeypatch.setattr(email_pollers, "_attach_compose_uploads", lambda outer, attachments: None)
    cancel = _cancel_endpoint()
    _schedule(poller.db_path, "cancelled-file", due_ago=timedelta(minutes=2), attachments='[{"path": "upload-1"}]')
    _schedule(poller.db_path, "failed-file", due_ago=timedelta(minutes=1), attachments='[{"path": "upload-2"}]')

    def cancel_one_row():
        if "X-Odysseus-Ref: cancelled-file" in poller.sends[-1][1]:
            asyncio.run(cancel("cancelled-file", owner="admin"))

    poller.during_send = cancel_one_row
    auth_error = smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    poller.outcomes.extend([auth_error, auth_error])

    email_pollers._scheduled_poll_once()

    assert len(poller.sends) == 2
    assert _row(poller.db_path, "cancelled-file")[0] == "cancelled"
    assert _row(poller.db_path, "failed-file")[0] == "failed"
    assert cleaned == [[{"path": "upload-1"}]]


def test_an_error_before_the_claim_leaves_the_pending_row_alone(poller, monkeypatch):
    # Only a row this pass claimed can go back to the queue. An error that
    # looks like an unreachable server before the claim must not count an
    # attempt or remove the staged files of a row that is still pending.
    cleaned = []
    monkeypatch.setattr(email_pollers, "_cleanup_compose_uploads", lambda attachments: cleaned.append(attachments))
    import src.email_calendar_settlement as settlement

    def refuse(owner):
        raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")

    monkeypatch.setattr(settlement, "admitted_owner_generation", refuse)
    _schedule(poller.db_path, "with-file", attachments='[{"path": "upload-1"}]')

    result = email_pollers._scheduled_poll_once()

    assert [item["id"] for item in result["failed"]] == ["with-file"]
    assert _row(poller.db_path, "with-file") == ("pending", None, 0)
    assert cleaned == []
    assert poller.sends == []


def test_queued_task_output_is_not_filed_in_sent_twice(poller, monkeypatch):
    # A direct task send never appends to Sent, and Gmail keeps its own copy
    # of SMTP mail. A "send later" email still gets its Sent copy.
    appended = []

    class RecordingImap:
        def __init__(self, account_id=None, owner=""):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def append(self, folder, flags, date_time, message):
            appended.append(message)

    monkeypatch.setattr(email_pollers, "_imap", RecordingImap)
    email_helpers._queue_unsent_email(
        to_addr="me@example.com", subject="[Task] Morning Brief", body="Daily brief",
        account_id="acct-1", owner="admin", odysseus_kind="task",
    )
    _schedule(poller.db_path, "later")

    result = email_pollers._scheduled_poll_once()

    assert len(result["sent"]) == 2
    assert len(appended) == 1 and b"Subject: Subject" in appended[0]
