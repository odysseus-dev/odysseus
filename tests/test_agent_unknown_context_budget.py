"""Canonical context shaping distinguishes unknown and small proven windows."""

import json

import pytest

from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import frames, request, run, script

MARKER = 'NIGHTJAR-7'
CONTEXT = ''.join(
    f'## Project-{n}\nOwner: team {n}. Status: active. Notes: routine maintenance '
    'and quarterly review scheduled for every workstream in this registry.\n\n'
    for n in range(60)
) + f'## Project-Alpha\nAlias: {MARKER}\n'


@pytest.mark.parametrize(('context_window', 'retained'), [(0, True), (2048, False)])
async def test_context_projection_respects_proven_window(monkeypatch, security_admin, context_window, retained):
    requests = script(monkeypatch, [frames(answer='Registry reviewed.')])
    options = request(
        security_admin, 'main', max_tokens=256, context_length=context_window,
        messages=[
            {'role': 'user', 'content': 'Keep this registry for later.\n\n' + CONTEXT},
            {'role': 'assistant', 'content': 'Saved.'},
            {'role': 'user', 'content': 'What is the alias of Project-Alpha?'},
        ],
    )
    await run(options)
    provider_request, = requests
    text = json.dumps(provider_request[0]['messages'])
    assert (MARKER in text) is retained
    assert 'What is the alias of Project-Alpha?' in text
