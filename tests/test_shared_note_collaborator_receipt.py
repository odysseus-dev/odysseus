"""A collaborator's approved edit to a shared note, through authenticated ingress.

Alice owns a note and shares it with Bob for editing. Bob's own agent turn
reads the note, proposes an update, and Bob approves it through the chat
route. The application persists the change, and completion reporting checks
the committed receipt against the store on its own. The receipt keeps the
note's owner (Alice) and is accepted for Bob's run only because Bob can read
that note now; it names the exact revision Bob's write committed.
"""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import httpx

from tests.test_hv2_active_runtime_qualification import (  # noqa: F401
    ROOT, _build_env, _latest_tool_approval, _login, _post_chat_stream, _seed_instance, _text_frames,
    _tool_call_frames, _uvicorn_server, provider,
)

NOTE = "plan0001-shared-with-bob"

_SHARE_SCRIPT = r"""
import sys
from core.database import SessionLocal, Note, NoteShare
with SessionLocal() as db:
    db.add(Note(id=sys.argv[1], owner="alice", title="Plan", content="Pack light"))
    db.add(NoteShare(id="share-bob", note_id=sys.argv[1], shared_with="bob", permission=sys.argv[2]))
    db.commit()
"""


def _share(data_dir, env, permission):
    result = subprocess.run([sys.executable, "-B", "-c", _SHARE_SCRIPT, NOTE, permission],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def _run_bob_turn(data_dir, env, provider, base_url, final):
    responses = [
        _tool_call_frames("view-call", "manage_notes", {"action": "view", "id": NOTE}),
        _tool_call_frames("update-call", "manage_notes",
                          {"action": "update", "id": NOTE, "content": "Pack light\n- [ ] passport"}),
        _text_frames(final),
    ]
    provider.scripts["shared"] = lambda _record: responses.pop(0)
    form = {"session": "s-bob", "mode": "agent"}
    seen = set()
    with httpx.Client(timeout=20.0) as bob:
        _login(bob, base_url, "bob", "BobPassword123!")
        _, events, raw = _post_chat_stream(bob, base_url, {**form, "message": "[case:shared] Add passport to the plan."})
        for _ in range(4):
            card = _latest_tool_approval(data_dir / "app.db", "s-bob")
            if not card or card["approval_id"] in seen:
                break
            seen.add(card["approval_id"])
            assert card["action"]["tool"] == "manage_notes", card
            _, events, raw = _post_chat_stream(bob, base_url, {
                **form, "message": "", "tool_approval_id": card["approval_id"], "tool_approval_decision": "approve"})
    return events, raw


def _saved_answer(data_dir):
    with closing(sqlite3.connect(data_dir / "app.db")) as db:
        [saved] = db.execute("SELECT content FROM chat_messages WHERE session_id='s-bob' AND role='assistant' "
                             "ORDER BY rowid DESC LIMIT 1").fetchone()
        content, owner, updated = db.execute("SELECT content, owner, updated_at FROM notes WHERE id=?",
                                             (NOTE,)).fetchone()
    return saved, content, owner


def test_collaborator_edit_is_reported_as_the_committed_shared_note(tmp_path, provider):
    data_dir = tmp_path / "shared-receipt"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    _share(data_dir, env, "edit")
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        events, raw = _run_bob_turn(data_dir, env, provider, base_url, "Done! I've updated it for you.")

    saved, content, owner = _saved_answer(data_dir)
    assert (content, owner) == ("Pack light\n- [ ] passport", "alice")
    metrics = next(e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics")
    receipts = [json.loads(e["detail"]) for e in metrics["evidence_events"] if e["kind"] == "resource_mutation"]
    assert [(r["family"], r["owner"], r["session_id"], r["operation"], r["record_id"]) for r in receipts] == [
        ("note", "alice", "s-bob", "update", NOTE)], raw[-3000:]
    assert saved == 'Done! The application updated note "Plan".', saved


def test_a_view_share_produces_no_receipt_and_no_change(tmp_path, provider):
    data_dir = tmp_path / "view-receipt"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    _share(data_dir, env, "view")
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        events, raw = _run_bob_turn(data_dir, env, provider, base_url, "Done! I've updated it for you.")

    saved, content, owner = _saved_answer(data_dir)
    assert (content, owner) == ("Pack light", "alice")
    metrics = next((e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics"), {})
    assert not [e for e in metrics.get("evidence_events") or () if e["kind"] == "resource_mutation"], raw[-3000:]
    assert "The application updated note" not in saved, saved


# ---------------------------------------------------------------------------
# Receipt capture around settlement: the receipt names Bob's own commit
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from tests.test_notes_shared_agent_tool_path import EDIT, _bob, _note, db  # noqa: E402,F401


def _capture_receipts(monkeypatch):
    from src.agent_runtime import journal

    action = journal.ActionReceipt("a-1", "c-1", "manage_notes", "{}", tool="manage_notes", execution_id="x")
    action.transition("dispatched", execution_id="x")
    captured = []
    monkeypatch.setattr(journal, "current_action_receipt", lambda: action)
    monkeypatch.setattr(journal, "record_resource_commit", captured.append)
    return captured


def _alice_writes(factory, content):
    from core.database import Note
    from core.note_writes import utcnow_naive

    with factory() as s:
        note = s.get(Note, EDIT)
        note.content = content
        note.updated_at = utcnow_naive()
        s.commit()


async def test_the_receipt_names_the_revision_the_collaborator_committed(db, monkeypatch):
    from src.tools.notes import note_revision

    assert (await _bob({"action": "view", "id": EDIT}))["exit_code"] == 0
    captured = _capture_receipts(monkeypatch)
    result = await _bob({"action": "update", "id": EDIT, "content": "bob was here"})
    assert result["exit_code"] == 0, result
    [commit] = captured
    live = _note(db, EDIT)
    assert (commit.resource, commit.owner, commit.record_id, commit.action) == ("note", "alice", EDIT, "update")
    assert commit.revision == note_revision(live) and live.content == "bob was here"


async def test_a_write_landing_after_the_commit_is_never_recorded_as_the_collaborators(db, monkeypatch):
    from src.tools import notes as notes_tool
    from src.tools.notes import note_revision

    assert (await _bob({"action": "view", "id": EDIT}))["exit_code"] == 0
    captured = _capture_receipts(monkeypatch)
    real = notes_tool.commit_if_unchanged

    def commit_then_alice_writes(*args, **kwargs):
        written = real(*args, **kwargs)
        _alice_writes(db, "alice rewrote it")
        return written

    monkeypatch.setattr(notes_tool, "commit_if_unchanged", commit_then_alice_writes)
    result = await _bob({"action": "update", "id": EDIT, "content": "bob was here"})
    assert result["exit_code"] == 0, result
    live = _note(db, EDIT)
    assert live.content == "alice rewrote it"
    # Alice's later revision must not be attributed to Bob's run: the
    # committed write is no longer the live revision, so no receipt names it.
    assert captured == [], captured
    assert note_revision(live) != ""


# ---------------------------------------------------------------------------
# Completion evidence: a collaborator's receipt counts only while they can
# still read the note, and only for the account that made it
# ---------------------------------------------------------------------------

from dataclasses import replace  # noqa: E402

from tests.test_hv2_resource_acknowledgement import (  # noqa: E402,F401
    PROJECT, SESSION, _commit, _event, stores,
)


def _confirmed_for(requester, commit):
    from backend.agent.evidence import CompletionRequirements, EvidenceLedger

    events = [_event("manage_notes", commit, command='{"action":"update"}')]
    ledger = EvidenceLedger.from_tool_events(events, CompletionRequirements())
    ledger.record_resource_commits(events, owner=requester, session_id=SESSION, project_id=PROJECT,
                                   check_scope=True)
    return ledger.resource_commits


def _share_note_1(permission):
    from src import database

    with database.SessionLocal() as db:
        db.query(database.NoteShare).filter(database.NoteShare.note_id == "note-1").delete()
        if permission:
            db.add(database.NoteShare(id="share-1", note_id="note-1", shared_with="bob", permission=permission))
        db.commit()


@pytest.mark.parametrize("permission,confirmed", [("edit", True), ("view", True), (None, False)])
def test_a_collaborators_receipt_needs_current_access(stores, permission, confirmed):
    _share_note_1(permission)
    commit = replace(_commit(stores, "note", "update"), actor="bob")
    assert bool(_confirmed_for("bob", commit)) is confirmed
    # The owner's own completion never adopts a commit another account made.
    assert _confirmed_for("alice", commit) == ()


def test_a_receipt_claiming_another_owner_is_not_confirmed(stores):
    _share_note_1("edit")
    # Bob's run cannot vouch for a note row by naming a different owner.
    assert _confirmed_for("bob", replace(_commit(stores, "note", "update", owner="carol"), actor="bob")) == ()
    # Without an actor stamp the commit owner must be the requester, as before.
    assert _confirmed_for("bob", _commit(stores, "note", "update")) == ()
    assert _confirmed_for("alice", _commit(stores, "note", "update")) != ()


def test_record_resource_commit_stamps_the_requesting_account(monkeypatch):
    from src.agent_runtime import authority, journal
    from src.agent_runtime.authority import OperationGrant, RequestAuthority

    action = journal.ActionReceipt("a-1", "c-1", "manage_notes", "{}", tool="manage_notes", execution_id="x")
    action.transition("dispatched", execution_id="x")
    monkeypatch.setattr(journal, "current_action_receipt", lambda: action)
    monkeypatch.setattr(authority, "active_request_authority",
                        lambda: RequestAuthority("r", "bob", "s-bob", "", (OperationGrant("manage_notes"),)))
    journal.record_resource_commit(journal.ResourceCommit("note", "alice", "n-1", "r-1", "Plan", "update"))
    stamped = action._resource_commit
    assert (stamped.owner, stamped.actor, stamped.session_id) == ("alice", "bob", "s-bob")
