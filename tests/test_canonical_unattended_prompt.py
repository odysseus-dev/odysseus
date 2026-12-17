"""Clarification is offered only on a native surface that can answer it."""

import pytest

from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, run, script
from tests.test_canonical_external_context_gate import _offer


@pytest.mark.parametrize(('context', 'can_ask'), [
    ({'unattended_mode': True}, False),
    ({'interaction_mode': 'cook'}, False),
    ({'unattended_mode': False}, True),
])
async def test_native_clarification_requires_an_attended_client(
    monkeypatch, security_admin, context, can_ask,
):
    options = _offer(request(security_admin, 'wrapped'), 'ask_user')
    options['client_runtime_context'] = {
        'surface': 'odysseus-native', 'terminal_agent': True, **context,
    }
    prompt = '¿Qué documento prefieres?'
    question = call('fixture-clarification', 'ask_user', {
        'question': prompt,
        'options': [{'label': 'First', 'value': 'first'},
                    {'label': 'Second', 'value': 'second'}],
    })
    requests = script(monkeypatch, [frames(question), frames(answer='No document selected.')])
    _, events = await run(options, 'wrapped')

    names = {schema['function']['name'] for schema in requests[0][0]['tools'] or []}
    assert ('ask_user' in names) is can_ask
    cards = [event for event in events if event.get('type') == 'ask_user']
    assert bool(cards) is can_ask
    if not can_ask:
        refused, = [event for event in events if event.get('type') == 'tool_output']
        assert refused['execution_attempted'] is False
    else:
        card, = cards
        output, = [event for event in events if event.get('type') == 'tool_output']
        assert events.index(output) < events.index(card)
        metrics = next(event['data'] for event in events if event.get('type') == 'metrics')
        stored, = metrics['tool_events']
        assert stored['ask_user'] == output['ask_user'] == card['data']
        assert card['data']['question'] == prompt
