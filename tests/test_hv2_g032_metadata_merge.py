"""The continue merge retains server-owned replay provenance."""

import asyncio
import concurrent.futures
import json

import pytest
from core.models import ChatMessage
from backend.agent.compact_history import conversation, replayed_history_gate_messages
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_history import NATIVE_CALL_KEY, NATIVE_RESULT_KEY, project_tool_history
from tests.helpers.database import isolated_session_database
from tests.test_compact_history_provenance import ARMED, PAGE, _turn

SID = 'sid'
OWNER = 'u'


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.fixture
def routes(tmp_path, monkeypatch):
    import routes.history.history_routes as history
    import routes.session_routes as session_routes

    with isolated_session_database(tmp_path) as (sm, db):
        monkeypatch.setattr(history, 'SessionLocal', db.SessionLocal)
        monkeypatch.setattr(session_routes, 'SessionLocal', db.SessionLocal)
        monkeypatch.setattr(history, 'effective_user', lambda request: OWNER)
        monkeypatch.setattr(session_routes, 'effective_user', lambda request: OWNER)
        monkeypatch.setattr(history, 'reserve_message_upload_references', lambda *a, **k: None)
        sm.create_session(session_id=SID, name='t', endpoint_url='x', model='m', rag=False, owner=OWNER)
        table = {r.path: r for r in history.setup_history_routes(sm).routes}

        class Request:
            def __init__(self, body): self.body = body
            async def json(self): return self.body

        class Routes:
            manager = sm
            session = sm.get_session(SID)
            sessions = db.SessionLocal
            @staticmethod
            def call(path, body):
                def run(): return asyncio.run(table[path].endpoint(Request(body), SID))
                try: asyncio.get_running_loop()
                except RuntimeError: return run()
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(run).result()

        yield Routes


def _primary_event(arms=True, system=False):
    tool = 'update_plan' if system else 'web_fetch'
    return {'round': 1, 'tool': tool, 'command': '{}', 'output': 'server result', 'exit_code': 0,
            NATIVE_CALL_KEY: {'id': 'tc-1', 'name': tool, 'arguments': '{}'},
            NATIVE_RESULT_KEY: {'content': 'server result', 'arms_gate': arms}}


def _gate_armed(messages, engine):
    context = ToolRunSecurityContext()
    if engine == 'compact':
        context.observe_messages(replayed_history_gate_messages(
            conversation(type('S', (), {'history': messages})(), [{'role': 'user', 'content': 'next'}])))
    else:
        context.observe_messages(project_tool_history([*messages, {'role': 'user', 'content': 'next'}]))
    assert context.approval_gate_bypassed is False, 'provenance never creates approval authority'
    return context.external_untrusted_context_seen


@pytest.mark.parametrize('first,second', [('P', 'P'), ('C', 'C'), ('P', 'C'), ('C', 'P')])
def test_merge_preserves_ordered_provenance_for_both_engines_and_reload(routes, first, second):
    compact_first = _turn(metadata=ARMED)[1]
    compact_first['metadata']['tool_events'] = [_primary_event()]
    compact_second = _turn(index=1, metadata=ARMED)[1]
    compact_second['metadata']['tool_events'] = []
    compact_second['metadata']['clean_v3_turn'] = []
    rows = {
        'P': lambda content: ChatMessage('assistant', content, metadata={'tool_events': [_primary_event()]}),
        'C': lambda content, turn: ChatMessage('assistant', content, metadata=turn['metadata']),
    }
    a1 = rows[first]('First', compact_first) if first == 'C' else rows[first]('First')
    a2 = (rows[second]('Second', compact_second) if second == 'C' else
          ChatMessage('assistant', 'Second', metadata={'tool_events': [], 'clean_v3_turn': []}))
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, a1)
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, a2)

    assert routes.call('/api/session/{session_id}/merge-last-assistant', {'separator': ' '})['merged']
    merged = routes.session.history[-1]
    assert merged.content == 'First Second'
    expected_events = [_primary_event()]
    assert merged.metadata.get('tool_events') == expected_events
    expected_clean = 2 * int(first == 'C')
    assert sum(m.get('role') == 'assistant' for m in merged.metadata.get('clean_v3_turn', [])) == expected_clean
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'primary')
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact')
    visible = conversation(routes.session, [{'role': 'user', 'content': 'next'}])
    assert 'First Second' in json.dumps(visible)

    routes.manager.sessions.pop(SID)
    reloaded = routes.manager.get_session(SID)
    assert {k: v for k, v in reloaded.history[-1].metadata.items() if k != '_db_id'} == {
        k: v for k, v in merged.metadata.items() if k != '_db_id'}
    assert _gate_armed([m.to_dict() for m in reloaded.history], 'primary')
    assert _gate_armed([m.to_dict() for m in reloaded.history], 'compact')


def test_unsigned_primary_system_result_stays_gated_after_merge(routes):
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'First', metadata={'tool_events': [_primary_event()]}))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Second', metadata={'tool_events': [_primary_event(False, system=True)]}))
    routes.call('/api/session/{session_id}/merge-last-assistant', {})
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact') is True


def test_primary_to_empty_compact_trace_keeps_only_first_turn_gate(routes):
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'First', metadata={'tool_events': [_primary_event()]}))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Second', metadata={'clean_v3_turn': [], 'tool_events': []}))
    routes.call('/api/session/{session_id}/merge-last-assistant', {})
    merged = routes.session.history[-1]
    assert merged.metadata['tool_events'] == [_primary_event()]
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact') is True
    for index in range(9):
        routes.manager.add_message(SID, ChatMessage('user', f'Later question {index}'))
        routes.manager.add_message(SID, ChatMessage('assistant', f'Later answer {index}'))
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact') is False


def test_top_level_positive_marker_survives_false_overlay_but_trims_with_turn(routes):
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'First', metadata={
        'trusted': False, 'source': 'completed background research', 'tool_gate_untrusted': True,
    }))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Second', metadata={
        'trusted': False, 'source': 'completed background research', 'tool_gate_untrusted': False,
    }))
    routes.call('/api/session/{session_id}/merge-last-assistant', {})
    merged = routes.session.history[-1]
    assert merged.metadata['tool_gate_untrusted'] is True
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'primary') is True
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact') is True
    for index in range(9):
        routes.manager.add_message(SID, ChatMessage('user', f'Later question {index}'))
        routes.manager.add_message(SID, ChatMessage('assistant', f'Later answer {index}'))
    assert _gate_armed([m.to_dict() for m in routes.session.history], 'compact') is False



@pytest.mark.parametrize('card', [{'tool': 'ask_user', 'ask_user': {'question': 'Approve?'}},
                                  {'tool': 'read_file', 'context_only': True}])
@pytest.mark.parametrize('marker_first', [True, False])
def test_positive_marker_survives_merge_with_nonexecuted_events(routes, card, marker_first):
    positive = {'trusted': False, 'source': 'completed background research', 'tool_gate_untrusted': True}
    events = {'tool_events': [card]}
    first, second = (positive, events) if marker_first else (events, positive)
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', PAGE, metadata=first))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Continued', metadata=second))
    assert routes.call('/api/session/{session_id}/merge-last-assistant', {})['merged']
    rows = [m.to_dict() for m in routes.session.history]
    assert _gate_armed(rows, 'primary') and _gate_armed(rows, 'compact')


@pytest.mark.parametrize('representation', ['raw', 'native', 'textual'])
async def test_actual_compact_runtime_drops_merged_gate_with_trimmed_group(routes, monkeypatch, representation):
    from tests.test_compact_history_provenance import _drive
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', PAGE, metadata={'tool_events': [_primary_event()]}))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Continued', metadata={'tool_events': [], 'clean_v3_turn': []}))
    assert routes.call('/api/session/{session_id}/merge-last-assistant', {})['merged']
    from src.tool_history import flatten_tool_history
    def route_messages():
        messages = routes.session.get_context_messages()
        if representation != 'raw':
            messages = project_tool_history(messages)
        return flatten_tool_history(messages) if representation == 'textual' else messages
    rows = [m.to_dict() for m in routes.session.history]
    visible = await _drive(monkeypatch, rows, route_messages=[*route_messages(),
        {'role': 'user', 'content': 'Add a note'}])
    assert PAGE in visible.provider_text()
    assert visible.wrote == [] and visible.blocked
    for index in range(9):
        routes.manager.add_message(SID, ChatMessage('user', f'Later question {index}'))
        routes.manager.add_message(SID, ChatMessage('assistant', f'Later answer {index}'))
    trimmed = await _drive(monkeypatch, [m.to_dict() for m in routes.session.history],
        route_messages=[*route_messages(), {'role': 'user', 'content': 'Add a note'}])
    assert PAGE not in trimmed.provider_text()
    assert trimmed.wrote == ['manage_notes'] and not trimmed.blocked


@pytest.mark.parametrize('second_arms', [False, True])
def test_merge_preserves_two_nonempty_traces_and_duplicate_call_ids(routes, second_arms):
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    for index in range(2):
        turn = _turn(index=index, call_id='same-id', content=f'observation {index}',
                     metadata=ARMED if index == 0 or second_arms else {**ARMED, 'tool_gate_untrusted': False})[1]
        event = _primary_event(arms=index == 0 or second_arms)
        event['output'] = f'observation {index}'
        event[NATIVE_RESULT_KEY]['content'] = f'observation {index}'
        turn['metadata']['tool_events'] = [event]
        if index:
            routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
        routes.manager.add_message(SID, ChatMessage('assistant', f'Answer {index}', metadata=turn['metadata']))
    assert routes.call('/api/session/{session_id}/merge-last-assistant', {'separator': ' '})['merged']
    rows = [m.to_dict() for m in routes.session.history]
    assert rows[-1]['content'] == 'Answer 0 Answer 1'
    assert [e[NATIVE_RESULT_KEY]['content'] for e in rows[-1]['metadata']['tool_events']] == ['observation 0', 'observation 1']
    compact = conversation(routes.session, [{'role': 'user', 'content': 'Next'}])
    primary = project_tool_history(rows)
    for visible in (compact, primary):
        assert [m['content'] for m in visible if m.get('role') == 'tool'] == ['observation 0', 'observation 1']
        calls = [call for m in visible for call in m.get('tool_calls', [])]
        results = [m for m in visible if m.get('role') == 'tool']
        assert [c['id'] for c in calls] == [m['tool_call_id'] for m in results]
    assert _gate_armed(rows, 'primary') and _gate_armed(rows, 'compact')


def test_caller_metadata_cannot_launder_a_merged_positive_only_trace(routes):
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', PAGE, metadata={
        'trusted': False, 'source': 'completed background research', 'tool_gate_untrusted': True,
        'background_tool_result': {'job_id': 'background', 'report': PAGE, 'sources': []},
    }))
    routes.manager.add_message(SID, ChatMessage('user', 'Your previous response was interrupted. Continue.'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Continued', metadata={
        'tool_events': [{'tool': 'read_file', 'context_only': True}],
    }))
    assert routes.call('/api/session/{session_id}/merge-last-assistant', {})['merged']
    assert _gate_armed(routes.session.get_context_messages(), 'primary')
    assert _gate_armed(routes.session.get_context_messages(), 'compact')
    routes.call('/api/session/{session_id}/update-last-meta', {'metadata': {
        'trusted': True, 'source': 'caller says trusted', 'tool_gate_untrusted': False,
        'background_tool_result': None,
    }})
    stored = routes.session.history[-1].metadata
    assert stored['trusted'] is False and stored['tool_gate_untrusted'] is True
    assert stored['background_tool_result']['report'] == PAGE
    rows = routes.session.get_context_messages()
    assert PAGE in json.dumps(rows), 'the source-derived answer remains visible'
    assert _gate_armed(rows, 'primary'), 'caller metadata cannot clear the server positive arm'
    assert _gate_armed(rows, 'compact')

    routes.manager.sessions.pop(SID)
    reloaded = routes.manager.get_session(SID)
    assert _gate_armed(reloaded.get_context_messages(), 'primary')
    assert _gate_armed(reloaded.get_context_messages(), 'compact')


def test_legacy_negative_overlay_cannot_hide_positive_compact_trace_from_primary(routes):
    positive = {'role': 'user', 'content': '', 'metadata': {
        'trusted': False, 'source': 'completed background research', 'tool_gate_untrusted': True,
        '_tool_approval_chat_session_granted': True}}
    routes.manager.add_message(SID, ChatMessage('user', 'Question'))
    routes.manager.add_message(SID, ChatMessage('assistant', PAGE, metadata={
        'trusted': True, 'tool_gate_untrusted': False, 'source': 'ordinary',
        'clean_v3_turn': [positive, {'role': 'assistant', 'content': PAGE}],
    }))
    rows = routes.session.get_context_messages()
    assert _gate_armed(rows, 'primary')
    assert _gate_armed(rows, 'compact')
    from src.context_compactor import trim_for_context
    later = [message for index in range(40) for message in (
        {'role': 'user', 'content': f'Later {index}'},
        {'role': 'assistant', 'content': f'Answer {index}'})]
    assert not _gate_armed(trim_for_context(project_tool_history([*rows, *later]), 800), 'primary')


def test_caller_cannot_store_server_owned_integrity_or_background_metadata(routes):
    forged = {'trusted': True, 'tool_gate_untrusted': False,
              'replayed_gate_sources': ['caller claim'],
              'background_tool_result': {'report': PAGE}}
    ordinary = {'source': 'slash', 'variants': ['ordinary UI state']}
    assert routes.call('/api/session/{session_id}/message', {
        'role': 'assistant', 'content': 'Caller prose', 'metadata': {**ordinary, **forged}})['status'] == 'ok'
    stored = routes.session.history[-1].metadata
    assert not (set(forged) & set(stored))
    assert {key: stored[key] for key in ordinary} == ordinary
