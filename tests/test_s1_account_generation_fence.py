"""Stale background work cannot act for a deleted, renamed or recreated account.

The account generation is the auth record's ``created`` stamp. Email poll
passes register with ``core.account_operations``; deletion drains them before
purging and rename refuses while they run. Calendar settlement re-validates
the admitted generation and mailbox ownership at every step.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import AuthManager
from tests.helpers.account_lifecycle import install_account_lifecycle


def _payload(summary="Appointment"):
    return {"action": "create_event", "summary": summary, "dtstart": "2026-01-08T12:00:00"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    from routes.email import email_helpers
    import routes.email.email_pollers as email_pollers

    env = install_account_lifecycle(
        tmp_path, monkeypatch, users=("alice",), mailboxes={"acct-alice": "alice"},
    )
    scheduled = tmp_path / "scheduled.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", scheduled)
    monkeypatch.setattr(email_pollers, "SCHEDULED_DB", scheduled)
    email_helpers._init_scheduled_db()
    monkeypatch.setattr("routes.prefs_routes.PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(tmp_path / "deep_research"))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(tmp_path / "memory.json"))
    env.scheduled = scheduled
    return env


def _client(env):
    from routes import auth_routes

    app = FastAPI()
    app.state.auth_manager = env.manager
    app.state.session_manager = SimpleNamespace(sessions={})
    app.state.upload_handler = None
    app.state.invalidate_token_cache = lambda: None
    app.include_router(auth_routes.setup_auth_routes(env.manager))
    client = TestClient(app)
    client.cookies.set("odysseus_session", env.manager.create_session_trusted(env.admin))
    return client


def _rows(path, owner=None):
    with sqlite3.connect(path) as conn:
        query = "SELECT owner, message_id, settlement_state FROM email_calendar_extractions"
        if owner is None:
            return conn.execute(query).fetchall()
        return conn.execute(query + " WHERE owner=?", (owner,)).fetchall()


# --- account generation ---------------------------------------------------

def test_bootstrap_record_without_generation_is_backfilled_durably(tmp_path):
    path = tmp_path / "auth.json"
    hashed = bcrypt.hashpw(b"admin-password-1", bcrypt.gensalt(4)).decode()
    # setup.py's create_default_admin shape: no `created`.
    path.write_text(json.dumps({"users": {"admin": {
        "password_hash": hashed, "password_policy": "bcrypt-72-v1", "is_admin": True}}}))
    stamp = AuthManager(str(path)).get_user_created_stamp("admin")
    assert isinstance(stamp, float)
    on_disk = json.loads(path.read_text())["users"]["admin"]
    assert on_disk["created"] == stamp
    assert on_disk["password_policy"] == "bcrypt-72-v1"
    assert AuthManager(str(path)).get_user_created_stamp("admin") == stamp


def test_record_written_later_by_another_process_gets_a_generation(tmp_path):
    path = tmp_path / "auth.json"
    mgr = AuthManager(str(path))
    assert mgr.create_user("admin", "admin-password-1", is_admin=True)
    raw = json.loads(path.read_text())
    raw["users"]["carol"] = {"password_hash": raw["users"]["admin"]["password_hash"], "is_admin": False}
    path.write_text(json.dumps(raw))
    stamp = mgr.get_user_created_stamp("carol")
    assert isinstance(stamp, float)
    assert json.loads(path.read_text())["users"]["carol"]["created"] == stamp


def test_generation_follows_rename_and_changes_on_recreation(tmp_path):
    mgr = AuthManager(str(tmp_path / "auth.json"))
    assert mgr.create_user("admin", "admin-password-1", is_admin=True)
    assert mgr.create_user("alice", "alice-password-1")
    original = mgr.get_user_created_stamp("alice")
    assert mgr.rename_user("alice", "bob", "admin")
    assert mgr.get_user_created_stamp("bob") == original
    assert mgr.users["bob"]["password_policy"] == "bcrypt-72-v1"
    assert mgr.create_user("alice", "alice-password-2")
    assert mgr.get_user_created_stamp("alice") != original
    assert mgr.delete_user("bob", "admin") and mgr.finish_delete_user("bob")
    assert mgr.create_user("bob", "bob-password-2")
    assert mgr.get_user_created_stamp("bob") != original


# --- admission and drain --------------------------------------------------

def test_drain_waits_for_admitted_work_and_refuses_new_admissions():
    from core.account_operations import (
        AccountBusy, active_operations, admitted_account_operation, draining_account)

    admitted, release, drained = threading.Event(), threading.Event(), threading.Event()

    def background():
        with admitted_account_operation("Alice"):
            admitted.set()
            release.wait(5)

    def deletion():
        with draining_account("alice", timeout=5):
            drained.set()

    worker = threading.Thread(target=background)
    worker.start()
    assert admitted.wait(5)
    deleter = threading.Thread(target=deletion)
    deleter.start()
    assert not drained.wait(0.2), "drain finished while admitted work was running"
    with pytest.raises(AccountBusy):
        with admitted_account_operation("alice"):
            pass
    release.set()
    worker.join(5)
    deleter.join(5)
    assert drained.is_set()
    assert active_operations("alice") == 0
    with admitted_account_operation("alice"):
        assert active_operations("alice") == 1


def test_drain_timeout_raises_and_leaves_no_state():
    from core.account_operations import AccountBusy, admitted_account_operation, draining_account

    with admitted_account_operation("alice"):
        with pytest.raises(AccountBusy):
            with draining_account("alice", timeout=0.05):
                pytest.fail("drain must not succeed while work is admitted")
    with draining_account("alice", timeout=0):
        pass
    with admitted_account_operation("alice"):
        pass


# --- calendar settlement fence ---------------------------------------------

@pytest.mark.asyncio
async def test_settlement_requires_an_admitted_operation(env):
    from src.email_calendar_settlement import CalendarSettlement, StaleSettlementOwner

    ledger = CalendarSettlement(env.scheduled, "alice", "msg", "acct-alice")
    with pytest.raises(StaleSettlementOwner):
        ledger.persist([_payload()], "1")
    assert _rows(env.scheduled) == []


@pytest.mark.asyncio
async def test_recreated_owner_does_not_inherit_admitted_settlement(env):
    from core.account_operations import admitted_account_operation
    from src.email_calendar_settlement import CalendarSettlement, StaleSettlementOwner, pending_messages

    calls = []

    async def manage(args, **kwargs):
        calls.append(kwargs)
        return {"exit_code": 0, "uid": kwargs["settlement_event_uid"]}

    with admitted_account_operation("alice"):
        stale = CalendarSettlement(env.scheduled, "alice", "msg", "acct-alice")
        stale.persist([_payload()], "1")
    # Out-of-band delete and same-name recreation (no drain involved).
    mgr = env.manager
    assert mgr.delete_user("alice", env.admin) and mgr.finish_delete_user("alice")
    assert mgr.create_user("alice", "alice-password-2")
    with admitted_account_operation("alice"):
        with pytest.raises(StaleSettlementOwner):
            CalendarSettlement(env.scheduled, "alice", "other-msg", "acct-alice",
                               generation=stale.generation).persist([_payload()], "2")
        assert stale.claim() is None
        assert await stale.run(manage) == (0, False, 0)
        # The stale row stays pending and inaccessible; nothing was created.
        assert calls == []
        assert pending_messages(env.scheduled, "alice", "acct-alice") == ["msg"]
        fresh = CalendarSettlement(env.scheduled, "alice", "msg", "acct-alice")
        assert fresh.generation != stale.generation


@pytest.mark.asyncio
async def test_settlement_stops_when_mailbox_owner_changes(env):
    import core.database as cdb
    from core.account_operations import admitted_account_operation
    from src.email_calendar_settlement import CalendarSettlement

    async def manage(args, **kwargs):
        pytest.fail("dispatched for a mailbox the owner no longer holds")

    with admitted_account_operation("alice"):
        ledger = CalendarSettlement(env.scheduled, "alice", "msg", "acct-alice")
        ledger.persist([_payload()], "1")
        with cdb.SessionLocal() as db:
            db.query(cdb.EmailAccount).filter(cdb.EmailAccount.id == "acct-alice").update(
                {"owner": env.admin})
            db.commit()
        assert await ledger.run(manage) == (0, False, 0)


@pytest.mark.asyncio
async def test_paused_extraction_drains_deletion_and_leaves_nothing_for_recreated_user(env, monkeypatch):
    import routes.auth_routes as auth_routes
    import routes.email.email_pollers as email_pollers
    import src.tool_implementations as tool_implementations
    import core.account_operations as account_operations
    from src.email_calendar_settlement import pending_messages

    raw_email = (
        b"From: Organizer <organizer@external.example>\r\n"
        b"To: Alice <alice@example.com>\r\n"
        b"Subject: New appointment\r\n"
        b"Message-ID: <generation-fence@external.example>\r\n"
        b"Date: Tue, 01 Jan 2026 12:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Please add a new appointment next Tuesday at noon. This message is long enough to process."
    )

    class FakeImap:
        def select(self, _folder, readonly=True):
            return "OK", []

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1"]
            if command == "FETCH":
                return "OK", [(b"1 (RFC822)", raw_email)]
            raise AssertionError(command)

        def logout(self):
            return None

    inference_started, release_inference = asyncio.Event(), asyncio.Event()
    created = []

    async def paused_llm(messages, **kwargs):
        inference_started.set()
        await release_inference.wait()
        return json.dumps([{"action": "create", "title": "Meeting", "date": "2026-01-08T12:00:00"}])

    async def manage(args, owner="", repair_existing=True, *, settlement_event_uid):
        created.append((owner, settlement_event_uid))
        return {"exit_code": 0, "uid": settlement_event_uid}

    monkeypatch.setattr(email_pollers, "_load_settings", lambda: {"email_auto_calendar": True})
    monkeypatch.setattr(email_pollers, "_imap_connect", lambda account_id=None, owner="": FakeImap())
    monkeypatch.setattr(email_pollers, "_get_email_config",
                        lambda account_id=None, owner="": {"from_address": "alice@example.com"})
    monkeypatch.setattr(email_pollers, "resolve_task_candidates",
                        lambda owner=None: [("https://utility.example.invalid/v1", "utility-model", {})])
    monkeypatch.setattr(email_pollers, "task_llm_call_async", paused_llm)
    monkeypatch.setattr(tool_implementations, "do_manage_calendar", manage)
    monkeypatch.setattr(account_operations, "DELETION_DRAIN_SECONDS", 0.3)

    client = _client(env)
    poll = asyncio.create_task(email_pollers._auto_summarize_pass_single(account_id="acct-alice"))
    await asyncio.wait_for(inference_started.wait(), 5)

    # Pause point 1: extraction admitted, inference in flight. Deletion and
    # rename are refused; nothing about the account changes.
    resp = await asyncio.to_thread(client.request, "DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 409, resp.text
    assert env.manager.is_user_active("alice")
    resp = await asyncio.to_thread(client.put, "/api/auth/users/alice/rename", json={"username": "bob"})
    assert resp.status_code == 409, resp.text
    assert env.manager.is_user_active("alice")

    release_inference.set()
    result = await asyncio.wait_for(poll, 10)
    assert "created 1 calendar event(s)" in result
    assert [owner for owner, _ in created] == ["alice"]
    assert [row[0] for row in _rows(env.scheduled)] == ["alice"]

    # With the pass finished, deletion drains immediately and purges the ledger.
    resp = await asyncio.to_thread(client.request, "DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 200, resp.text
    assert _rows(env.scheduled) == []

    assert env.manager.create_user("alice", "alice-password-2")
    assert pending_messages(env.scheduled, "alice", "acct-alice") == []
    assert len(created) == 1


@pytest.mark.asyncio
async def test_rename_moves_settlement_obligations_to_the_same_account(env):
    from core.account_operations import admitted_account_operation
    from src.email_calendar_settlement import CalendarSettlement, pending_messages

    calls = []

    async def manage(args, owner="", **kwargs):
        calls.append(owner)
        return {"exit_code": 0, "uid": kwargs["settlement_event_uid"]}

    with admitted_account_operation("alice"):
        ledger = CalendarSettlement(env.scheduled, "alice", "msg", "acct-alice")
        ledger.persist([_payload()], "1")
    client = _client(env)
    resp = client.put("/api/auth/users/alice/rename", json={"username": "bob"})
    assert resp.status_code == 200, resp.text
    assert _rows(env.scheduled) == [("bob", "msg", "pending")]

    # A new account named alice neither sees nor settles bob's obligation.
    assert env.manager.create_user("alice", "alice-password-2")
    with admitted_account_operation("alice"):
        assert pending_messages(env.scheduled, "alice", "acct-alice") == []
        assert await ledger.run(manage) == (0, False, 0)
    assert calls == []

    # The renamed account keeps its generation and settles the obligation.
    with admitted_account_operation("bob"):
        assert pending_messages(env.scheduled, "bob", "acct-alice") == ["msg"]
        renamed = CalendarSettlement(env.scheduled, "bob", "msg", "acct-alice")
        assert renamed.generation == ledger.generation
        assert await renamed.run(manage) == (1, True, 0)
    assert calls == ["bob"]
