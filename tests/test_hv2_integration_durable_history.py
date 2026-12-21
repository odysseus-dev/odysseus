"""Real B2 acknowledgments survive B7 projections without rewriting history.

Extends auditor-wave2/probes/test_wave2_ad_overlay.py with deferred application,
raw-row comparison, source references and cache reload. No runtime is enrolled.
"""
import asyncio
import copy
from dataclasses import replace

import pytest

import core.models
from core.models import ChatMessage
import src.context_compactor as compactor
from src.context_projection import ContextProjector, as_source_reference, compute_source_digest
from src.agent_runtime.durability.sources import read_source_reference
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


@pytest.fixture
def synthetic_summary(monkeypatch):
    async def summary(*args, **kwargs):
        return 'Synthetic summary'
    monkeypatch.setattr(compactor, 'llm_call_async', summary)
    monkeypatch.setattr(compactor, 'resolve_endpoint', lambda *a, **k: (None, None, None))
    monkeypatch.setattr(compactor, 'effort_for_call', lambda *a, **k: None)
    monkeypatch.setattr(compactor, 'auto_compact_threshold_percent', lambda: 1)


def _rows(database):
    raw = database.engine.raw_connection()
    try:
        return raw.execute('SELECT id,session_id,role,content,metadata FROM chat_messages ORDER BY id').fetchall()
    finally:
        raw.close()


@pytest.mark.parametrize('mode', ['immediate', 'deferred', 'session-preservation', 'destructive-control'])
def test_compaction_preserves_real_ack_and_raw_source(context, synthetic_summary, monkeypatch, mode):
    manager, database, store, cursor, ticket, authority = context
    for index in range(8):
        manager.add_message('s1', ChatMessage('user' if index % 2 == 0 else 'assistant',
                                            f'Persisted text {index} ' * 100, {}))
    cursor, ack = manager.save_message_durable(
        store, cursor, ticket, ChatMessage('assistant', 'durable answer ' * 50, {}),
        result_key='durable-result')
    raw = database.engine.raw_connection()
    try:
        source = read_source_reference(raw, authority, ack.committed_ref)
    finally:
        raw.close()
    rows_before = _rows(database)
    session = manager.get_session('s1')
    history_before = copy.deepcopy([message.to_dict() for message in session.history])
    monkeypatch.setattr(core.models, 'get_session_manager_instance', lambda: manager)
    safe = mode != 'destructive-control'
    if mode == 'session-preservation':
        session.preserve_raw_history = True
    state = {}
    _, _, compacted = asyncio.run(compactor.maybe_compact(
        session, 'http://invalid.test', 'synthetic', copy.deepcopy(history_before),
        persist=mode != 'deferred', compaction_state=state, context_length=1024,
        nondestructive=mode in {'immediate', 'deferred'}))
    assert compacted is True
    if mode == 'deferred':
        assert state['nondestructive'] is True and state['applied'] is False
        assert _rows(database) == rows_before
        # Application uses the mode carried by the plan, even with its default
        # argument. This is an in-process handoff, not a durable plan format.
        plan = copy.deepcopy(state)
        assert compactor.apply_compaction_state(session, plan) is True
        assert plan['applied'] is True
        assert compactor.apply_compaction_state(session, plan) is False
    if safe:
        assert session.active_projection['nondestructive'] is True
        assert [message.to_dict() for message in session.history] == history_before
        assert _rows(database) == rows_before
    # Reload drops the transient projection. Retained raw source is the safe
    # restart fallback until A supplies durable active_projection persistence.
    manager.sessions.pop('s1', None)
    reloaded = manager.get_session('s1')
    raw = database.engine.raw_connection()
    try:
        assert manager.verify_durable_result(
            raw, ack.committed_ref, 'owner', 's1', ack.payload_digest) is safe
        if safe:
            assert read_source_reference(raw, authority, ack.committed_ref) == source
            assert [message.to_dict() for message in reloaded.history] == history_before
    finally:
        raw.close()


def test_real_b2_reference_drives_b7_manifest_and_invalidates_on_source_change(context):
    manager, database, store, cursor, ticket, authority = context
    _, ack = manager.save_message_durable(
        store, cursor, ticket, ChatMessage('assistant', 'answer', {'source': 'original'}),
        result_key='reference-result')
    raw = database.engine.raw_connection()
    try:
        source = read_source_reference(raw, authority, ack.committed_ref)
        assert as_source_reference(source) == (
            'owner', 's1', ack.committed_ref, None, source.content_digest, 'existing_persisted_row', 1,
            source.session_incarnation, source.message_incarnation)
        manifest = ContextProjector(context_budget=2048).project([source], session_id='s1').manifest
        assert manifest.source_message_ids == [ack.committed_ref]
        assert not manifest.is_stale([source], session_id='s1')
        initial = compute_source_digest([source])
        for change in ({'owner': 'other'}, {'session_id': 'other'}, {'message_id': 'other'},
                       {'revision': 0}, {'content_digest': 'changed'}, {'provenance': 'other'}):
            assert compute_source_digest([replace(source, **change)]) != initial
        raw.execute('UPDATE chat_messages SET metadata=? WHERE id=?',
                    ('{"source":"edited"}', ack.committed_ref))
        changed = read_source_reference(raw, authority, ack.committed_ref)
        assert manifest.is_stale([changed], session_id='s1')
        assert not manager.verify_durable_result(raw, ack.committed_ref, 'owner', 's1', ack.payload_digest)
        raw.rollback()
    finally:
        raw.close()


def test_projection_expires_when_a_message_id_and_body_are_reused(context):
    manager, database, store, cursor, ticket, authority = context
    _, ack = manager.save_message_durable(
        store, cursor, ticket, ChatMessage('assistant', 'same answer', {}), result_key='reused-result')
    with database.engine.raw_connection() as raw:
        original = read_source_reference(raw, authority, ack.committed_ref)
        manifest = ContextProjector(context_budget=2048).project([original], session_id='s1').manifest
        record = raw.execute("""SELECT id,session_id,role,content,metadata,timestamp FROM chat_messages
            WHERE id=?""", (ack.committed_ref,)).fetchone()
        raw.execute("DELETE FROM chat_messages WHERE id=?", (ack.committed_ref,))
        raw.execute("INSERT INTO chat_messages(id,session_id,role,content,metadata,timestamp) VALUES(?,?,?,?,?,?)", record)
        raw.commit()
        replacement = read_source_reference(raw, authority, ack.committed_ref)
        assert replacement.content_digest == original.content_digest
        assert replacement.message_incarnation != original.message_incarnation
        assert manifest.is_stale([replacement], session_id='s1')
