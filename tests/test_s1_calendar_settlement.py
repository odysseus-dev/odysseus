"""Regression for durable model-only calendar extraction settlement."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tests.helpers.account_lifecycle import install_account_lifecycle


@pytest.fixture(autouse=True)
def account_lifecycle(tmp_path, monkeypatch):
    """Settlement is fenced on an active account generation owning the mailbox."""
    from core.account_operations import admitted_account_operation

    env = install_account_lifecycle(
        tmp_path, monkeypatch, users=("alice",),
        mailboxes={"account": "alice", "acct-alice": "alice", "other": "alice"},
    )
    # Direct ledger tests stand in for an admitted poll pass.
    with admitted_account_operation("alice"):
        yield env


@pytest.mark.asyncio
async def test_partial_calendar_failure_does_not_repeat_inference(tmp_path, monkeypatch):
    import routes.email.email_helpers as email_helpers
    import routes.email.email_pollers as email_pollers
    import src.tool_implementations as tool_implementations

    db_path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_pollers, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()
    raw_email = (
        b"From: Organizer <organizer@external.example>\r\n"
        b"To: Alice <alice@example.com>\r\n"
        b"Subject: New appointment\r\n"
        b"Message-ID: <calendar-retry@external.example>\r\n"
        b"Date: Tue, 01 Jan 2026 12:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Please add a new appointment next Tuesday at noon. This message is long enough to process."
    )

    mail_available = True

    class FakeImap:
        def select(self, _folder, readonly=True):
            return "OK", []

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1" if mail_available else b""]
            if command == "FETCH":
                return "OK", [(b"1 (RFC822)", raw_email)]
            raise AssertionError(command)

        def logout(self):
            return None

    import src.email_calendar_settlement as settlement

    clock = [1000.0]
    monkeypatch.setattr(settlement, "time", SimpleNamespace(time=lambda: clock[0]))
    llm_calls = 0
    write_calls = 0

    async def fake_task_llm(messages, **kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return json.dumps([
            {"action": "create", "title": "First", "date": "2026-01-08T12:00:00"},
            {"action": "create", "title": "Second", "date": "2026-01-08T14:00:00"},
        ])

    written = []

    async def failing_manage_calendar(args, owner="", repair_existing=True, *, settlement_event_uid):
        nonlocal write_calls
        write_calls += 1
        assert repair_existing is False
        assert owner == "alice"
        written.append((json.loads(args)["summary"], settlement_event_uid))
        if written[-1][0] == "First" or write_calls == 3:
            return {"exit_code": 0, "uid": settlement_event_uid}
        return {"exit_code": 1, "error": "temporary database failure", "settlement_status": "retryable"}

    monkeypatch.setattr(email_pollers, "_load_settings", lambda: {"email_auto_calendar": True})
    monkeypatch.setattr(email_pollers, "_owner_for_email_account", lambda _aid: "alice")
    monkeypatch.setattr(email_pollers, "_imap_connect", lambda account_id=None, owner="": FakeImap())
    monkeypatch.setattr(
        email_pollers,
        "_get_email_config",
        lambda account_id=None, owner="": {"from_address": "alice@example.com"},
    )
    monkeypatch.setattr(
        email_pollers,
        "resolve_task_candidates",
        lambda owner=None: [("https://utility.example.invalid/v1/chat/completions", "utility-model", {})],
    )
    monkeypatch.setattr(email_pollers, "task_llm_call_async", fake_task_llm)
    monkeypatch.setattr(tool_implementations, "do_manage_calendar", failing_manage_calendar)

    await email_pollers._auto_summarize_pass_single(account_id="acct-alice")
    calls_after_first_pass = llm_calls
    await email_pollers._auto_summarize_pass_single(account_id="acct-alice")
    assert calls_after_first_pass == 1
    assert llm_calls == 1
    assert write_calls == 2  # retry backoff prevents immediate repeat
    clock[0] += settlement.RETRY_SECONDS
    mail_available = False
    monkeypatch.setattr(email_pollers, "_latest_inbox_fallback_uids", lambda conn, reconnect: ([], conn))
    monkeypatch.setattr(email_pollers, "resolve_task_candidates", lambda **kwargs: [])
    result = await email_pollers._auto_summarize_pass_single(account_id="acct-alice")
    assert "created 1 calendar event(s)" in result
    assert llm_calls == 1
    assert write_calls == 3
    assert written[1] == written[2]
    with sqlite3.connect(db_path) as conn:
        state, raw_uids, created = conn.execute(
            "SELECT settlement_state, event_uids, events_created FROM email_calendar_extractions"
        ).fetchone()
    assert state == "settled"
    assert json.loads(raw_uids) == [written[0][1], written[1][1]]
    assert created == 2

@pytest.fixture
def settlement_db(tmp_path, monkeypatch):
    from routes.email import email_helpers
    from src import email_calendar_settlement as module

    path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", path)
    email_helpers._init_scheduled_db()
    clock = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0]))
    return path, clock


def _payload(summary="Appointment"):
    return {"action": "create_event", "summary": summary, "dtstart": "2026-01-08T12:00:00"}


@pytest.mark.asyncio
async def test_terminal_failure_and_retry_budget_survive_restart(settlement_db):
    from src.email_calendar_settlement import CalendarSettlement, pending_messages, RETRY_SECONDS

    path, clock = settlement_db
    calls = []

    async def manage(args, **kwargs):
        title = json.loads(args)["summary"]
        calls.append((title, kwargs["settlement_event_uid"]))
        return {"exit_code": 1, "settlement_status": "terminal" if title == "Invalid" else "retryable"}

    first = CalendarSettlement(path, "alice", "msg", "account")
    first.persist([_payload("Invalid"), _payload("Transient")], "1")
    assert await first.run(manage) == (0, False, 1)
    assert pending_messages(path, "alice", "account") == []
    assert pending_messages(path, "bob", "account") == []
    assert pending_messages(path, "alice", "other") == []

    for delay in (RETRY_SECONDS, RETRY_SECONDS * 2):
        clock[0] += delay
        assert pending_messages(path, "alice", "account") == ["msg"]
        restarted = CalendarSettlement(path, "alice", "msg", "account")
        await restarted.run(manage)

    clock[0] += 10000
    assert await restarted.run(manage) == (0, True, 2)
    assert [title for title, _ in calls] == ["Invalid", "Transient", "Transient", "Transient"]
    assert len({uid for title, uid in calls if title == "Transient"}) == 1
    assert pending_messages(path, "alice", "account") == []
    with sqlite3.connect(path) as conn:
        state, raw = conn.execute(
            "SELECT settlement_state, settlement_json FROM email_calendar_extractions"
        ).fetchone()
    assert state == "recovery_required"
    entries = json.loads(raw)
    assert [e["state"] for e in entries] == ["terminal", "recovery_required"]
    assert [e["attempts"] for e in entries] == [1, 3]


@pytest.mark.asyncio
async def test_concurrent_pollers_use_first_persisted_intent_and_one_claim(settlement_db):
    import asyncio
    from src.email_calendar_settlement import CalendarSettlement

    path, _ = settlement_db
    first = CalendarSettlement(path, "alice", "msg", "account")
    second = CalendarSettlement(path, "alice", "msg", "account")
    first.persist([_payload("Original")], "1")
    second.persist([_payload("Different inference")], "1")
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def manage(args, **kwargs):
        calls.append(json.loads(args))
        started.set()
        await release.wait()
        return {"exit_code": 0, "uid": kwargs["settlement_event_uid"]}

    running = asyncio.create_task(first.run(manage))
    try:
        await started.wait()
        assert await second.run(manage) == (0, False, 0)
        # Another account belonging to the same owner cannot claim this row.
        assert await CalendarSettlement(path, "alice", "msg", "other").run(manage) == (0, True, 0)
    finally:
        release.set()
        await running
    assert await second.run(manage) == (0, True, 0)
    assert [call["summary"] for call in calls] == ["Original"]


@pytest.fixture
def calendar_db(tmp_path, monkeypatch):
    import core.database as cdb
    import routes.calendar_routes as calendar_routes
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    monkeypatch.setattr(calendar_routes, "SessionLocal", factory)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_lost_ack_reconciles_real_local_commit_and_never_recreates(
    settlement_db, calendar_db, monkeypatch,
):
    import core.database as cdb
    import routes.calendar_routes as calendar_routes
    from src.caldav_sync import _load_event_for_writeback
    from src.email_calendar_settlement import CalendarSettlement, LEASE_SECONDS
    from src.tools.calendar import do_manage_calendar

    path, clock = settlement_db
    with calendar_db() as db:
        db.add(cdb.CalendarCal(id="calendar-a", owner="alice", name="Main", source="caldav"))
        db.commit()

    pushed = []

    async def lost_response(owner, uid, action):
        pushed.append((owner, uid, action))
        raise TimeoutError("simulated lost response after local commit")

    monkeypatch.setattr(calendar_routes, "_push_caldav_event_after_commit", lost_response)
    ledger = CalendarSettlement(path, "alice", "msg", "account")
    ledger.persist([_payload()], "1")
    index, entry, reconcile = ledger.claim()
    assert index == 0 and not reconcile
    # Crash after real application DB commit but before the ledger ack.
    result = await do_manage_calendar(
        json.dumps(entry["payload"]), owner="alice", repair_existing=False,
        settlement_event_uid=entry["id"],
    )
    assert result["settlement_status"] == "ambiguous"
    assert pushed == [("alice", entry["id"], "create")]
    with calendar_db() as db:
        event = db.get(cdb.CalendarEvent, entry["id"])
        assert event.summary == "Appointment"
        assert event.caldav_sync_pending == "create"
    source, calendar_id, payload = _load_event_for_writeback("alice", entry["id"])
    assert (source, calendar_id) == ("caldav", "calendar-a")
    assert payload["_create_only"] is True

    async def must_not_create(*args, **kwargs):
        pytest.fail("Ambiguous creation must reconcile, not dispatch again")

    restarted = CalendarSettlement(path, "alice", "msg", "account")
    assert await restarted.run(must_not_create) == (0, False, 0)
    clock[0] += LEASE_SECONDS
    assert await restarted.run(must_not_create) == (0, True, 0)
    with calendar_db() as db:
        assert db.query(cdb.CalendarEvent).count() == 1
    with sqlite3.connect(path) as conn:
        assert json.loads(conn.execute(
            "SELECT event_uids FROM email_calendar_extractions"
        ).fetchone()[0]) == [entry["id"]]

    # An interrupted claim without a matching durable row is not evidence
    # that it is safe to repeat creation; an operator must reconcile it.
    missing = CalendarSettlement(path, "alice", "missing", "account")
    missing.persist([_payload("Interrupted")], "2")
    missing.claim()
    clock[0] += LEASE_SECONDS
    assert await missing.run(must_not_create) == (0, True, 1)


@pytest.mark.asyncio
async def test_real_calendar_validation_failure_is_terminal_and_precommit_failure_retryable(
    settlement_db, calendar_db, monkeypatch,
):
    import core.database as cdb
    import src.tools.calendar as calendar_tool
    from sqlalchemy.exc import OperationalError
    from src.email_calendar_settlement import CalendarSettlement

    path, _ = settlement_db
    invalid = CalendarSettlement(path, "alice", "invalid", "account")
    invalid.persist([dict(_payload(), dtstart="not a date")], "1")
    assert await invalid.run(calendar_tool.do_manage_calendar) == (0, True, 1)

    def database_busy(*args, **kwargs):
        raise OperationalError("fixture", {}, RuntimeError("database temporarily unavailable"))

    monkeypatch.setattr(calendar_tool, "reserve_upload_references", database_busy)
    transient = CalendarSettlement(path, "alice", "transient", "account")
    transient.persist([_payload()], "2")
    assert await transient.run(calendar_tool.do_manage_calendar) == (0, False, 0)
    with calendar_db() as db:
        assert db.query(cdb.CalendarEvent).count() == 0


@pytest.mark.asyncio
async def test_legacy_rows_survive_upgrade_and_are_not_replayed(tmp_path, monkeypatch):
    from routes.email import email_helpers
    from src.email_calendar_settlement import CalendarSettlement

    path = tmp_path / "legacy.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE email_calendar_extractions (message_id TEXT PRIMARY KEY, "
            "uid TEXT, event_uids TEXT, events_created INTEGER, created_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO email_calendar_extractions VALUES ('old','1','[\"old-event\"]',1,'2026-01-01')")
    email_helpers._init_scheduled_db()
    email_helpers._init_scheduled_db()

    async def must_not_create(*args, **kwargs):
        pytest.fail("Legacy completed extraction replayed")

    ledger = CalendarSettlement(path, "", "old", None)
    ledger.persist([_payload()], "1")
    assert await ledger.run(must_not_create) == (0, True, 0)
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT owner, event_uids, events_created, settlement_json FROM email_calendar_extractions"
        ).fetchone() == ("", '["old-event"]', 1, None)


@pytest.mark.asyncio
async def test_clear_task_cache_does_not_remove_side_effect_settlement(settlement_db, monkeypatch):
    from routes.email import email_helpers
    from routes.task import task_routes
    from src.email_calendar_settlement import CalendarSettlement

    path, _ = settlement_db
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", path)
    ledger = CalendarSettlement(path, "alice", "durable", "account")
    ledger.persist([_payload()], "1")
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO email_calendar_extractions (message_id, owner, created_at) VALUES (?, ?, '2026-01-01')",
            [("legacy", "alice"), ("other", "bob")],
        )

    class FakeDb:
        def query(self, model):
            return self

        def filter(self, *args):
            return self

        def first(self):
            return SimpleNamespace(id="task", owner="alice", action="extract_email_events")

        def close(self):
            pass

    monkeypatch.setattr(task_routes, "SessionLocal", FakeDb)
    monkeypatch.setattr(task_routes, "get_current_user", lambda request: "alice")
    router = task_routes.setup_task_routes(task_scheduler=SimpleNamespace(pop_notifications=lambda owner: []))
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/tasks/{task_id}/clear-cache")
    result = await endpoint(SimpleNamespace(), "task")
    assert result["cleared"]["email_calendar_extractions"] == 1
    with sqlite3.connect(path) as conn:
        assert conn.execute(
            "SELECT message_id, owner FROM email_calendar_extractions ORDER BY message_id"
        ).fetchall() == [("durable", "alice"), ("other", "bob")]


def test_caldav_create_timeout_reconciles_without_update_or_duplicate():
    from datetime import datetime
    from caldav.lib.error import NotFoundError
    from src.caldav_writeback import push_event, _stable_cal_id

    class Remote:
        url = "https://calendar.example.invalid/calendar/"
        existing = None
        creates = 0
        lookup_failure = False

        def event_by_uid(self, uid):
            if self.lookup_failure:
                raise TimeoutError("lookup unavailable")
            if self.existing is None:
                raise NotFoundError("missing")
            return self.existing

        def save_event(self, ical, *, no_overwrite):
            assert no_overwrite
            self.creates += 1
            self.existing = SimpleNamespace(url=self.url + "event.ics", etag="fixture", data="remote")
            raise TimeoutError("response lost after create")

    remote = Remote()
    cal_id = _stable_cal_id(remote.url)
    event = dict(uid="odysseus-email-test", summary="Appointment", _create_only=True,
                 dtstart=datetime(2026, 1, 8, 12), dtend=datetime(2026, 1, 8, 13))
    remote.lookup_failure = True
    with pytest.raises(TimeoutError):
        push_event([remote], cal_id, event)
    assert remote.creates == 0
    remote.lookup_failure = False
    with pytest.raises(TimeoutError):
        push_event([remote], cal_id, event)
    assert remote.creates == 1
    result = push_event([remote], cal_id, event)
    assert result["ok"] and result["reconciled"]
    assert remote.creates == 1
    assert remote.existing.data == "remote"


@pytest.mark.asyncio
async def test_settlement_authority_rejects_non_create_and_extra_effects(calendar_db):
    import core.database as cdb
    from src.tools.calendar import do_manage_calendar

    for payload in (
        {"action": "update_event", "uid": "victim", "summary": "Hijacked"},
        dict(_payload(), reminder_minutes=15),
        dict(_payload(), calendar="other"),
        dict(_payload(), uid="victim"),
    ):
        result = await do_manage_calendar(
            json.dumps(payload), owner="alice", repair_existing=False,
            settlement_event_uid="odysseus-email-fixture",
        )
        assert result["settlement_status"] == "terminal"
    with calendar_db() as db:
        assert db.query(cdb.CalendarEvent).count() == 0
        assert db.query(cdb.Note).count() == 0


def test_stale_claim_cannot_overwrite_reconciliation(settlement_db):
    from src.email_calendar_settlement import CalendarSettlement, LEASE_SECONDS

    path, clock = settlement_db
    ledger = CalendarSettlement(path, "alice", "msg", "account")
    ledger.persist([_payload()], "1")
    index, original, reconcile = ledger.claim()
    assert not reconcile
    clock[0] += LEASE_SECONDS
    index2, newer, reconcile = ledger.claim()
    assert index2 == index and reconcile
    assert original["token"] != newer["token"]
    assert not ledger.finish(index, original, "settled", event_uid="stale")
    assert ledger.finish(index2, newer, "recovery_required")
    assert ledger.status() == (True, 1)



