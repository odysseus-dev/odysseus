"""First-round Spec decisions on canonical execution entrypoints."""
from dataclasses import replace

import pytest

from backend.agent.route_tools import spec_direct_mode
from src import spec_router
from src.agent_runtime import model_tool_surface
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, run, script


def test_spec_direct_mode_defaults(monkeypatch):
    monkeypatch.delenv('ODYSSEUS_SPEC_DIRECT_MODE', raising=False)
    assert spec_direct_mode() == 'tool_choice_none'
    monkeypatch.setenv('ODYSSEUS_SPEC_DIRECT_MODE', 'unknown')
    assert spec_direct_mode() == 'tool_choice_none'


@pytest.mark.parametrize('entry', ['main', 'wrapped'])
@pytest.mark.parametrize('mode', ['empty_menu', 'tool_choice_none'])
@pytest.mark.parametrize('example', [False, True])
async def test_spec_direct_filters_proposals_before_dispatch(monkeypatch, security_admin, entry, mode, example):
    options = request(security_admin, entry)
    monkeypatch.setattr(model_tool_surface, '_configured_model_tool_surface_raw', lambda *a, **k: 'spec')
    monkeypatch.setenv('ODYSSEUS_SPEC_DIRECT_NOTOOLS', '1')
    monkeypatch.setenv('ODYSSEUS_SPEC_DIRECT_MODE', mode)

    async def rank(text, *args, **kwargs):
        spec_router._LAST_DECISION.set(dict(message=text, choice='answer_directly', answer_directly=.97))
        return set(), True

    monkeypatch.setattr(spec_router, 'spec_route_tools_async', rank)
    markup = '<tool_call>{"name":"read_file","arguments":{"path":"input.txt"}}</tool_call>'
    answer = f'Example: `{markup}`.' if example else 'Answer.'
    requests = script(monkeypatch, [frames(call(), answer=answer + markup)])
    chunks, events = await run(dict(options, thinking_mode='off'), entry)
    assert len(requests) == 1, chunks
    sent = requests[0][0]
    assert sent['tool_choice_none'] == (mode == 'tool_choice_none')
    assert bool(sent['tools']) == (mode == 'tool_choice_none')
    assert sent['thinking_mode'] == 'off'
    assert ''.join(e.get('delta', '') for e in events) == answer
    assert not any(e.get('type') in ('tool_start', 'tool_output') for e in events)


@pytest.mark.parametrize('reason', ['required', 'low_confidence', 'disabled', 'router_error'])
async def test_spec_keeps_ordinary_round_available(monkeypatch, security_admin, reason):
    options = request(security_admin, 'main')
    if reason == 'required':
        options['turn_contract'] = replace(options['turn_contract'], required=frozenset({'read_file'}))
    (security_admin / 'input.txt').write_text('fixture')
    monkeypatch.setattr(model_tool_surface, '_configured_model_tool_surface_raw', lambda *a, **k: 'spec')
    monkeypatch.setenv('ODYSSEUS_SPEC_DIRECT_NOTOOLS', '0' if reason == 'disabled' else '1')

    async def rank(text, *args, **kwargs):
        if reason == 'router_error':
            raise ValueError('fixture router error')
        probability = .5 if reason == 'low_confidence' else .97
        spec_router._LAST_DECISION.set(dict(message=text, choice='answer_directly', answer_directly=probability))
        return set(), True

    async def think(text):
        assert text == options['messages'][-1]['content']
        return {'think': True}

    monkeypatch.setattr(spec_router, 'spec_route_tools_async', rank)
    monkeypatch.setenv('ODYSSEUS_SPEC_THINK_ROUTER', '1')
    monkeypatch.setattr(spec_router, 'route_thinking_async', think)
    requests = script(monkeypatch, [frames(call()), frames(answer='Read.')])
    chunks, events = await run(options)
    assert len(requests) == 2, chunks
    assert [r[0]['thinking_mode'] for r in requests] == ['on', None]
    assert all(r[0]['tools'] and not r[0]['tool_choice_none'] for r in requests)
    assert any(e.get('type') == 'tool_output' and e['operation_succeeded'] for e in events)
