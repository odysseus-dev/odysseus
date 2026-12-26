"""Deferred compaction keeps its chosen mode (audit B7 finding 3).

A plan returned by ``maybe_compact(persist=False)`` is applied later by a
different caller. The chosen mode is part of the plan, so a non-destructive
request can never become a destructive ``replace_messages`` call, while the
legacy default stays destructive and is reached only when requested.
"""
import copy
import json
from types import SimpleNamespace
import uuid

import pytest

import core.database as cdb
import core.models
from core.models import ChatMessage
from tests.helpers.sqlite_db import make_temp_sqlite

import src.context_compactor as cc

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)


def history(count=8):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Synthetic text {i} " * 100}
            for i in range(count)]


@pytest.fixture
def stubbed(monkeypatch):
    async def fake_summary(*args, **kwargs):
        return "Synthetic summary"
    monkeypatch.setattr(cc, "llm_call_async", fake_summary)
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "auto_compact_threshold_percent", lambda: 1)


class RecordingManager:
    """Inert manager that records whether history replacement was requested."""

    def __init__(self, session):
        self.sessions = {session.id: session}
        self.replaced = []

    def replace_messages(self, session_id, messages):
        self.replaced.append((session_id, list(messages)))
        return True


async def plan(session, source, *, persist, nondestructive, state):
    return await cc.maybe_compact(
        session, "http://invalid.test", "synthetic", source, persist=persist,
        compaction_state=state, context_length=1024, nondestructive=nondestructive)


@pytest.mark.parametrize("raw_preserved_attribute", [None, False, True])
@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("nondestructive", [False, True])
async def test_mode_timing_and_session_attribute_matrix(monkeypatch, stubbed, nondestructive, persist,
                                                       raw_preserved_attribute):
    source = history()
    attributes = {} if raw_preserved_attribute is None else {"preserve_raw_history": raw_preserved_attribute}
    session = SimpleNamespace(id="matrix", history=copy.deepcopy(source), **attributes)
    manager = RecordingManager(session)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: manager)
    state = {}

    _, _, compacted = await plan(session, source, persist=persist, nondestructive=nondestructive, state=state)
    assert compacted is True
    assert state["nondestructive"] is nondestructive, "the plan must carry its mode however it is applied"
    assert state["applied"] is persist

    if not persist:
        assert manager.replaced == [] and session.history == source, "planning never touches history"
        assert cc.apply_compaction_state(session, state) is True
        assert state["applied"] is True
    # After application (immediately or deferred) the effect depends only on the mode.
    raw_is_preserved = nondestructive or raw_preserved_attribute is True
    assert (manager.replaced == []) is raw_is_preserved
    assert (session.history == source) is raw_is_preserved
    assert hasattr(session, "active_projection") is raw_is_preserved
    if raw_is_preserved:
        projection = session.active_projection
        assert projection["nondestructive"] is True and projection["untrusted"] is True
        assert len(projection["projected_history"]) < len(source)
    else:
        assert len(manager.replaced) == 1 and len(session.history) < len(source)


async def test_explicit_apply_mode_can_only_tighten_a_plan(monkeypatch, stubbed):
    source = history()
    session = SimpleNamespace(id="tighten", history=copy.deepcopy(source))
    manager = RecordingManager(session)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: manager)
    state = {}
    await plan(session, source, persist=False, nondestructive=False, state=state)
    assert state["nondestructive"] is False
    assert cc.apply_compaction_state(session, state, nondestructive=True) is True  # caller may demand safety
    assert manager.replaced == [] and session.history == source
    # The reverse is impossible: a non-destructive plan cannot be loosened by the caller.
    other = SimpleNamespace(id="loosen", history=copy.deepcopy(source))
    other_manager = RecordingManager(other)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: other_manager)
    safe_state = {}
    await plan(other, source, persist=False, nondestructive=True, state=safe_state)
    assert cc.apply_compaction_state(other, safe_state, nondestructive=False) is True
    assert other_manager.replaced == [] and other.history == source


async def test_plan_survives_a_persistence_round_trip(monkeypatch, stubbed):
    """A plan stored and reloaded as JSON (a restart boundary) keeps its mode."""
    source = history()
    session = SimpleNamespace(id="roundtrip", history=copy.deepcopy(source))
    state = {}
    await plan(session, source, persist=False, nondestructive=True, state=state)
    restored = json.loads(json.dumps({k: v for k, v in state.items() if k != "planned_state"}))
    manager = RecordingManager(session)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: manager)
    assert restored["nondestructive"] is True
    assert cc.apply_compaction_state(session, restored) is True
    assert manager.replaced == [] and session.history == source


async def test_session_resolution_wrapper_keeps_the_mode(monkeypatch, stubbed):
    source = history()
    session = SimpleNamespace(id="wrapper", history=copy.deepcopy(source))
    manager = RecordingManager(session)
    manager.get_session = lambda session_id: session
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: manager)
    state = {}
    await plan(session, source, persist=False, nondestructive=True, state=state)
    assert cc.apply_compaction_state_for_session("wrapper", state) is True
    assert manager.replaced == [] and session.history == source


async def test_default_call_remains_the_legacy_destructive_path(monkeypatch, stubbed):
    source = history()
    session = SimpleNamespace(id="legacy", history=copy.deepcopy(source))
    manager = RecordingManager(session)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: manager)
    state = {}
    await cc.maybe_compact(session, "http://invalid.test", "synthetic", source, persist=False,
                           compaction_state=state, context_length=1024)
    assert state["nondestructive"] is False
    assert cc.apply_compaction_state(session, state) is True
    assert len(manager.replaced) == 1, "legacy callers keep their destructive behavior"


# ---------------------------------------------------------------- real isolated database


@pytest.fixture
def real_manager(monkeypatch):
    import core.session_manager as sm
    monkeypatch.setattr(sm, "SessionLocal", _TS)
    manager = sm.SessionManager.__new__(sm.SessionManager)
    manager.sessions = {}
    manager.upload_handler = None
    return manager


def persisted_rows(session_id):
    db = _TS()
    try:
        return [(r.id, r.role, r.content) for r in
                db.query(cdb.ChatMessage).filter(cdb.ChatMessage.session_id == session_id)
                .order_by(cdb.ChatMessage.timestamp, cdb.ChatMessage.id).all()]
    finally:
        db.close()


def seed_session(count=8):
    session_id = "real-" + uuid.uuid4().hex[:8]
    db = _TS()
    try:
        db.add(cdb.Session(id=session_id, owner="alice", name="chat", model="m",
                           endpoint_url="http://invalid.test", archived=False, message_count=count))
        for i in range(count):
            db.add(cdb.ChatMessage(id=f"{session_id}-m{i}", session_id=session_id,
                                   role="user" if i % 2 == 0 else "assistant",
                                   content=f"Persisted text {i} " * 100))
        db.commit()
    finally:
        db.close()
    return session_id


@pytest.mark.parametrize("nondestructive", [True, False])
async def test_real_database_deferred_application_and_restart(monkeypatch, stubbed, real_manager, nondestructive):
    import core.session_manager as sm
    session_id = seed_session()
    rows_before = persisted_rows(session_id)
    session = real_manager.get_session(session_id)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: real_manager)
    prompt = [m.to_dict() if hasattr(m, "to_dict") else m for m in session.history]
    state = {}
    await plan(session, prompt, persist=False, nondestructive=nondestructive, state=state)
    assert persisted_rows(session_id) == rows_before, "planning must not touch the database"

    assert cc.apply_compaction_state(session, state) is True

    rows_after = persisted_rows(session_id)
    restarted = sm.SessionManager.__new__(sm.SessionManager)  # a process restart: nothing in memory
    restarted.sessions, restarted.upload_handler = {}, None
    reloaded = restarted.get_session(session_id)
    if nondestructive:
        assert rows_after == rows_before, "source rows are untouched in the real database"
        assert len(session.history) == len(rows_before)
        assert [m.content for m in reloaded.history] == [r[2] for r in rows_before]
        assert session.active_projection["nondestructive"] is True
        # The projection is in-memory only: durable projections need Agent A's shared SQL
        # (integration requirement), so a restart falls back to the intact raw history.
        assert not hasattr(reloaded, "active_projection")
    else:
        assert rows_after != rows_before and len(rows_after) < len(rows_before)
        assert len(reloaded.history) == len(rows_after)


async def test_deferred_nondestructive_plan_preserves_source_message_ids_after_restart(
    monkeypatch, stubbed, real_manager
):
    import core.session_manager as sm

    session_id = seed_session()
    original_rows = persisted_rows(session_id)
    original_ids = [row[0] for row in original_rows]
    session = real_manager.get_session(session_id)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: real_manager)
    prompt = [message.to_dict() if hasattr(message, "to_dict") else message for message in session.history]
    state = {}
    await plan(session, prompt, persist=False, nondestructive=True, state=state)

    deferred = json.loads(json.dumps({key: value for key, value in state.items() if key != "planned_state"}))
    assert deferred["nondestructive"] is True
    assert cc.apply_compaction_state(session, deferred) is True
    assert [row[0] for row in persisted_rows(session_id)] == original_ids

    restarted = sm.SessionManager.__new__(sm.SessionManager)
    restarted.sessions, restarted.upload_handler = {}, None
    reloaded = restarted.get_session(session_id)
    assert [row[0] for row in persisted_rows(session_id)] == original_ids
    assert [message.metadata["_db_id"] for message in reloaded.history] == original_ids


async def test_restart_before_deferred_application_cannot_downgrade_nondestructive_mode(
    monkeypatch, stubbed, real_manager
):
    import core.session_manager as sm

    session_id = seed_session()
    original_rows = persisted_rows(session_id)
    session = real_manager.get_session(session_id)
    prompt = [message.to_dict() for message in session.history]
    state = {}
    await plan(session, prompt, persist=False, nondestructive=True, state=state)
    restored = json.loads(json.dumps({key: value for key, value in state.items() if key != "planned_state"}))
    restarted = sm.SessionManager.__new__(sm.SessionManager)
    restarted.sessions, restarted.upload_handler = {}, None
    reloaded = restarted.get_session(session_id)
    monkeypatch.setattr(core.models, "get_session_manager_instance", lambda: restarted)

    def refuse_replacement(*args, **kwargs):
        pytest.fail("nondestructive deferred application must never replace raw history")

    monkeypatch.setattr(restarted, "replace_messages", refuse_replacement)
    assert cc.apply_compaction_state(reloaded, restored, nondestructive=False) is True
    assert reloaded.active_projection["nondestructive"] is True
    assert persisted_rows(session_id) == original_rows
    assert [message.metadata["_db_id"] for message in reloaded.history] == [row[0] for row in original_rows]
    # A second restart reconstructs the original sources, because projections are derived.
    again = sm.SessionManager.__new__(sm.SessionManager)
    again.sessions, again.upload_handler = {}, None
    assert [message.metadata["_db_id"] for message in again.get_session(session_id).history] == [
        row[0] for row in original_rows
    ]
    assert persisted_rows(session_id) == original_rows
