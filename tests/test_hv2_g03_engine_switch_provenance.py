"""Harness V2 gate 03-A, R2: engine switching keeps provenance.

The compact engine replays only its own ``clean_v3_turn`` trace. A primary-engine turn
stores ``tool_events`` instead, so switching engine dropped the gate. The turn must arm
the gate while it is part of the model-visible window, and not after trimming. The
reverse switch is pinned too.

The compact cases use the application stream and the real tool dispatcher.
The model provider and backend results are scripted.
"""

import json
from types import SimpleNamespace

import pytest

from backend.agent.compact_history import conversation, replayed_history_gate_messages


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
from src.tool_approvals import tool_approval_store
from tests.test_compact_history_provenance import (
    ARMED, FETCH_ARGS, NOTE_ARGS, PAGE, _drive, _tool_round, _turn,
)
from tests.hv2_system_results import CALLS, result_for
from tests.test_compact_gate_approval import _cards
from tests.test_hv2_g03_replay_provenance import (
    SYSTEM_ARGS, SYSTEM_TEXT, _compact_armed, _event, _plain_turns, _primary_armed, _primary_rows,
)


# --- R2: engine switching keeps provenance ---------------------------------------------


async def test_r2_a_primary_untrusted_turn_gates_the_next_compact_write(monkeypatch):
    run = await _drive(monkeypatch, _primary_rows(_event(arms=True)))

    assert run.wrote == []
    assert run.blocked and len(_cards(run)) == 1


async def test_r2_the_primary_to_compact_card_is_the_exact_server_owned_approval(monkeypatch):
    run = await _drive(monkeypatch, _primary_rows(_event(arms=True)))

    card = _cards(run)[0]
    pending = tool_approval_store.peek(card['approval_id'])
    assert (pending.tool_name, json.loads(pending.content)) == ('manage_notes', NOTE_ARGS)
    assert pending.owner == 'alice' and pending.session_id == run.session_id
    assert run.wrote == [], 'nothing ran before the approval'


async def test_r2_a_forged_primary_record_cannot_open_the_compact_engine(monkeypatch):
    run = await _drive(monkeypatch, _primary_rows(_event(arms=False)))

    assert run.wrote == [] and run.blocked


async def test_r2_an_unsigned_primary_system_turn_gates_the_compact_engine(monkeypatch):
    rows = _primary_rows(_event('todowrite', arms=False, arguments=json.dumps(SYSTEM_ARGS), content=SYSTEM_TEXT))

    run = await _drive(monkeypatch, rows)

    assert run.wrote == [] and run.blocked


async def test_r2_an_observation_trimmed_out_of_the_window_creates_no_taint(monkeypatch):
    rows = [*_primary_rows(_event(arms=True)), *_plain_turns(9)]

    assert _compact_armed(rows) is False
    run = await _drive(monkeypatch, rows)

    assert run.wrote == ['manage_notes'] and not run.blocked


async def test_r2_the_same_turn_still_gates_while_it_is_inside_the_window(monkeypatch):
    rows = [*_primary_rows(_event(arms=True)), *_plain_turns(3)]

    assert _compact_armed(rows) is True
    run = await _drive(monkeypatch, rows)

    assert run.wrote == [] and run.blocked


def test_r2_model_visible_history_is_unchanged_by_the_provenance_carrier():
    with_events = _primary_rows(_event(arms=True))
    without_events = [with_events[0], {k: v for k, v in with_events[1].items() if k != 'metadata'}]
    ask = [{'role': 'user', 'content': 'Add a note'}]

    def visible(rows):
        return [{k: v for k, v in m.items() if k != 'metadata'}
                for m in conversation(SimpleNamespace(history=rows), ask)]

    assert visible(with_events) == visible(without_events)
    assert PAGE not in json.dumps(visible(with_events)), 'the raw observation is still not replayed'


async def test_r2_replayed_primary_history_executes_no_tool(monkeypatch):
    run = await _drive(monkeypatch, _primary_rows(_event(arms=True)),
                       rounds=[])

    assert run.executed == []
    assert 'tool_calls' not in json.dumps(run.requests)


async def test_r2_a_compact_turn_is_not_counted_twice(monkeypatch):
    """A compact row stores both traces; only its own clean_v3_turn replays."""
    rows = _turn(metadata=ARMED)
    rows[1]['metadata']['tool_events'] = [_event(arms=True)]

    sources = [m['metadata']['source'] for m in replayed_history_gate_messages(
        conversation(SimpleNamespace(history=rows), [{'role': 'user', 'content': 'x'}]))]
    assert sources == ['tool result: web_fetch']


# --- compact to primary -------------------------------------------------------------------


async def _compact_written_row(monkeypatch, tool, arguments, backend=None, user_text="Fetch the page."):
    """The assistant row the compact engine stores after a real turn that used *tool*."""
    run = await _drive(monkeypatch, [], user_text=user_text, tools=(tool,),
                       rounds=[_tool_round(tool, arguments, 'call-1')], backend=backend)
    metrics = next(e['data'] for e in run.events if e.get('type') == 'metrics')
    return _primary_rows(question='Fetch the page.')[0], {
        'role': 'assistant', 'content': 'Done.',
        'metadata': {'tool_events': metrics['tool_events']}}


async def test_compact_to_primary_keeps_the_gate_for_an_untrusted_result(monkeypatch):
    rows = await _compact_written_row(monkeypatch, 'web_fetch', FETCH_ARGS)

    assert rows[1]['metadata']['tool_events'], 'the compact engine stored its own tool events'
    assert _primary_armed(list(rows)) is True


async def test_compact_to_primary_arms_unsigned_system_tool_turn(monkeypatch):
    # Use a tool actually supported by the compact inventory; a refused call
    # produces no observation and cannot test replay of a SYSTEM live result.
    rows = await _compact_written_row(
        monkeypatch, 'create_document', CALLS['create_document'],
        backend=lambda block: ('create_document', result_for('create_document')),
        user_text='Create a document titled Meeting notes with Agenda and decisions.')
    assert len(rows[1]['metadata']['tool_events']) == 1
    assert _primary_armed(list(rows)) is True
