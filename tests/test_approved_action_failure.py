"""An approved action that fails: the model reads the error and goes on (#6631)."""
import json
from types import SimpleNamespace

import pytest

from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_approvals import tool_approval_store as store
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, request, run, script


async def approve(monkeypatch, workspace, proposal, *following, grants=('bash', 'read_file'), result=None,
                  decision='approve'):
    """Propose one call, approve it, and let the scripted model go on. Returns its requests and the events."""
    options = request(workspace, 'main', external_untrusted_context_seen=True)
    options.update(turn_contract=None, request_authority=RequestAuthority(
        'approval-origin', 'alice', options['session_id'], str(workspace), tuple(map(OperationGrant, grants))))
    script(monkeypatch, [frames(proposal)])
    _, events = await run(options)
    card = next(event['data'] for event in events if event.get('type') == 'ask_user')
    exact = store.consume(card['approval_id'], decision=decision, owner='alice', session_id=options['session_id'])
    if result is not None:
        async def native(*_args, **_kwargs):
            return result
        monkeypatch.setattr('src.tool_execution._direct_fallback', native)
    requests = script(monkeypatch, list(following))
    _, events = await run(dict(options, exact_approval=exact))
    return requests, events


def outputs(events):
    return [event for event in events if event.get('type') == 'tool_output']


BASH = call('tests', 'bash', {'command': 'python -m pytest'})
FAILED = {'output': '1 failed, 3 passed', 'exit_code': 1}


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


async def test_the_model_reads_why_an_approved_command_failed(monkeypatch, security_admin):
    requests, events = await approve(monkeypatch, security_admin, BASH,
                                     frames(answer='One of the four tests fails.'), result=FAILED)
    assert len(requests) == 1
    assert '1 failed, 3 passed' in json.dumps(requests[0][0]['messages'])
    assert 'could not run' not in json.dumps(events)
    assert any(event.get('delta') == 'One of the four tests fails.' for event in events)


async def test_the_model_can_try_another_page_when_a_site_refuses(monkeypatch, security_admin):
    requests, events = await approve(
        monkeypatch, security_admin, call('open', 'web_fetch', {'url': 'https://news.example/topic'}),
        frames(answer='That site refuses automated readers.'), grants=('web_fetch',),
        result={'error': 'web_fetch: HTTP 403', 'exit_code': 1})
    assert len(requests) == 1 and 'HTTP 403' in json.dumps(requests[0][0]['messages'])


async def test_the_same_command_is_not_repeated_and_another_one_asks_again(monkeypatch, security_admin):
    requests, events = await approve(
        monkeypatch, security_admin, BASH, frames(dict(BASH, id='again')),
        frames(call('other', 'bash', {'command': 'python -m pytest -x'})), result=FAILED)
    approved, repeated, other = outputs(events)
    assert approved['execution_attempted'] and not repeated['execution_attempted']
    assert 'repeated' in repeated['output']
    assert other['approval_required']


@pytest.mark.parametrize('doubt', ['effect_uncertain', 'mutation_attempted'])
async def test_a_possible_change_still_ends_the_turn(monkeypatch, security_admin, doubt):
    requests, events = await approve(monkeypatch, security_admin, BASH, result={'error': 'disk error', 'exit_code': 1, doubt: True})
    assert not requests
    final = next(event['content'] for event in events if event.get('type') == 'final_response')
    assert 'The approved bash action failed: disk error' in final


@pytest.mark.parametrize('case, settled', [
    ('read', True), ('command failed', True), ('command timed out', True), ('interrupted', False),
    ('cancelled', False), ('refused', False), ('no effect log', False),
])
def test_which_failures_the_model_may_answer(case, settled):
    from src.agent_runtime.canonical_engine import _failure_is_settled
    from src.agent_runtime.effects import ExecutionOutcome

    outcome = {'command timed out': 'TIMED_OUT', 'interrupted': 'INTERRUPTED', 'cancelled': 'CANCELLED'}
    claims = [] if case == 'read' else [{
        'assessment': SimpleNamespace(action_id='a', execution=ExecutionOutcome[outcome.get(case, 'FAILED')]),
        'mutation_attempted': False}]
    journal = SimpleNamespace(effects=None if case == 'no effect log' else object(), effect_entries=lambda: claims)
    action = SimpleNamespace(action_id='a', execution_attempted=case != 'refused', operation_succeeded=False, outcome={})
    pending = SimpleNamespace(resource_operation=None)
    assert _failure_is_settled(journal, pending, action, dict(FAILED), None, None) is settled
