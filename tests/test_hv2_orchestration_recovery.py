"""Approval orchestration and recovery through authenticated chat ingress.

A scripted loopback provider proposes native or textual tool batches. The
assertions read the provider-visible wire messages, the persisted chat events,
SQLite records and workspace files independently of the model's answer.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

import httpx
import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401 (fixture)
from tests import test_hv2_active_runtime_qualification as hv2
from tests.test_hv2_active_runtime_qualification import (  # noqa: F401
    _all_tool_events, _build_env, _latest_tool_approval, _login, _post_chat_stream, _seed_instance,
    _text_frames, _tool_call_frames, _uvicorn_server, provider,
)

NOTE = {"action": "create", "title": "Groceries", "content": "Milk and bread"}
DOCUMENT = {"title": "Minutes", "content": "Agreed items", "language": "text"}


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's strict authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _batch(calls, *, textual=False):
    if textual:
        return _text_frames("".join(
            "<tool_call>" + json.dumps({"name": name, "arguments": args}) + "</tool_call>"
            for _, name, args in calls))
    delta = {"tool_calls": [
        {"index": index, "id": call_id, "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}}
        for index, (call_id, name, args) in enumerate(calls)]}
    return [{"choices": [{"index": 0, "delta": delta}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}]


def _sequence(*responses):
    """One scripted response per provider request, in order."""
    queue = list(responses)
    return lambda _record: queue.pop(0)


def _outputs(events):
    return [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]


def _rows(database: Path, sql: str):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(sql).fetchall()


def _metrics(events):
    return next(e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics")


def _approve(client, base_url, form, card, decision="approve"):
    return _post_chat_stream(client, base_url, {
        **form, "message": "", "tool_approval_id": card["approval_id"], "tool_approval_decision": decision})


def _display_cards(client, base_url, session, limit=None):
    response = client.get(f"{base_url}/api/history/{session}", params={"limit": limit} if limit else {})
    response.raise_for_status()
    return [event["ask_user"] for message in response.json()["history"]
            for event in message.get("metadata", {}).get("tool_events", []) if event.get("ask_user")]


def _native_exchange(messages, call_ids):
    """The assistant tool-call message carrying exactly *call_ids* and its results."""
    index = next(i for i, message in enumerate(messages)
                 if [call["id"] for call in message.get("tool_calls") or ()] == call_ids)
    return messages[index], messages[index + 1:index + 1 + len(call_ids)]


@pytest.mark.parametrize("activate", [False, True])
def test_empty_read_answer_recovers_once_and_persists_visible_text(tmp_path, provider, activate):
    data = tmp_path / "source-answer"
    env = _build_env(data, activate=activate, canonical_candidate=activate, held_native=activate)
    _seed_instance(data, provider.base_url, env=env)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sample.txt").write_text("basalt")
    provider.scripts["source-answer"] = _sequence(
        _tool_call_frames("source", "read_file", {"path": "sample.txt"}),
        _text_frames(""),
        _text_frames("Basalt."),
    )
    with _uvicorn_server(data, env, provider_ports=(provider.port,)) as (base_url, *_):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            status, events, raw = _post_chat_stream(alice, base_url, {
                "session": "s-alice", "mode": "agent", "workspace": str(workspace),
                "message": "[case:source-answer] Read sample.txt and name the rock.",
            })
    assert status == 200 and "[DONE]" in events, raw
    assert len(provider.requests) == 3
    assert provider.requests[1]["offered"] and not provider.requests[2]["offered"]
    _, [result] = _native_exchange(provider.requests[2]["messages"], ["source"])
    assert result["tool_call_id"] == "source" and "basalt" in result["content"]
    assert _metrics(events)["rounds"] == 3
    assert len(_outputs(events)) == 1
    assert _rows(data / "app.db", "SELECT content FROM chat_messages WHERE session_id='s-alice' "
                 "AND role='assistant' ORDER BY rowid DESC LIMIT 1") == [("Basalt.",)]


@pytest.mark.parametrize("textual", [False, True])
def test_invalid_note_field_requires_correction_before_approval(tmp_path, provider, textual):
    data = tmp_path / "note-fields"
    env = _build_env(data, activate=textual)
    _seed_instance(data, provider.base_url, env=env)
    database = data / "app.db"
    malformed = {"action": "add", "titles": "Private draft", "content": "Body"}
    provider.scripts["note-fields"] = _sequence(
        _batch([("bad", "manage_notes", malformed)], textual=textual),
        _batch([("fixed", "manage_notes", NOTE)], textual=textual),
        _text_frames("Saved."),
    )
    with _uvicorn_server(data, env, provider_ports=(provider.port,)) as (base_url, *_):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent"}
            status, _, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "[case:note-fields] Please take care of it."})
            assert status == 200 and len(provider.requests) == 2, raw
            diagnostic = provider.requests[1]["messages"][-1]["content"]
            assert "field #2" in diagnostic and "title" in diagnostic
            assert "Private draft" not in diagnostic and "titles" not in diagnostic
            card = _latest_tool_approval(database, "s-alice")
            assert json.loads(card["action"]["content"]) == {**NOTE, "action": "add"}
            assert _rows(database, "SELECT COUNT(*) FROM notes") == [(0,)]
            assert _approve(alice, base_url, form, card)[0] == 200
    assert _rows(database, "SELECT title, content FROM notes") == [("Groceries", "Milk and bread")]


@pytest.mark.parametrize("textual", [False, True])
def test_batch_of_exact_operations_is_serialized_one_approval_at_a_time(tmp_path, provider, textual):
    data_dir = tmp_path / "serialized"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    database = data_dir / "app.db"
    calls = [("note-call", "manage_notes", NOTE), ("doc-call", "create_document", DOCUMENT)]
    provider.scripts["pair"] = _sequence(_batch(calls, textual=textual), _text_frames("All set."))
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice, httpx.Client(timeout=20.0) as bob:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _login(bob, base_url, "bob", "BobPassword123!")
            form = {"session": "s-alice", "mode": "agent"}
            status, events, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "[case:pair] Please take care of the two items we discussed."})
            assert status == 200 and "[DONE]" in events, raw
            assert not any(isinstance(e, dict) and e.get("type") == "agent_terminal" for e in events), raw
            pending, deferred = _outputs(events)
            assert pending["tool"] == "manage_notes" and pending["policy"] == "exact_operation_approval"
            assert pending["execution_attempted"] is False
            assert deferred["tool"] == "create_document" and deferred["deferred"] is True
            assert deferred["execution_attempted"] is False
            first = _latest_tool_approval(database, "s-alice")
            # The card binds the normalized operation: "create" is an allowlisted alias of "add".
            assert first["action"]["tool"] == "manage_notes"
            assert json.loads(first["action"]["content"]) == {**NOTE, "action": "add"}
            assert _rows(database, "SELECT COUNT(*) FROM notes") == [(0,)]
            assert _rows(database, "SELECT COUNT(*) FROM documents") == [(0,)]

            for limit in (None, 12):
                assert _display_cards(alice, base_url, "s-alice", limit) == [{**first, "available": True}]

            # Cross-owner, cross-session, Plan and delegated credentials cannot consume it.
            assert _approve(bob, base_url, {**form, "session": "s-bob"}, first)[0] == 409
            assert _approve(alice, base_url, {**form, "session": "s-alice-2"}, first)[0] == 409
            assert _approve(alice, base_url, {**form, "plan_mode": "true"}, first)[0] == 409
            token = alice.post(f"{base_url}/api/tokens", data={"name": "delegate"}).json()["token"]
            with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=20.0) as delegate:
                assert _approve(delegate, base_url, form, first)[0] == 403

            status, events, raw = _approve(alice, base_url, form, first)
            assert status == 200 and "[DONE]" in events, raw
            note_result, doc_card = _outputs(events)
            assert note_result["tool"] == "manage_notes" and note_result["operation_succeeded"] is True
            assert note_result["call_id"] == "note-call" if not textual else note_result["approved"]
            assert doc_card["tool"] == "create_document" and doc_card["policy"] == "exact_operation_approval"
            assert doc_card["execution_attempted"] is False
            # The approval of one operation executed nothing else.
            assert _rows(database, "SELECT title FROM notes") == [("Groceries",)]
            assert _rows(database, "SELECT COUNT(*) FROM documents") == [(0,)]
            assert len(provider.requests) == 1
            second = _latest_tool_approval(database, "s-alice")
            assert second["approval_id"] != first["approval_id"]
            decided, live = _display_cards(alice, base_url, "s-alice", 12)
            assert decided["action"] == first["action"] and decided["resolved"] == "approve_task"
            assert decided["available"] is False
            assert live == {**second, "available": True}
            assert "available" not in second
            assert json.loads(second["action"]["content"]) == DOCUMENT
            assert _approve(alice, base_url, form, first)[0] == 409

            status, events, raw = _approve(alice, base_url, form, second)
            assert status == 200 and "[DONE]" in events, raw
            assert _approve(alice, base_url, form, second)[0] == 409

    [doc_result] = _outputs(events)
    assert doc_result["tool"] == "create_document" and doc_result["operation_succeeded"] is True
    assert _rows(database, "SELECT title FROM notes") == [("Groceries",)]
    assert _rows(database, "SELECT title, version_count FROM documents") == [("Minutes", 1)]
    assert len(provider.requests) == 2
    metrics = _metrics(events)
    assert metrics["completion_decision"]["can_complete"] is True
    receipts = [json.loads(e["detail"]) for e in metrics["evidence_events"] if e["kind"] == "resource_mutation"]
    assert [(r["family"], r["operation"], r["session_id"], r["project_id"]) for r in receipts] == [
        ("note", "create", "s-alice", "proj-alpha"), ("document", "create", "s-alice", "proj-alpha")]
    executed = [e["tool"] for e in _all_tool_events(database, "s-alice") if e.get("execution_attempted")]
    assert executed == ["manage_notes", "create_document"]
    messages = provider.requests[-1]["messages"]
    if textual:
        assert not any(message.get("tool_calls") for message in messages)
        assert any("Server receipt for the ongoing turn" in str(m.get("content")) for m in messages)
    else:
        assistant, results = _native_exchange(messages, ["note-call", "doc-call"])
        assert [json.loads(call["function"]["arguments"]) for call in assistant["tool_calls"]] == [NOTE, DOCUMENT]
        assert [(m["role"], m["tool_call_id"]) for m in results] == [("tool", "note-call"), ("tool", "doc-call")]
        assert "Note created" in results[0]["content"]


def test_batch_mixing_reads_direct_effects_and_pending_operations_keeps_order(tmp_path, provider):
    data_dir = tmp_path / "mixed"
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "source.txt").write_text("source text")
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    database = data_dir / "app.db"
    calls = [
        ("write-first", "write_file", {"path": "first.txt", "content": "one"}),
        ("note-call", "manage_notes", NOTE),
        ("write-later", "write_file", {"path": "later.txt", "content": "two"}),
        ("read-source", "read_file", {"path": "source.txt"}),
    ]
    provider.scripts["mixed"] = _sequence(_batch(calls), _text_frames("Finished."))
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent", "workspace": str(work)}
            _, events, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "[case:mixed] Write the files, keep a grocery note and read the source."})
            outputs = _outputs(events)
            assert [(o["call_id"], o["execution_attempted"]) for o in outputs] == [
                ("write-first", True), ("note-call", False), ("write-later", False), ("read-source", False)], raw
            assert [o.get("deferred") for o in outputs[2:]] == [True, True]
            assert (work / "first.txt").read_text() == "one" and not (work / "later.txt").exists()
            cards = []
            while (card := _latest_tool_approval(database, "s-alice")) and card["approval_id"] not in cards:
                cards.append(card["approval_id"])
                _, events, raw = _approve(alice, base_url, form, card)
                assert len(cards) <= 3, raw

    assert (work / "first.txt").read_text() == "one" and (work / "later.txt").read_text() == "two"
    assert _rows(database, "SELECT title FROM notes") == [("Groceries",)]
    executed = [e["tool"] for e in _all_tool_events(database, "s-alice") if e.get("execution_attempted")]
    assert executed == ["write_file", "manage_notes", "write_file", "read_file"]
    assert len(provider.requests) == 2
    assistant, results = _native_exchange(provider.requests[-1]["messages"],
                                          [call_id for call_id, _, _ in calls])
    assert [m["tool_call_id"] for m in results] == [call_id for call_id, _, _ in calls]
    assert "source text" in results[-1]["content"]


_TTL_RUNNER = hv2._UVICORN_RUNNER.replace(
    "import uvicorn\n",
    "import src.tool_approvals as _approvals\n"
    "_approvals.tool_approval_store._ttl_seconds = int(os.environ['HV2_TEST_APPROVAL_TTL'])\n"
    "import uvicorn\n",
)


@pytest.mark.parametrize("control", ["deny", "disabled", "revoked", "superseded", "expired", "stopped"])
def test_pending_and_deferred_operations_follow_current_decisions(tmp_path, provider, monkeypatch, control):
    from src.agent_runtime.project_authority import revoke_project_member
    from src.agent_runtime.tool_policy_authority import disable_tool_in_db

    data_dir = tmp_path / control
    env = _build_env(data_dir, activate=False)
    if control == "expired":
        env["HV2_TEST_APPROVAL_TTL"] = "4"
        monkeypatch.setattr(hv2, "_UVICORN_RUNNER", _TTL_RUNNER)
    _seed_instance(data_dir, provider.base_url, env=env)
    database = data_dir / "app.db"
    user, password, session = (("carol", "CarolPassword123!", "s-carol") if control == "revoked"
                               else ("alice", "AlicePassword123!", "s-alice"))
    calls = [("note-call", "manage_notes", NOTE), ("doc-call", "create_document", DOCUMENT)]
    provider.scripts["controls"] = _sequence(_batch(calls), _text_frames("Reported."), _text_frames("Reported."))
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as client:
            _login(client, base_url, user, password)
            form = {"session": session, "mode": "agent"}
            _post_chat_stream(client, base_url, {**form, "message": "[case:controls] Please take care of the two items we discussed."})
            first = _latest_tool_approval(database, session)
            assert first["action"]["tool"] == "manage_notes"
            if control == "revoked":
                with closing(sqlite3.connect(database)) as db:
                    revoke_project_member(db, "proj-rev", "carol")
                    db.commit()
                assert _approve(client, base_url, form, first)[0] == 403
            elif control == "superseded":
                provider.scripts["controls"] = _sequence(_text_frames("A new request."))
                status, _, _ = _post_chat_stream(client, base_url, {**form, "message": "[case:controls] Never mind."})
                assert status == 200
                assert _approve(client, base_url, form, first)[0] == 409
            else:
                if control == "disabled":
                    with closing(sqlite3.connect(database)) as db:
                        disable_tool_in_db(db, "create_document", disabled_by="alice")
                        db.commit()
                status, events, raw = _approve(client, base_url, form, first)
                assert status == 200, raw
                assert _rows(database, "SELECT title FROM notes") == [("Groceries",)]
                second = _latest_tool_approval(database, session)
                if control == "disabled":
                    assert second["approval_id"] == first["approval_id"], raw
                    [_, refused] = _outputs(events)
                    assert refused["tool"] == "create_document" and refused["execution_attempted"] is False
                    assert len(provider.requests) == 2
                else:
                    assert second["approval_id"] != first["approval_id"]
                    if control == "expired":
                        time.sleep(4.5)
                        assert _approve(client, base_url, form, second)[0] == 409
                    elif control == "stopped":
                        stopped = client.post(f"{base_url}/api/chat/stop/{session}")
                        assert stopped.status_code == 200
                        provider.scripts["controls"] = _sequence(_text_frames("Another request."))
                        _post_chat_stream(client, base_url, {**form, "message": "[case:controls] Stop that."})
                        assert _approve(client, base_url, form, second)[0] == 409
                    else:
                        status, events, raw = _approve(client, base_url, form, second, "deny")
                        assert status == 200 and any(isinstance(e, dict) and e.get("decision") == "deny"
                                                     for e in events), raw
                        assert _approve(client, base_url, form, second)[0] == 409

            for limit in (None, 12):
                cards = _display_cards(client, base_url, session, limit)
                assert cards and all(card["available"] is False for card in cards)
                if control == "deny":
                    assert cards[-1]["resolved"] == "deny"

    notes = 0 if control in {"revoked", "superseded"} else 1
    assert _rows(database, "SELECT COUNT(*) FROM notes") == [(notes,)]
    assert _rows(database, "SELECT COUNT(*) FROM documents") == [(0,)]
    executed = [e["tool"] for e in _all_tool_events(database, session) if e.get("execution_attempted")]
    assert executed == ["manage_notes"] * notes


def _edit(call_id, old):
    return _tool_call_frames(call_id, "edit_file", {"path": "target.txt", "old_string": old, "new_string": "after"})


@pytest.mark.parametrize("model_next", ["corrected", "identical", "repeatedly_invalid"])
def test_confirmed_no_effect_failure_returns_to_the_model_for_a_new_proposal(tmp_path, provider, model_next):
    data_dir = tmp_path / model_next
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "source.txt").write_text("context")
    (work / "target.txt").write_text("before")
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    database = data_dir / "app.db"
    # The read arms the external-context gate, so every later edit needs approval.
    script = [_tool_call_frames("read-source", "read_file", {"path": "source.txt"}), _edit("bad-edit", "missing")]
    script += {
        "corrected": [_edit("good-edit", "before"), _text_frames("Updated target.txt.")],
        "identical": [_edit("same-edit", "missing"), _text_frames("I could not update target.txt.")],
        "repeatedly_invalid": [_edit("bad-edit-2", "missing again"), _edit("bad-edit-3", "still missing")],
    }[model_next]
    provider.scripts["recover"] = _sequence(*script)
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent", "workspace": str(work)}
            _post_chat_stream(alice, base_url, {**form, "message": "[case:recover] Update target.txt."})
            cards, answers = [], []
            while (card := _latest_tool_approval(database, "s-alice")) and card["approval_id"] not in cards:
                assert json.loads(card["action"]["content"])["path"] == "target.txt"
                cards.append(card["approval_id"])
                status, events, raw = _approve(alice, base_url, form, card)
                assert status == 200 and "[DONE]" in events, raw
                answers.append(events)
            assert _approve(alice, base_url, form, {"approval_id": cards[0]})[0] == 409

    attempted = [json.loads(e["command"])["old_string"] for e in _all_tool_events(database, "s-alice")
                 if e["tool"] == "edit_file" and e.get("execution_attempted")]
    messages = provider.requests[2]["messages"]
    _, [failure] = _native_exchange(messages, ["bad-edit"])
    assert "old_string not found in /workspace/target.txt" in failure["content"]
    if model_next == "corrected":
        assert len(cards) == 2 and attempted == ["missing", "before"]
        assert (work / "target.txt").read_text() == "after"
        assert _metrics(answers[-1])["completion_decision"]["can_complete"] is True
        assert len(provider.requests) == 4
    elif model_next == "identical":
        assert len(cards) == 1 and attempted == ["missing"]
        repeated = [o for o in _outputs(answers[-1]) if o.get("call_id") == "same-edit"]
        assert repeated and repeated[0]["execution_attempted"] is False
        assert "repeated" in repeated[0]["output"]
        assert (work / "target.txt").read_text() == "before"
        assert len(provider.requests) == 4
    else:
        # Two recoveries per logical turn; the third failure ends it truthfully.
        assert len(cards) == 3 and attempted == ["missing", "missing again", "still missing"]
        final = next(e for e in answers[-1] if isinstance(e, dict) and e.get("type") == "final_response")
        assert "The approved edit_file action failed: edit_file: old_string not found" in final["content"]
        assert (work / "target.txt").read_text() == "before"
        assert len(provider.requests) == 4


@pytest.mark.parametrize("case,expected", [
    ("confirmed_no_effect", True),
    ("committed_success", False),
    ("refused_before_dispatch", False),
    ("target_changed", False),
    ("target_unobserved", False),
    ("target_unreadable", False),
    ("no_sealed_targets", False),
    ("producer_mutation_stage", False),
    ("producer_uncertain", False),
    ("interrupted", False),
    ("cancelled", False),
    ("timed_out", False),
    ("claim_mutation_stage", False),
    ("no_effect_claim", False),
])
def test_only_an_attempted_failure_with_unchanged_targets_is_confirmed_no_effect(case, expected):
    from src.agent_runtime.canonical_engine import _confirmed_no_effect
    from src.agent_runtime.effects import EffectAssessment, EffectVerdict, ExecutionOutcome, Impact
    from src.agent_runtime.journal import ActionReceipt

    action = ActionReceipt("run:action:1", "call", "edit_file", "{}")
    if case != "refused_before_dispatch":
        action.execution_id = "dispatch-1"
        action.transition("dispatched", execution_id="dispatch-1")
    output = {"error": "edit_file: old_string not found", "exit_code": 1}
    if case == "committed_success":
        output = {"output": "Edited", "exit_code": 0}
    elif case == "producer_mutation_stage":
        output["mutation_attempted"] = True
    elif case == "producer_uncertain":
        output["effect_uncertain"] = True
    action.finish(output)
    execution = {"interrupted": ExecutionOutcome.INTERRUPTED, "cancelled": ExecutionOutcome.CANCELLED,
                 "timed_out": ExecutionOutcome.TIMED_OUT}.get(case, ExecutionOutcome.FAILED)
    claims = [] if case == "no_effect_claim" else [{
        "assessment": EffectAssessment("effect-1", action.action_id, execution, Impact.POSSIBLE,
                                       EffectVerdict.FAILED, "settled"),
        "mutation_attempted": case == "claim_mutation_stage"}]
    before = {"/workspace/target.txt": "a" * 64}
    after = dict(before)
    if case == "target_changed":
        after = {"/workspace/target.txt": "b" * 64}
    elif case in {"target_unobserved", "target_unreadable"}:
        before = after = {"/workspace/target.txt": {"target_unobserved": "unobserved",
                                                    "target_unreadable": "missing-or-unreadable"}[case]}
    elif case == "no_sealed_targets":
        before = after = None
    assert _confirmed_no_effect(action, output, before, after, claims) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["first_batch", "deferred_after_approval"])
async def test_closing_the_turn_joins_a_running_batched_operation(monkeypatch, security_admin, phase):
    """Closing the stream mid-operation joins the tool task in both dispatch paths."""
    import asyncio
    from contextlib import aclosing

    from routes import chat_routes
    from src import tool_execution
    from src.tool_approvals import tool_approval_store
    from tests.test_canonical_execution_candidate import call, frames, request, script
    from tests.test_canonical_external_context_gate import _offer

    (security_admin / "input.txt").write_text("fixture")
    exited, dispatched = asyncio.Event(), []

    real_implementation = tool_execution._execute_tool_block_impl

    async def handler(content, context):
        return {"output": "fixture result", "exit_code": 0}

    from src.agent_tools import TOOL_HANDLERS
    monkeypatch.setitem(TOOL_HANDLERS, "web_search", handler)
    monkeypatch.setitem(TOOL_HANDLERS, "bash", handler)

    async def implementation(block, *, progress_cb=None, **kwargs):
        dispatched.append(block.tool_type)
        if block.tool_type != "read_file":
            return await real_implementation(block, progress_cb=progress_cb, **kwargs)
        try:
            await progress_cb({"elapsed_s": 1, "tail": "reading"})
            await asyncio.Event().wait()
        finally:
            exited.set()

    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", implementation)
    read = call("read-1", "read_file", {"path": "input.txt"})
    if phase == "first_batch":
        batch = [read]
    else:
        # The search arms the external-context gate: the shell call gets a card
        # and the read after it is deferred until that decision.
        batch = [call("search-1", "web_search", {"query": "fixture"}),
                 call("bash-1", "bash", {"command": "true"}), read]
    options = _offer(request(security_admin, "main", max_tokens=1024, max_tool_calls=4, context_length=4096), "web_search", "bash", "read_file")
    script(monkeypatch, [frames(*batch)])
    if phase == "deferred_after_approval":
        from tests.test_canonical_execution_candidate import run

        _chunks, events = await run(options, "main")
        [card] = [e["data"] for e in events if e.get("type") == "ask_user"]
        assert dispatched == ["web_search"]
        # The resumed request keeps the sealed authority the approval was bound to.
        options = {**options}
        options["exact_approval"] = tool_approval_store.consume(
            card["approval_id"], decision="approve", owner="alice", session_id=options["session_id"])
        script(monkeypatch, [])

    stream = chat_routes._stream_agent_with_execution_bridge(None, **options)
    async with aclosing(stream):
        async with asyncio.timeout(5):
            async for chunk in stream:
                if chunk.startswith("data: {") and json.loads(chunk[6:]).get("type") == "tool_progress":
                    break
            else:
                pytest.fail("The stream ended before the read reported progress")
        assert dispatched[-1] == "read_file" and not exited.is_set()
    assert exited.is_set()
    if phase == "deferred_after_approval":
        assert dispatched == ["web_search", "bash", "read_file"]


@pytest.mark.parametrize("textual", [False, True])
def test_document_field_correction_precedes_exact_approval(tmp_path, provider, textual):
    data = tmp_path / "doc-fields"
    env = _build_env(data, activate=True)
    _seed_instance(data, provider.base_url, env=env)
    database = data / "app.db"
    malformed = {"title": "Private draft", "format_typo": "text", "content": "Body"}
    provider.scripts["doc-fields"] = _sequence(
        _batch([("bad", "create_document", malformed)], textual=textual),
        _batch([("fixed", "create_document", DOCUMENT)], textual=textual),
        _text_frames("Saved."),
    )
    with _uvicorn_server(data, env, provider_ports=(provider.port,)) as (url, *_):
        with httpx.Client(timeout=20) as client:
            _login(client, url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent"}
            status, events, _ = _post_chat_stream(client, url, {
                **form, "message": "[case:doc-fields] Please take care of it."})
            assert status == 200 and len(provider.requests) == 2
            diagnostic = provider.requests[1]["messages"][-1]["content"]
            assert "field #2" in diagnostic and "language" in diagnostic
            assert "Private draft" not in diagnostic and "format_typo" not in diagnostic
            assert sum(isinstance(e, dict) and e.get("type") == "ask_user" for e in events) == 1
            card = _latest_tool_approval(database, "s-alice")
            assert json.loads(card["action"]["content"]) == DOCUMENT
            assert _rows(database, "SELECT COUNT(*) FROM documents") == [(0,)]
            assert _approve(client, url, form, card)[0] == 200
            assert _approve(client, url, form, card)[0] == 409
    assert _rows(database, "SELECT title, language, current_content FROM documents") == [
        ("Minutes", "text", "Agreed items")]
