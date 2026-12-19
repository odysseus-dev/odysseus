"""Real-object safety checks while the B2/B3 owner hooks remain absent.

These checks exercise dormant components, never a substitute durable adapter.
"""
import asyncio
from contextlib import aclosing
from dataclasses import asdict, replace
import inspect
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from core.models import ChatMessage
from src.agent_evidence import CompletionDecision, CompletionStatus
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.canonical_engine import stream_execution
from src.agent_runtime.canonical_profiles import MAIN_PROFILE, WRAPPED_COMPACT_PROFILE
from src.agent_runtime.canonical_provider import owned_provider_round
from src.agent_runtime.canonical_selection import candidate_enrollment, require_candidate_invocation
from src.agent_runtime.capability_descriptor import PluginIdentity
from src.agent_runtime.capability_registry import CapabilityRegistry
from src.agent_runtime.durability.contracts import Conflict, PreparedRequestV1
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation, current_invocation
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.tool_task import ToolTask
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_types import ToolBlock
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_hv2_lane_a_session_save import context  # noqa: F401


def body(context):
    _, _, store, _, _, authority = context
    admission = store.admit(authority, uuid4().hex, PreparedRequestV1('readiness', '0' * 64, 'main'))
    journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=store.evidence.directory))
    invocation = ExecutionInvocation(journal, authority)
    cursor, attachment = store.attach_attempt(admission.cursor, admission.ticket, invocation)
    cursor, permit = store.grant_invocation_start(cursor, admission.ticket, attachment)
    return store, cursor, admission.ticket, attachment, invocation, permit


def events(context, cursor):
    connection = context[1].engine.raw_connection()
    try:
        return [row[0] for row in connection.execute(
            'SELECT kind FROM b2_events WHERE logical_execution_id=? ORDER BY seq',
            (cursor.logical_execution_id,))]
    finally:
        connection.close()


@pytest.mark.parametrize('control', ['\x7f', '\x85', '\x9f'])
def test_manifest_refuses_control_characters(control):
    manifest = {'producer' + control + '.py': 'a' * 64}
    with pytest.raises(ValueError, match='exact relative POSIX paths'):
        PluginIdentity.from_manifest('Optional', manifest)


async def test_fresh_facade_cannot_enroll_optional_producers(monkeypatch):
    from src import tool_execution

    manifest = {'producer.py': 'a' * 64}
    first, fresh = CapabilityRegistry(), CapabilityRegistry()
    old = first.register_plugin('optional', owner='alice', manifest=manifest)
    first.revoke('plugin', 'optional')
    current = fresh.register_plugin('OPTIONAL', owner='alice', manifest=manifest)
    fresh.register_tool(current.handle, 'read', {})
    fresh.initialize(current.handle)
    assert first.snapshot().revocations[0].durability == 'process-local'
    assert fresh.get('plugin__optional__read').lifecycle_state == 'active'
    assert fresh.snapshot().optional_producer_enrollment == 'disabled-unverified'
    assert all(p.producer_enrollment == 'disabled-unverified' for p in fresh.snapshot().plugins)
    assert old.handle.registry_id != current.handle.registry_id
    producer = AsyncMock(side_effect=AssertionError('catalog metadata entered a producer'))
    monkeypatch.setattr(tool_execution, '_execute_tool_block_impl', producer)
    authority = RequestAuthority.empty(owner='alice', session_id='plugin-dormancy')
    _, result = await tool_execution.execute_tool_block(
        ToolBlock('plugin__optional__read', '{}'), owner='alice', session_id='plugin-dormancy',
        request_authority=authority, security_context=ToolRunSecurityContext())
    assert result.get('blocked') and not result.get('approval_required')
    producer.assert_not_awaited()


@pytest.mark.parametrize('profile', [MAIN_PROFILE, WRAPPED_COMPACT_PROFILE],
                         ids=lambda p: p.name)
@pytest.mark.parametrize('description', ['copy', 'dict', 'wrong-owner'])
async def test_attachment_descriptions_cannot_bypass_engine_refusal(context, monkeypatch, profile, description):
    from src import llm_core, tool_execution
    store, cursor, _, attachment, invocation, permit = body(context)
    selected = (asdict(attachment) if description == 'dict' else
                replace(attachment, authority_ref='foreign') if description == 'wrong-owner' else
                replace(attachment))
    calls = []
    async def forbidden(**kwargs):
        calls.append('provider')
        yield 'data: [DONE]\n\n'
    monkeypatch.setattr(llm_core, 'stream_llm', forbidden)
    dispatch = AsyncMock(side_effect=AssertionError('refused cohort entered dispatcher'))
    monkeypatch.setattr(tool_execution, 'execute_tool_block', dispatch)
    with bind_invocation(invocation), candidate_enrollment(), store.enter(permit):
        async with aclosing(stream_execution({
            'endpoint_url': 'http://invalid.test', 'model': 'synthetic',
            'messages': [{'role': 'user', 'content': 'probe'}], 'owner': invocation.owner,
            'session_id': invocation.session_id, 'durable_attachment': selected,
        }, profile)) as stream:
            chunks = [chunk async for chunk in stream]
    assert calls == []
    dispatch.assert_not_awaited()
    assert any('B2 durable attachment' in chunk for chunk in chunks)
    assert 'data: [DONE]\n\n' not in chunks
    assert events(context, cursor) == [
        'execution_admitted', 'attempt_allocated', 'invocation_attached', 'invocation_start_granted']


async def test_tooltask_inherits_identity_but_cannot_reenter_the_engine(context):
    store, cursor, _, _, invocation, permit = body(context)
    owner = asyncio.current_task()
    seen = []
    async def child(progress):
        seen.append((current_invocation() is invocation, asyncio.current_task() is owner))
        with pytest.raises(ValueError, match='trusted candidate enrollment'):
            require_candidate_invocation(invocation)
        return 'refused'
    with bind_invocation(invocation), candidate_enrollment(), store.enter(permit):
        require_candidate_invocation(invocation)
        async with ToolTask(child) as task:
            assert await task.result() == 'refused'
    assert seen == [(True, False)]
    assert 'cleanup_settled' not in events(context, cursor)


async def test_delivered_cleanup_failure_is_not_a_clean_round_or_finalization(context, monkeypatch):
    from src import llm_core
    store, cursor, ticket, attachment, invocation, permit = body(context)
    async def reader(**kwargs):
        try:
            yield 'data: [DONE]\n\n'
        finally:
            raise RuntimeError('inert delivered cleanup failure')
    monkeypatch.setattr(llm_core, 'stream_llm', reader)
    handle = owned_provider_round(url='http://invalid.test', model='synthetic', messages=[])
    with bind_invocation(invocation), store.enter(permit):
        with pytest.raises(RuntimeError, match='delivered cleanup failure'):
            async with handle as provider:
                while await provider.next_progress() is not None:
                    pass
                await provider.result()
    # This is the important R-B2 case: None does not prove successful cleanup.
    assert handle.cleanup_error is None
    assert handle._task.done()
    cursor, ack = context[0].save_message_durable(
        store, cursor, ticket, ChatMessage('assistant', 'failed execution'), result_key='failed-result')
    assert ack.committed_ref == 'failed-result'
    with pytest.raises(Conflict, match='milestones'):
        store.finalize(cursor, ticket, attachment,
                       decision=CompletionDecision(CompletionStatus.FAILED, False, 'cleanup failed'),
                       decision_ref='failed-decision', verify_result=context[0].verify_durable_result)
    assert not {'cleanup_settled', 'durable_finalized'} & set(events(context, cursor))


async def test_repeated_cancellation_retains_body_until_failed_cleanup_finishes(context, monkeypatch):
    from src import llm_core
    store, cursor, ticket, _, invocation, permit = body(context)
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def reader(**kwargs):
        try:
            yield 'data: {"delta":"synthetic"}\n\n'
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            raise RuntimeError('inert cancelled cleanup failure')
    monkeypatch.setattr(llm_core, 'stream_llm', reader)
    handle = owned_provider_round(url='http://invalid.test', model='synthetic', messages=[])
    async def consume():
        with bind_invocation(invocation), store.enter(permit):
            async with handle as provider:
                assert await provider.next_progress() is not None
                entered.set()
                await asyncio.Event().wait()
    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.wait_for(cleaning.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(Conflict, match='active body'):
            store.milestone(cursor, ticket, 'cleanup_settled', reference='not-acknowledged')
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and handle._task.done()
    assert isinstance(handle.cleanup_error, RuntimeError)
    assert not {'cleanup_settled', 'durable_finalized'} & set(events(context, cursor))


@pytest.mark.parametrize('entry', ['main', 'wrapped'])
async def test_real_gate08_claim_failure_starts_no_file_producer(monkeypatch, security_admin, entry):
    from src import tool_execution
    from src.agent_runtime import journal
    from src.agent_runtime.canonical_selection import candidate_enrollment
    from tests.test_canonical_execution_candidate import call, frames, run, script, write_request
    from tests.test_hv2_integration_b3_effect_evidence import _journals
    operations = []
    original = journal.dispatched
    async def observe(operation):
        operations.append(operation)
        return await original(operation)
    def unavailable(*args, **kwargs):
        raise OSError('synthetic claim persistence failure')
    monkeypatch.setattr(tool_execution, 'dispatched', observe)
    monkeypatch.setattr(EffectLog, 'claim', unavailable)
    monkeypatch.setenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', 'true')
    target = security_admin / 'result.txt'
    script(monkeypatch, [frames(call('claim-failure', 'write_file', {'path': str(target), 'content': 'never'})),
                         frames(answer='The write failed.')])
    with _journals(monkeypatch) as journals, candidate_enrollment():
        await run(write_request(security_admin, entry), entry)
    assert not target.exists()
    assert operations and all(inspect.getcoroutinestate(op) == inspect.CORO_CLOSED for op in operations)
    assert len(journals) == 1 and journals[0].effects.history().claims == ()


@pytest.mark.parametrize('entry', ['main', 'wrapped'])
async def test_settlement_write_failure_preserves_live_result_but_not_durable_outcome(
        monkeypatch, security_admin, entry):
    from src.agent_runtime.durability.evidence import EffectEvidence
    from tests.test_canonical_execution_candidate import call, frames, run, script, write_request
    from tests.test_hv2_integration_b3_effect_evidence import _journals
    original = EffectLog._write
    def write(log, kind, record):
        if kind == 'outcome':
            raise OSError('synthetic settlement write failure')
        return original(log, kind, record)
    monkeypatch.setattr(EffectLog, '_write', write)
    monkeypatch.setenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', 'true')
    target = security_admin / 'result.txt'
    script(monkeypatch, [frames(call('settlement-failure', 'write_file', {
        'path': str(target), 'content': 'real local bytes'})), frames(answer='The operation returned.')])
    with _journals(monkeypatch) as journals, candidate_enrollment():
        await run(write_request(security_admin, entry), entry)
    assert target.read_text() == 'real local bytes'
    assert len(journals) == 1
    log = journals[0].effects
    assert log.degraded
    before = log.path.read_bytes()
    view = EffectEvidence(log.path.parent).inspect(log.run_id)
    assert log.path.read_bytes() == before
    assert len([ref for ref in view.references if ref.record_kind == 'claim']) == 1
    assert not [ref for ref in view.references if ref.record_kind == 'outcome']
