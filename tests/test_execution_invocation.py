"""Invocation binding consumes existing authority, journal and stream contracts."""
import asyncio
from contextlib import aclosing
import json

import pytest

from src.agent_runtime.authority import (
    active_request_authority, create_request_authority, with_request_authority,
)
from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.invocation import (
    INVOCATION_CONTRACT_VERSION, ExecutionInvocation, InvocationBudget,
    bind_invocation, current_invocation,
)
from src.agent_runtime.journal import ActionJournal, current_journal
from tests.approval_security_helpers import security_admin


DONE = 'data: [DONE]\n\n'


def test_identity_domains_and_parent_reference_have_explicit_types():
    from typing import get_type_hints
    from src.agent_runtime.identity import (
        LogicalExecutionId, ExecutionAttemptId, JournalInvocationId,
        ActionDispatchId, DetachedUIRunId, ScheduledOccurrenceId,
    )
    from src.agent_runtime.journal import ActionReceipt

    domains = (LogicalExecutionId, ExecutionAttemptId, JournalInvocationId,
               ActionDispatchId, DetachedUIRunId, ScheduledOccurrenceId)
    assert len(set(domains)) == 6
    assert all(domain.__supertype__ is str for domain in domains)
    assert get_type_hints(ExecutionInvocation.journal_invocation_id.fget)['return'] is JournalInvocationId
    assert get_type_hints(ExecutionInvocation.parent_journal_invocation_id.fget)['return'] == JournalInvocationId | None
    assert get_type_hints(ActionReceipt.dispatch_id.fget)['return'] == ActionDispatchId | None
    invocation = ExecutionInvocation(journal=ActionJournal(), authority=None)
    assert not hasattr(invocation, 'execution_id')
    assert not hasattr(invocation, 'parent_execution_id')
    assert not hasattr(invocation, 'logical_execution_id')
    assert not hasattr(invocation, 'attempt_id')
    assert INVOCATION_CONTRACT_VERSION == '1.0'


@pytest.mark.parametrize('parent', [None, ''])
def test_parent_identity_projection_preserves_absence_and_empty_value(parent):
    invocation = ExecutionInvocation(journal=ActionJournal(parent_run_id=parent), authority=None)
    assert invocation.parent_journal_invocation_id == parent


@pytest.mark.asyncio
async def test_dispatch_identity_projects_actual_legacy_dispatch_without_new_wire_field():
    from src.agent_runtime.journal import bind_journal, execute_action
    from src.tool_types import ToolBlock
    from tests.runtime_evidence_helpers import authoritative_executor

    journal = ActionJournal()
    block = ToolBlock('read_file', 'input.txt')
    action = journal.propose(block)
    original_keys = set(action.to_dict())
    assert action.dispatch_id is None

    @authoritative_executor
    async def backend(block):
        assert action.dispatch_id == action.execution_id
        return 'read_file', {'exit_code': 0, 'output': 'fixture'}

    with bind_journal(journal):
        await execute_action(backend, action, block)
    assert action.dispatch_id == action.action_id + ':execution:1'
    assert action.dispatch_id != journal.run_id
    assert action.to_dict()['execution_id'] == action.dispatch_id
    assert set(action.to_dict()) == original_keys
    assert 'dispatch_id' not in action.to_dict()
    assert action.outcome['authoritative'] is True


def event(payload):
    return 'data: ' + json.dumps(payload) + '\n\n'


@pytest.mark.asyncio
async def test_gate_consumes_effective_authority_and_preserves_legacy_events(security_admin):
    seen = {}
    authority = create_request_authority(
        'Read input.txt', owner='alice', session_id='invocation',
        workspace=str(security_admin))

    @with_request_authority
    @with_completion_gate
    async def stream(messages, endpoint_url, model, owner, session_id, workspace,
                     request_authority, disabled_tools, max_tokens=0,
                     max_rounds=None, max_tool_calls=0, context_length=0):
        invocation = current_invocation()
        seen['invocation'] = invocation
        assert invocation.journal is current_journal()
        assert invocation.authority is active_request_authority() is request_authority
        assert 'bash' in invocation.authority.denied
        yield event({'type': 'tool_start', 'tool': 'read_file'})
        yield event({'delta': 'A safe explanation.'})
        yield event({'type': 'metrics', 'data': {'custom': 'preserved'}})
        yield DONE

    chunks = [chunk async for chunk in stream(
        [], 'http://fixture/v1', 'odysseus-fixture', 'alice', 'invocation',
        str(security_admin), authority, {'bash'})]
    invocation = seen['invocation']
    assert invocation.owner == 'alice' and invocation.session_id == 'invocation'
    assert invocation.journal_invocation_id == invocation.journal.run_id
    assert invocation.parent_journal_invocation_id is None
    assert invocation.endpoint_url == 'http://fixture/v1'
    assert invocation.model == 'odysseus-fixture'
    assert invocation.schema_profile == 'odysseus_compact'
    assert invocation.budget == InvocationBudget(
        max_tokens=0, max_rounds=None, max_tool_calls=0, context_length=0)
    frames = [json.loads(chunk[6:]) for chunk in chunks if chunk != DONE]
    assert [frame.get('type', 'delta') for frame in frames] == [
        'tool_start', 'completion_decision', 'delta', 'metrics']
    assert frames[0] == {'type': 'tool_start', 'tool': 'read_file'}
    assert frames[2] == {'delta': 'A safe explanation.'}
    assert frames[3]['data']['custom'] == 'preserved'
    assert frames[3]['data']['run_id'] == invocation.journal_invocation_id
    assert frames[3]['data']['parent_run_id'] is None
    assert chunks[-1] == DONE and chunks.count(DONE) == 1
    assert current_invocation() is current_journal() is active_request_authority() is None


@pytest.mark.asyncio
async def test_gate_only_helper_keeps_authority_absent():
    @with_completion_gate
    async def stream(messages):
        invocation = current_invocation()
        assert invocation.authority is None
        assert invocation.owner is invocation.session_id is None
        assert invocation.budget == InvocationBudget()
        assert invocation.endpoint_url is invocation.model is None
        assert active_request_authority() is None
        yield DONE

    assert [chunk async for chunk in stream([])][-1] == DONE
    assert current_invocation() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('exit_kind', [
    'normal', 'exception', 'cancel', 'close', 'awaiting_user', 'exhausted', 'error',
])
async def test_nested_invocation_restores_parent_after_cleanup(exit_kind):
    parent = ExecutionInvocation(journal=ActionJournal(), authority=None)
    seen = {}

    @with_completion_gate
    async def child(messages):
        seen['body'] = current_invocation()
        try:
            if exit_kind == 'exception':
                raise ValueError('child failure')
            if exit_kind == 'cancel':
                raise asyncio.CancelledError()
            if exit_kind == 'close':
                yield event({'type': 'tool_start', 'tool': 'read_file'})
                await asyncio.Event().wait()
            if exit_kind in {'awaiting_user', 'exhausted'}:
                yield event({'type': 'completion_decision', 'data': {'status': exit_kind}})
            if exit_kind == 'error':
                yield 'event: error\ndata: {"status": 504}\n\n'
            yield event({'type': 'metrics', 'data': {}})
            yield DONE
        finally:
            seen['cleanup'] = current_invocation()
            assert current_journal() is seen['body'].journal

    chunks = []
    with bind_invocation(parent):
        async with asyncio.timeout(5):
            try:
                async with aclosing(child([])) as stream:
                    if exit_kind == 'close':
                        chunks.append(await anext(stream))
                    else:
                        chunks = [chunk async for chunk in stream]
            except ValueError:
                assert exit_kind == 'exception'
            except asyncio.CancelledError:
                assert exit_kind == 'cancel'
        assert current_invocation() is parent
        assert current_journal() is parent.journal
    assert seen['body'] is seen['cleanup']
    assert seen['body'] is not parent
    assert seen['body'].parent_journal_invocation_id == parent.journal_invocation_id
    assert seen['body'].journal_invocation_id != parent.journal_invocation_id
    if exit_kind in {'cancel', 'close', 'exception', 'error'}:
        assert DONE not in chunks
    assert current_invocation() is current_journal() is None


@pytest.mark.asyncio
async def test_explicit_parent_preserves_existing_effect_handoff():
    from src.agent_runtime.completion import bind_takeover_effects
    from src.agent_runtime.effect_log import EffectLog

    parent_id = ActionJournal().run_id
    effects = EffectLog(parent_id)
    seen = {}

    @with_completion_gate
    async def child(messages, _parent_run_id=None):
        seen['invocation'] = current_invocation()
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    assert current_invocation() is None
    with bind_takeover_effects(parent_id, effects):
        chunks = [chunk async for chunk in child([], _parent_run_id=parent_id)]
    invocation = seen['invocation']
    assert invocation.parent_journal_invocation_id == parent_id
    assert invocation.journal_invocation_id != parent_id
    assert invocation.journal.effects is effects
    metrics = next(json.loads(c[6:])['data'] for c in chunks if '"type": "metrics"' in c)
    assert metrics['parent_run_id'] == parent_id
    assert current_invocation() is current_journal() is None


@pytest.mark.asyncio
async def test_explicit_parent_mapping_keeps_precedence_and_active_effect_lineage():
    from src.agent_runtime.effect_log import EffectLog

    parent_journal = ActionJournal()
    parent_journal.effects = EffectLog(parent_journal.run_id)
    parent = ExecutionInvocation(journal=parent_journal, authority=None)
    explicit_parent = ActionJournal().run_id
    seen = {}

    @with_completion_gate
    async def child(messages, _parent_run_id=None):
        seen['invocation'] = current_invocation()
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    with bind_invocation(parent):
        chunks = [chunk async for chunk in child([], _parent_run_id=explicit_parent)]
        assert current_invocation() is parent
    invocation = seen['invocation']
    assert invocation.parent_journal_invocation_id == explicit_parent
    assert invocation.journal_invocation_id != parent.journal_invocation_id
    assert invocation.journal.effects is parent_journal.effects
    assert invocation.journal.effects.run_id == parent.journal_invocation_id
    metrics = next(json.loads(c[6:])['data'] for c in chunks if '"type": "metrics"' in c)
    assert metrics['run_id'] == invocation.journal_invocation_id
    assert metrics['parent_run_id'] == explicit_parent
    assert current_invocation() is current_journal() is None
