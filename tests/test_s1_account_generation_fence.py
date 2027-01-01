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


async def test_retained_turn_and_cookie_cannot_admit_work_for_recreated_account(tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from src import tool_execution
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.tool_types import ToolBlock
    from tests.helpers.account_lifecycle import install_account_lifecycle

    manager = install_account_lifecycle(tmp_path, monkeypatch).manager
    token = manager.create_session_trusted("alice")
    reader = AuthManager(manager.auth_path)
    stamp = manager.get_user_created_stamp("alice")
    assert reader.get_username_for_token(token) == "alice"
    authority = replace(RequestAuthority.empty(owner="alice"),
                        grants=(OperationGrant("update_plan"),), owner_created=stamp)
    dispatch = AsyncMock(return_value=("fixture", {"exit_code": 0}))
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", dispatch)

    async def execute(grant):
        return (await tool_execution.execute_tool_block(
            ToolBlock("update_plan", '{"plan": []}'), owner="alice",
            request_authority=grant, security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        ))[1]

    assert (await execute(authority))["exit_code"] == 0
    assert manager.delete_user("alice", "admin")
    assert manager.finish_delete_user("alice")
    assert manager.create_user("alice", "replacement-password-2")
    assert not reader.get_username_for_token(token)
    assert (await execute(authority))["blocked"]
    dispatch.assert_awaited_once()
    refreshed = replace(authority, owner_created=manager.get_user_created_stamp("alice"))
    assert (await execute(refreshed))["exit_code"] == 0
    assert reader.get_user_created_stamp("alice") == refreshed.owner_created


@pytest.mark.parametrize("when", ["before_dispatch", "during_failed_work"])
async def test_scheduled_task_rechecks_its_sealed_generation(tmp_path, monkeypatch, when):
    from unittest.mock import AsyncMock, Mock

    from core.database import ScheduledTask, TaskRun
    from src import interactive_gate
    from src.agent_runtime.authority import seal_task_authority
    from src.task_scheduler import TaskScheduler
    from tests.helpers.account_lifecycle import install_account_lifecycle

    lifecycle = install_account_lifecycle(tmp_path, monkeypatch)
    manager = lifecycle.manager
    before_dispatch = when == "before_dispatch"
    task_type = "action" if before_dispatch else "llm"
    action = "run_local" if before_dispatch else None
    with lifecycle.factory.begin() as db:
        db.add(ScheduledTask(id="queued-fixture", name="fixture", owner="alice", task_type=task_type,
                             action=action, status="active", prompt="fixture",
                             request_authority_json=seal_task_authority("fixture", task_type, action, owner="alice")))
        db.flush()
        db.add(TaskRun(id="queued-run", task_id="queued-fixture", status="queued"))

    async def replace_account(*_):
        assert manager.delete_user("alice", "admin")
        assert manager.finish_delete_user("alice")
        assert manager.create_user("alice", "replacement-password-2", is_admin=True)

    monkeypatch.setattr("src.task_scheduler.owner_has_admin_task_privileges", lambda owner: True)
    scheduler = TaskScheduler(session_manager=None)
    notify = Mock()
    monkeypatch.setattr(scheduler, "add_notification", notify)
    if before_dispatch:
        monkeypatch.setattr(interactive_gate, "wait_for_interactive_quiet", replace_account)
        dispatch = AsyncMock()
        monkeypatch.setattr(scheduler, "_execute_action", dispatch)
    else:
        async def fail_after_replacement(*_):
            await replace_account()
            raise RuntimeError("fixture failure after revocation")

        monkeypatch.setattr(interactive_gate, "wait_for_interactive_quiet", AsyncMock())
        dispatch = AsyncMock(side_effect=fail_after_replacement)
        monkeypatch.setattr(scheduler, "_execute_llm_task", dispatch)
    await scheduler._execute_task_locked("queued-fixture", "queued-run", gate_foreground=True)
    assert dispatch.await_count == (0 if before_dispatch else 1)
    notify.assert_not_called()


def test_scheduled_mail_checks_generation_after_resolving_delivery_config(tmp_path, monkeypatch):
    import sqlite3
    import subprocess
    import sys
    from unittest.mock import Mock

    from routes.email import email_helpers, email_pollers
    from tests.helpers.account_lifecycle import install_account_lifecycle

    lifecycle = install_account_lifecycle(tmp_path, monkeypatch)
    queue = str(tmp_path / "scheduled.db")
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", queue)
    monkeypatch.setattr(email_pollers, "SCHEDULED_DB", queue)
    email_helpers._init_scheduled_db()
    with sqlite3.connect(queue) as db:
        db.execute(
            "INSERT INTO scheduled_emails (id, owner, to_addr, body, send_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("queued", "alice", "fixture@example.test", "body", "2000-01-01", "2000-01-01"),
        )

    def config_after_account_change(*args, **kwargs):
        proc = subprocess.run(
            [sys.executable, "-c", """
import sys
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from core.auth import AuthManager
manager = AuthManager(sys.argv[1])
with Session(create_engine(sys.argv[2])) as db:
    assert manager.delete_user("alice", "admin", db=db)
assert manager.finish_delete_user("alice")
assert manager.create_user("alice", "replacement-password-2")
""", lifecycle.manager.auth_path, str(lifecycle.engine.url)],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"account replacement child exited with {proc.returncode}\n"
                f"stdout:\n{proc.stdout}\n"
                f"stderr:\n{proc.stderr}"
            )
        return {"from_address": "fixture@example.test"}

    smtp = Mock()
    monkeypatch.setattr(email_pollers, "_get_email_config", config_after_account_change)
    monkeypatch.setattr(email_pollers, "_send_smtp_message", smtp)
    result = email_pollers._scheduled_poll_once()
    smtp.assert_not_called()
    assert not result["sent"]
    assert result["failed"][0]["id"] == "queued"
    assert "owner changed" in result["failed"][0]["error"]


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


# --- work admitted without a parent authority -------------------------------
def test_admitted_empty_authority_is_current_until_the_account_is_replaced(tmp_path, monkeypatch):
    from src.agent_runtime.authority import RequestAuthority, restore_task_authority, seal_task_authority

    manager = install_account_lifecycle(tmp_path, monkeypatch).manager
    # A plain empty authority carries no generation, which the fence reads
    # as revoked once auth is configured.
    assert not RequestAuthority.empty(owner="alice").owner_is_current()
    admitted = RequestAuthority.admitted_empty(owner="alice", session_id="s1")
    assert admitted.owner_is_current()
    assert admitted.grants == ()
    # A task the model schedules through the tool loopback has no parent.
    sealed = seal_task_authority("fixture", "llm", None, owner="alice", parent_authority=None)
    assert restore_task_authority(sealed, "fixture", "llm", None, owner="alice").owner_is_current()

    assert manager.delete_user("alice", "admin")
    assert manager.finish_delete_user("alice")
    assert manager.create_user("alice", "replacement-password-2")
    assert not admitted.owner_is_current()
    assert not restore_task_authority(sealed, "fixture", "llm", None, owner="alice").owner_is_current()
    assert not RequestAuthority.admitted_empty(owner="nobody").owner_is_current()


async def test_stream_admits_an_admitted_empty_authority_and_fences_a_replaced_account(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from src import llm_core
    from src.agent_runtime.authority import RequestAuthority, bind_request_authority

    manager = install_account_lifecycle(tmp_path, monkeypatch).manager

    async def inner(*_args, **_kwargs):
        yield "data: ok"

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)

    async def collect(authority):
        with bind_request_authority(authority):
            return [c async for c in llm_core.stream_llm("http://127.0.0.1:9/v1", "m", [])]

    admitted = RequestAuthority.admitted_empty(owner="alice")
    assert await collect(admitted) == ["data: ok"]
    assert manager.delete_user("alice", "admin")
    assert manager.finish_delete_user("alice")
    assert manager.create_user("alice", "replacement-password-2")
    with pytest.raises(HTTPException) as exc:
        await collect(admitted)
    assert exc.value.status_code == 403


def test_message_caches_follow_rename_and_are_purged_on_deletion(env):
    tables = ("email_body_preview_cache", "email_attachment_metadata_cache")
    with sqlite3.connect(env.scheduled) as conn:
        conn.execute("INSERT INTO email_body_preview_cache (owner, account_key, folder, uid, payload_json, updated_at) "
                     "VALUES ('alice', 'default', 'INBOX', '1', '{}', 'now')")
        conn.execute("INSERT INTO email_attachment_metadata_cache (owner, account_key, folder, uid, attachments_json, updated_at) "
                     "VALUES ('alice', 'default', 'INBOX', '1', '[]', 'now')")

    def owners():
        with sqlite3.connect(env.scheduled) as conn:
            return [sorted(r[0] for r in conn.execute(f"SELECT owner FROM {t}")) for t in tables]

    client = _client(env)
    resp = client.put("/api/auth/users/alice/rename", json={"username": "bob"})
    assert resp.status_code == 200, resp.text
    assert owners() == [["bob"], ["bob"]]
    resp = client.request("DELETE", "/api/auth/users", json={"username": "bob"})
    assert resp.status_code == 200, resp.text
    assert owners() == [[], []]


@pytest.mark.parametrize("run", ["test", "audit"])
async def test_a_skill_run_without_a_parent_reaches_the_model(tmp_path, monkeypatch, run):
    """The scheduled test and the audit have no request that brings an authority."""
    from types import SimpleNamespace

    from services.skills import agent_runner
    from src.agent_runtime import canonical_adapter

    manager = install_account_lifecycle(tmp_path, monkeypatch).manager
    seen = []

    class Reached(BaseException):
        """Ends the run where the model would start."""

    def turn(**kwargs):
        seen.append(kwargs["request_authority"])
        raise Reached

    monkeypatch.setattr(canonical_adapter, "stream_application_turn", turn)
    messages = [{"role": "user", "content": "Try the skill"}]
    model = ("http://127.0.0.1:9/v1", "m", {}, "alice")
    with pytest.raises(Reached):
        if run == "audit":
            await agent_runner.run_audit_arm(messages, *model)
        else:
            deps = SimpleNamespace(test_jobs={"job": {"status": "running", "log": []}})
            await agent_runner.run_test_job(
                "job", "skill", "# Skill", "Try the skill", *model, messages=messages, deps=deps)

    (authority,) = seen
    assert authority.owner_is_current()
    assert authority.grants == ()
    assert authority.inherited
    assert manager.delete_user("alice", "admin")
    assert not authority.owner_is_current()
