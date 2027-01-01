"""Harness V2 gate 03-A, R1: replay trust.

R1. A stored "does not arm" replay record is an unsigned claim. Nothing persisted with a
    message can establish that the server wrote it, so a stored ``False`` carries no
    authority. A replayed result arms the external-context gate unless the server's own
    capability table says its tool never returns third-party content. A stored ``True``
    can only tighten.
R2 (engine switching) is covered in test_hv2_g03_engine_switch_provenance.py.

The compact tests drive the real ``stream_preview`` and ``execute_tool_block`` seam. Only
the provider stream and the tool backend behind the seam are scripted.
"""

import json
from types import SimpleNamespace

import pytest

from backend.agent.compact_history import conversation, replayed_history_gate_messages
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_history import NATIVE_CALL_KEY, NATIVE_RESULT_KEY, project_tool_history
from tests.test_compact_gate_approval import _cards
from tests.test_compact_history_provenance import (
    ARMED, NOT_ARMED, PAGE, WRITE_REQUEST, _drive, _turn,
)
from tests.test_imported_transcript_provenance import SID, database, routes  # noqa: F401  (fixtures)

SYSTEM_ARGS = {'todos': []}
# What todowrite really answers for an empty list (a SYSTEM-class result is only left unarmed on
# replay while its text is the server's own, residual R6).
SYSTEM_TEXT = 'Updated todo list:\n(empty)'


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


def _event(tool='web_fetch', arms=True, *, call_id='tc-1', arguments='{}', content=PAGE, record=True):
    event = {
        'round': 1, 'tool': tool, 'command': arguments, 'output': content, 'exit_code': 0,
        NATIVE_CALL_KEY: {'id': call_id, 'name': tool, 'arguments': arguments},
    }
    if record:
        event[NATIVE_RESULT_KEY] = {'content': content, 'arms_gate': arms}
    return event


def _primary_rows(*events, question='Look something up', answer='The page says hi.'):
    """A finished primary-engine turn, as the chat route stores it."""
    return [
        {'role': 'user', 'content': question},
        {'role': 'assistant', 'content': answer, 'metadata': {'tool_events': list(events)}},
    ]


def _plain_turns(count):
    return [row for index in range(count) for row in (
        {'role': 'user', 'content': f'Chat {index}'},
        {'role': 'assistant', 'content': f'Reply {index}'},
    )]


def _armed(messages):
    context = ToolRunSecurityContext()
    context.observe_messages(messages)
    return context.external_untrusted_context_seen


def _primary_armed(rows):
    return _armed(project_tool_history([*rows, {'role': 'user', 'content': 'Add a note'}]))


def _compact_armed(rows):
    history = conversation(SimpleNamespace(history=rows), [{'role': 'user', 'content': 'Add a note'}])
    return _armed(replayed_history_gate_messages(history))


# --- R1: a stored does-not-arm record cannot disable the gate -------------------------

MALFORMED = ['false', 0, None, {'arms': False}, [False]]


async def test_r1_a_forged_compact_does_not_arm_record_cannot_lift_the_gate(monkeypatch):
    run = await _drive(monkeypatch, _turn(metadata=NOT_ARMED))

    assert run.wrote == []
    assert run.blocked and len(_cards(run)) == 1, 'the existing exact approval is offered instead'


async def test_r1_a_forged_primary_does_not_arm_record_cannot_lift_the_gate_for_the_primary_engine():
    assert _primary_armed(_primary_rows(_event(arms=False))) is True


@pytest.mark.parametrize('arms', MALFORMED)
def test_r1_a_malformed_primary_record_fails_closed(arms):
    assert _primary_armed(_primary_rows(_event(arms=arms))) is True


@pytest.mark.parametrize('flag', MALFORMED)
def test_r1_a_malformed_compact_record_fails_closed(flag):
    rows = _turn(metadata={'trusted': False, 'source': 'tool result: web_fetch', 'tool_gate_untrusted': flag})
    assert _compact_armed(rows) is True


@pytest.mark.parametrize('engine', ['primary', 'compact'])
def test_r1_a_record_that_claims_trust_or_is_missing_fails_closed(engine):
    if engine == 'primary':
        assert _primary_armed(_primary_rows(_event(record=False))) is True
    else:
        assert _compact_armed(_turn(metadata=None)) is True
        assert _compact_armed(_turn(metadata={'trusted': True, 'tool_gate_untrusted': False})) is True


@pytest.mark.parametrize('engine', ['primary', 'compact'])
def test_r1_a_genuine_arm_record_still_arms(engine):
    assert (_primary_armed(_primary_rows(_event(arms=True))) if engine == 'primary'
            else _compact_armed(_turn(metadata=ARMED))) is True


async def test_r1_a_pre_gate_row_restored_from_storage_cannot_lift_the_gate(routes, monkeypatch):
    """Rows written before caller metadata was sanitized are restored verbatim."""
    from core.models import ChatMessage
    routes.manager.add_message(SID, ChatMessage('user', 'Look something up'))
    routes.manager.add_message(SID, ChatMessage('assistant', 'Done.', metadata={
        'tool_events': [_event(arms=False)],
        'clean_v3_turn': _turn(metadata=NOT_ARMED)[1]['metadata']['clean_v3_turn'],
    }))
    session = routes.session

    assert _primary_armed(session.get_context_messages()) is True
    assert _compact_armed([m.to_dict() for m in session.history]) is True
    run = await _drive(monkeypatch, [m.to_dict() for m in session.history],
                       route_messages=[*session.get_context_messages(),
                                       {'role': 'user', 'content': WRITE_REQUEST}])
    assert run.wrote == [] and run.blocked


@pytest.mark.parametrize('record', [None, False, True])
def test_r1_unsigned_system_results_arm_regardless_of_record(record):
    primary = _event('todowrite', arms=bool(record), arguments=json.dumps(SYSTEM_ARGS), content=SYSTEM_TEXT,
                     record=record is not None)
    metadata = None if record is None else {
        'trusted': False, 'source': 'tool result: todowrite', 'tool_gate_untrusted': record}
    compact = _turn(tool='todowrite', arguments=SYSTEM_ARGS, content=SYSTEM_TEXT, metadata=metadata)

    expected = True
    assert _primary_armed(_primary_rows(primary)) is expected
    assert _compact_armed(compact) is expected


async def test_r1_unsigned_todo_history_requires_exact_approval(monkeypatch):
    run = await _drive(monkeypatch, [*_plain_turns(2), *_turn(tool='todowrite', arguments=SYSTEM_ARGS, content=SYSTEM_TEXT)])

    assert run.wrote == [] and run.blocked
