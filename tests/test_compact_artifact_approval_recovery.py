"""Canonical artifact completion relies on observed workspace changes."""

import pytest

from src.agent_tools import TOOL_HANDLERS
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, run, script
from tests.test_canonical_external_context_gate import _offer

BODY = '<html><body>Fixture artifact</body></html>'


@pytest.mark.parametrize('result', [
    pytest.param(None, id='real-write'),
    pytest.param({'success': True}, id='unverified-success'),
    pytest.param({'error': 'disk full', 'exit_code': 1}, id='failed-write'),
    pytest.param({'exit_code': False}, id='boolean-exit-code'),
    pytest.param({'write_noop': True, 'exit_code': 0}, id='unchanged-target'),
])
async def test_required_artifact_needs_a_materialized_write(monkeypatch, security_admin, result):
    target = security_admin / 'result.html'
    target_existed = result is not None and result.get('write_noop')
    if target_existed:
        target.write_text('prior artifact version')
    if result is not None:
        async def substitute(content, context):
            return dict(result)

        monkeypatch.setitem(TOOL_HANDLERS, 'write_file', substitute)

    options = _offer(request(security_admin, 'wrapped'), 'write_file')
    options['messages'] = [{'role': 'user', 'content': 'Create result.html in the workspace.'}]
    options['client_runtime_context']['completion_requirements'] = {
        'required_artifacts': [str(target)],
    }
    write = call('write-artifact', 'write_file', {'path': str(target), 'content': BODY})
    script(monkeypatch, [frames(write), frames(answer='The artifact is ready.')])
    _, events = await run(options, 'wrapped')
    output, = [event for event in events if event.get('type') == 'tool_output']
    decision, = [event['data'] for event in events if event.get('type') == 'completion_decision']
    assert output['execution_attempted'] is True
    assert decision['can_complete'] is (result is None)
    if result is None:
        assert target.read_text() == BODY
    elif target_existed:
        assert target.read_text() == 'prior artifact version'
    else:
        assert not target.exists()
