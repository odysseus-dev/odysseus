"""Canonical approval continuation and persisted card behavior."""

import asyncio
import json

import pytest

import src.tool_execution as te
from src.agent_runtime.canonical_adapter import stream_application_turn
from src.tool_approvals import tool_approval_store
from tests.test_canonical_execution_candidate import frames, script
from tests.test_compact_history_provenance import NOTE_ARGS, _drive, _turn

OWNER = 'alice'


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _pending_ids():
    return set(tool_approval_store._pending)


def _cards(run):
    return [event['data'] for event in run.events if event.get('type') == 'ask_user']


def _gated_run(monkeypatch, **kwargs):
    before = _pending_ids()
    run = asyncio.run(_drive(monkeypatch, _turn(), **kwargs))
    return run, _pending_ids() - before


def _resume(monkeypatch, capability, session_id, executed):
    pending = capability.pending

    async def backend(block, **_kwargs):
        executed.append((block.tool_type, json.loads(block.content)))
        return f'{block.tool_type}: ok', {'output': 'saved', 'exit_code': 0}

    async def go():
        source = [{'role': 'user', 'content': pending.continuation_query}]
        return [chunk async for chunk in stream_application_turn(
            'http://unused.test/v1', 'test-model', source, owner=OWNER,
            session_id=session_id, workspace=pending.workspace or None,
            max_tokens=256, max_rounds=3, max_tool_calls=3, context_length=0,
            request_authority=pending.request_authority, exact_approval=capability,
        )]

    with monkeypatch.context() as patch:
        patch.setattr(te, '_execute_tool_block_impl', backend)
        patch.setattr(te, '_owner_is_admin', lambda owner: True)
        script(patch, [frames(answer='Approved action finished.')])
        return asyncio.run(go())


def test_approval_resumes_the_sealed_call_once_through_the_application(monkeypatch):
    run, created = _gated_run(monkeypatch)
    approval_id, = created
    card, = _cards(run)
    assert card['approval_id'] == approval_id
    assert run.backend_calls == []

    for owner, chat in [('mallory', run.session_id), (OWNER, 'another-chat')]:
        assert tool_approval_store.consume(
            approval_id, owner=owner, session_id=chat, decision='approve_task') is None
    capability = tool_approval_store.consume(
        approval_id, owner=OWNER, session_id=run.session_id, decision='approve_task')
    assert capability is not None

    executed = []
    _resume(monkeypatch, capability, run.session_id, executed)
    _resume(monkeypatch, capability, run.session_id, executed)
    assert executed == [('manage_notes', NOTE_ARGS)]
    assert tool_approval_store.consume(
        approval_id, owner=OWNER, session_id=run.session_id, decision='approve_task') is None


def test_a_sealing_failure_preserves_the_refusal(monkeypatch):
    def refuse(**_kwargs):
        raise ValueError('cannot seal this operation')

    monkeypatch.setattr(tool_approval_store, 'create', refuse)
    run, created = _gated_run(monkeypatch)

    assert run.backend_calls == [] and _cards(run) == [] and created == set()
    refused, = run.blocked
    assert refused['blocked'] is True


@pytest.mark.parametrize(('decision', 'resolution'), [
    ('approve', 'approve_task'),
    ('deny', 'deny'),
])
def test_exact_card_resolution_persists_without_a_standing_grant(
    monkeypatch, tmp_path, decision, resolution,
):
    from core.models import ChatMessage
    from routes import chat_routes
    from tests.helpers.database import isolated_session_database

    run, created = _gated_run(monkeypatch)
    approval_id, = created
    card, = _cards(run)
    pending = tool_approval_store.peek(approval_id)
    assert pending.exact_only
    assert [event.get('ask_user') for event in run.recorded_events] == [card]

    with isolated_session_database(tmp_path) as (sessions, db):
        monkeypatch.setattr(chat_routes, 'SessionLocal', db.SessionLocal)
        sessions.create_session(
            session_id=run.session_id, name='test', endpoint_url='x', model='m',
            rag=False, owner=OWNER,
        )
        sessions.add_message(run.session_id, ChatMessage(
            'assistant', card['question'], metadata={'tool_events': run.recorded_events},
        ))
        session = sessions.get_session(run.session_id)
        assert chat_routes._mark_tool_approval_resolved(
            session, approval_id, decision, exact_only=pending.exact_only,
        )
        reloaded = sessions.get_session(run.session_id)
        stored_card = reloaded.history[-1].metadata['tool_events'][0]['ask_user']
        assert stored_card['approval_id'] == approval_id
        assert stored_card['resolved'] == resolution
        assert '_server_grant' not in stored_card
