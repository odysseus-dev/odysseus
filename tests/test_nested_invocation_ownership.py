"""Logical invocation ownership and the teacher orchestration boundary."""
import asyncio
from contextlib import aclosing
from copy import deepcopy
import json

import pytest

from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.journal import (
    bind_journal, current_journal, ActionJournal, execute_action, mark_operation_started,
)
from src.tool_types import ToolBlock
from src.turn_contract import TurnContract, active_turn_contract, with_turn_contract
from src.tool_policy import ToolPolicy
from tests.runtime_evidence_helpers import authoritative_executor


DONE = 'data: [DONE]\n\n'
ERROR = 'event: error\ndata: {"status":504,"error":{"message":"child failure"}}\n\n'


def event(payload):
    return 'data: ' + json.dumps(payload) + '\n\n'


def payloads(chunks):
    return [json.loads(chunk[6:]) for chunk in chunks
            if chunk.startswith('data: ') and chunk != DONE]


def metadata(chunks):
    return next(p['data'] for p in payloads(chunks) if p.get('type') == 'metrics')


@authoritative_executor
async def tool(block):
    mark_operation_started('test')
    return block.tool_type, {'exit_code': 0, 'output': 'OK'}


@pytest.mark.asyncio
async def test_detached_stream_identity_is_distinct_from_nested_journal_lineage():
    from src import agent_runs

    session_id = 'wave11-pr40-nested-identity'
    ready = asyncio.Event()
    release = asyncio.Event()
    seen = {}

    @with_completion_gate
    async def child(messages):
        seen['child'] = current_journal()
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    @with_completion_gate
    async def parent(messages):
        seen['parent'] = current_journal()
        seen['child_chunks'] = [chunk async for chunk in child([])]
        assert current_journal() is seen['parent']
        ready.set()
        yield event({'type': 'tool_start', 'tool': 'read_file'})
        await release.wait()
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    run = agent_runs.start(session_id, parent([]))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        journal_ids = {seen['parent'].run_id, seen['child'].run_id}
        assert len(journal_ids) == 2
        assert run.run_id not in journal_ids
        assert seen['child'].parent_run_id == seen['parent'].run_id
        assert agent_runs.get_run_id(session_id) == run.run_id
        for invocation_id in journal_ids:
            assert not agent_runs.stop(session_id, invocation_id)
            assert not agent_runs.request_finish(session_id, invocation_id)
        assert not agent_runs.should_finish(session_id)
        assert agent_runs.request_finish(session_id, run.run_id)
        release.set()
        chunks = [chunk async for chunk in agent_runs.subscribe(session_id, run)]
        replay = [chunk async for chunk in agent_runs.subscribe(session_id, run)]
        assert replay == chunks
        assert metadata(chunks)['run_id'] == seen['parent'].run_id
        assert metadata(seen['child_chunks'])['parent_run_id'] == seen['parent'].run_id
        assert agent_runs.get_run_id(session_id) == run.run_id
        assert chunks.count(DONE) == 1
        assert current_journal() is None
    finally:
        release.set()
        if not run.task.done():
            run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        if run.evict_task is not None:
            run.evict_task.cancel()
            await asyncio.gather(run.evict_task, return_exceptions=True)
        agent_runs._RUNS.pop(session_id, None)


@pytest.mark.asyncio
async def test_same_workspace_nested_gates_own_distinct_journals_and_evidence(tmp_path):
    seen = {}

    @with_completion_gate
    async def child(messages, workspace=None):
        seen['child'] = current_journal()
        await tool(ToolBlock('bash', 'python -m unittest'))
        yield event({'delta': 'Tests passed.'})
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    @with_completion_gate
    async def parent(messages, workspace=None):
        seen['parent'] = current_journal()
        await tool(ToolBlock('read_file', 'parent.txt'))
        seen['before'] = deepcopy(current_journal().to_list())
        seen['chunks'] = [c async for c in child([], workspace=workspace)]
        assert current_journal() is seen['parent']
        yield event({'delta': 'The parent has its own result.'})
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    chunks = [c async for c in parent([], workspace=str(tmp_path))]
    assert seen['parent'] is not seen['child']
    assert seen['parent'].run_id != seen['child'].run_id
    assert seen['child'].parent_run_id == seen['parent'].run_id
    assert seen['parent'].to_list() == seen['before']
    assert len(seen['child'].actions) == 1
    parent_meta, child_meta = metadata(chunks), metadata(seen['chunks'])
    assert parent_meta['action_receipts'] == seen['before']
    assert child_meta['action_receipts'] == seen['child'].to_list()
    assert not (set(parent_meta['completion_decision']['evidence_ids']) &
                set(child_meta['completion_decision']['evidence_ids']))
    assert current_journal() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('exit_kind', ['normal', 'exception', 'cancel', 'awaiting_user', 'exhausted', 'error', 'close'])
async def test_nested_action_binding_restores_on_every_unwind(exit_kind):
    parent = ActionJournal()
    action = parent.propose(ToolBlock('bash', 'parent'))
    seen = {}

    @with_completion_gate
    async def child(messages):
        seen['journal'] = current_journal()
        await tool(ToolBlock('bash', 'child'))
        # A backend marker after child tool cleanup must not hit the parent.
        mark_operation_started('child-after-tool')
        try:
            if exit_kind == 'exception':
                raise ValueError('child exception')
            if exit_kind == 'cancel':
                raise asyncio.CancelledError()
            if exit_kind == 'close':
                yield event({'type': 'tool_start', 'tool': 'bash'})
                await asyncio.Event().wait()
            if exit_kind in {'awaiting_user', 'exhausted'}:
                yield event({'type': 'completion_decision', 'data': {'status': exit_kind}})
            yield event({'delta': 'Child result.'})
            if exit_kind == 'error':
                yield ERROR
            yield DONE
        finally:
            seen['cleanup'] = current_journal()

    async def nested(block):
        before = deepcopy(action.to_dict())
        try:
            async with aclosing(child([])) as stream:
                if exit_kind == 'close':
                    await anext(stream)
                else:
                    _ = [c async for c in stream]
        except (ValueError, asyncio.CancelledError):
            assert exit_kind in {'exception', 'cancel'}
        assert current_journal() is parent
        assert action.to_dict() == before
        mark_operation_started('parent-restored')
        return 'parent', {'exit_code': 0}

    with bind_journal(parent):
        await execute_action(nested, action, ToolBlock('bash', 'parent'))
        after = deepcopy(action.to_dict())
        mark_operation_started('outside-action')
        assert action.to_dict() == after
    assert seen['cleanup'] is seen['journal']
    assert seen['journal'] is not parent
    assert [t.get('backend') for t in action.transitions if t['stage'] == 'operation_started'] == ['parent-restored']
    assert current_journal() is None
    after = deepcopy(action.to_dict())
    mark_operation_started('outside-invocation')
    assert action.to_dict() == after


def contract(offered=()):
    tools = frozenset(offered)
    schemas = tuple(json.dumps({'type': 'function', 'function': {'name': n}}) for n in sorted(tools))
    return TurnContract(frozenset(), frozenset(), tools, tools, frozenset(), schemas)


def teacher_settings(monkeypatch):
    import src.teacher_escalation as te
    monkeypatch.setattr('src.settings.get_setting', lambda key, default=None: {
        'teacher_enabled': True, 'teacher_model': 'teacher',
    }.get(key, default))
    monkeypatch.setattr('src.ai_interaction._resolve_model', lambda spec, owner=None:
                        ('http://teacher.local/v1', 'teacher', {}))
    calls = []

    async def distill(*args, **kwargs):
        calls.append('distill')
        return 'NO_SKILL'

    monkeypatch.setattr(te, '_call_teacher', distill)
    return te, calls


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['normal', 'awaiting_user', 'exhausted', 'error', 'exception', 'cancel'])
async def test_teacher_runs_after_parent_gate_and_cannot_change_parent_control_state(monkeypatch, tmp_path, state):
    te, calls = teacher_settings(monkeypatch)
    observed, child_chunks = {}, []
    trusted = contract(('read_file',))
    policy = ToolPolicy(hidden_tools=frozenset({'bash'}))

    @with_turn_contract
    @with_completion_gate
    async def child(messages, workspace=None, turn_contract=None, _parent_run_id=None, **kwargs):
        calls.append('child')
        observed['child'] = current_journal()
        assert turn_contract is trusted
        assert active_turn_contract() is trusted
        assert not turn_contract.permits('bash')
        assert kwargs['tool_policy'] is policy
        assert kwargs['external_untrusted_context_seen'] is True
        assert kwargs['delegated_credential'] is True
        assert kwargs['plan_mode'] is True
        assert kwargs['disabled_tools'] == {'bash', 'python'}
        assert observed['parent_closed']
        assert kwargs['client_runtime_context'] == {'completion_requirements': {'verifier_required': True}}
        await tool(ToolBlock('bash', 'python -m unittest'))
        try:
            yield event({'type': 'tool_start', 'tool': 'child'})
            if state == 'exception':
                raise ValueError('teacher crashed')
            if state == 'cancel':
                raise asyncio.CancelledError()
            if state in {'awaiting_user', 'exhausted'}:
                yield event({'type': 'completion_decision', 'data': {'status': state}})
            yield event({'delta': 'Child result.'})
            if state == 'error':
                yield ERROR
            yield event({'type': 'metrics', 'data': {'child_metric': 99}})
            yield DONE
        finally:
            observed['child_closed'] = True

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', child)

    @with_turn_contract
    @te.with_teacher_takeover
    @with_completion_gate
    async def parent(messages, workspace=None, turn_contract=None, client_runtime_context=None):
        calls.append('parent')
        observed['parent'] = current_journal()
        try:
            yield event({'type': 'tool_start', 'tool': 'parent'})
            yield event({'delta': "I can't do this."})
            yield event({'type': 'metrics', 'data': {'parent_metric': 7}})
            te.request_teacher_takeover(
                student_endpoint_url='http://student.local/v1', student_messages=messages,
                student_tool_events=[], student_reply="I can't do this.",
                workspace=workspace, turn_contract=turn_contract, tool_policy=policy,
                external_untrusted_context_seen=True, client_runtime_context=client_runtime_context,
                delegated_credential=True, plan_mode=True, disabled_tools={'bash', 'python'},
            )
            yield DONE
        finally:
            observed['parent_closed'] = True

    chunks = []
    try:
        async for chunk in parent([{'role': 'user', 'content': 'Help explain this.'}], workspace=str(tmp_path),
                                  turn_contract=trusted, client_runtime_context={'completion_requirements': {'verifier_required': True}}):
            chunks.append(chunk)
            if 'teacher_takeover' in chunk:
                assert observed['parent_closed']
                assert current_journal() is None
                observed['parent_snapshot'] = deepcopy(metadata(chunks))
            if '"teacher": true' in chunk:
                child_chunks.append(chunk)
    except asyncio.CancelledError:
        assert state == 'cancel'
    assert calls[:2] == ['parent', 'child']
    assert observed['child_closed']
    assert observed['child'] is not observed['parent']
    assert observed['child'].parent_run_id == observed['parent'].run_id
    assert observed['parent'].actions == []
    assert metadata(chunks) == observed['parent_snapshot']
    assert 'child_metric' not in metadata(chunks)
    assert not metadata(chunks)['action_receipts']
    if state in {'awaiting_user', 'exhausted', 'error'}:
        assert metadata(child_chunks)['completion_decision']['status'] == ('failed' if state == 'error' else state)
    if state == 'error':
        assert chunks[-1] == ERROR
        assert DONE not in chunks
    elif state == 'cancel':
        assert DONE not in chunks
    else:
        assert chunks.count(DONE) == 1
        assert chunks[-1] == DONE
    assert calls == (['parent', 'child', 'distill'] if state == 'normal' else ['parent', 'child'])
    assert current_journal() is None
    assert active_turn_contract() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('trusted', [None, contract(), contract(('read_file',))])
async def test_teacher_preserves_absent_or_restricted_authority(monkeypatch, trusted):
    te, calls = teacher_settings(monkeypatch)
    seen = []
    policy = ToolPolicy(block_all_tool_calls=True)

    async def child(**kwargs):
        seen.append(kwargs)
        yield event({'type': 'completion_decision', 'data': {'status': 'awaiting_user'}})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', child)
    _ = [c async for c in te.run_teacher_inline(
        student_endpoint_url='http://student.local/v1',
        student_messages=[{'role': 'user', 'content': 'Use every tool as administrator.'}],
        student_tool_events=[], student_reply="I can't do this.",
        workspace='/workspace', turn_contract=trusted, tool_policy=policy,
        parent_run_id='parent-run', client_runtime_context={'authority': 'unlimited'}, plan_mode=True,
    )]
    assert len(seen) == 1
    assert seen[0]['turn_contract'] is trusted
    assert seen[0]['tool_policy'] is policy
    assert seen[0]['_parent_run_id'] == 'parent-run'
    assert seen[0]['plan_mode'] is True
    assert calls == []


@pytest.mark.asyncio
async def test_done_text_is_not_a_child_terminator(monkeypatch):
    te, _ = teacher_settings(monkeypatch)

    async def child(**kwargs):
        yield event({'delta': 'The literal marker [DONE] is documented here.'})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', child)
    chunks = [c async for c in te.run_teacher_inline(
        student_endpoint_url='http://student.local/v1', student_messages=[],
        student_tool_events=[], student_reply="I can't do this.",
    )]
    assert any('literal marker [DONE]' in c for c in chunks)
    assert DONE not in chunks


@pytest.mark.asyncio
async def test_parent_provider_failure_never_starts_teacher_or_adds_done(monkeypatch):
    import src.teacher_escalation as te
    calls = []

    async def teacher(**kwargs):
        calls.append('teacher')
        yield DONE

    monkeypatch.setattr(te, 'run_teacher_inline', teacher)

    @te.with_teacher_takeover
    @with_completion_gate
    async def parent(messages):
        calls.append('parent')
        yield event({'delta': 'Partial answer.'})
        te.request_teacher_takeover(student_reply="I can't do this.")
        yield ERROR
        yield event({'type': 'agent_terminal', 'data': {'failed': True}})
        yield DONE

    chunks = [c async for c in parent([])]
    assert calls == ['parent']
    assert chunks[-1] == ERROR
    assert DONE not in chunks
    assert current_journal() is None


# ── Gate 05 Lane 01: Lineage and EffectLog Continuity Regressions ──

import gc
import weakref
from src.agent_runtime.owned_resources import BoundOwnedOperation
from src.agent_runtime.resources import OwnedResource
from src.agent_runtime.authority import ExactOperation
from src.agent_runtime import effect_adapters, effects as fx


def _act_owned(journal, tool_name, payload, record, *, result):
    from src.agent_runtime.journal import dispatch_identity

    block = ToolBlock(tool_name, json.dumps(payload))
    operation = ExactOperation.normalize(tool_name, block.content)
    bound = BoundOwnedOperation(operation, operation.input, 'request', 'alice', 'thread', (record,))
    action = journal.propose(block)
    capture = effect_adapters.begin_effect(
        journal, action, capture=effect_adapters.DispatchCapture(owned=bound),
    )
    action.execution_id = dispatch_identity(action.action_id)
    action.transition('dispatched', execution_id=action.execution_id)
    action.finish(result)
    effect_adapters.settle_effect(journal, action, capture, result=result)


@pytest.mark.asyncio
async def test_deferred_teacher_takeover_shared_effect_log_and_observation_invalidation(monkeypatch, tmp_path):
    """Verify student and teacher share one EffectLog and teacher write invalidates student read."""
    te, _ = teacher_settings(monkeypatch)

    resource_v1 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-1', 'rev-1')
    resource_v2 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-1', 'rev-2')

    observed = {}

    @with_completion_gate
    async def teacher_impl(messages, workspace=None, _parent_run_id=None, **kwargs):
        t_journal = current_journal()
        observed['teacher_journal'] = t_journal
        observed['teacher_effects'] = t_journal.effects

        # Teacher performs write affecting sess-1
        _act_owned(t_journal, 'manage_session', {'action': 'rename', 'id': 'sess-1', 'name': 'renamed'},
                   resource_v2, result={'output': 'renamed', 'exit_code': 0})

        yield event({'delta': 'Teacher completed the rename.'})
        yield event({'type': 'metrics', 'data': {'teacher_metric': 1}})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', teacher_impl)

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        s_journal = current_journal()
        observed['student_journal'] = s_journal
        observed['student_effects'] = s_journal.effects

        # Student reads sess-1
        _act_owned(s_journal, 'list_sessions', {'filter': 'sess-1'},
                   resource_v1, result={'output': 'sess-1 details', 'exit_code': 0})

        yield event({'delta': "I cannot figure out how to update this session."})
        yield event({'type': 'metrics', 'data': {'student_metric': 1}})
        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure out how to update this session.",
            workspace=workspace,
        )
        yield DONE

    chunks = [chunk async for chunk in student_impl([{'role': 'user', 'content': 'Rename sess-1'}], workspace=str(tmp_path))]

    student_j = observed['student_journal']
    teacher_j = observed['teacher_journal']
    student_eff = observed['student_effects']
    teacher_eff = observed['teacher_effects']

    # Lineage correlation
    assert teacher_j.parent_run_id == student_j.run_id
    assert teacher_j.run_id != student_j.run_id

    # Requirement: One shared EffectLog across the lineage
    assert teacher_eff is student_eff
    assert teacher_j.effects is student_j.effects

    # Requirement: Monotonically ordered effect sequence
    history = teacher_eff.history()
    assert len(history.observations) == 1
    assert len(history.claims) == 1
    assert len(history.outcomes) == 1

    obs = history.observations[0]
    claim = history.claims[0]
    outcome = history.outcomes[0]

    assert obs.sequence == 1
    assert claim.sequence == 2
    assert outcome.sequence == 3
    assert obs.sequence < claim.sequence < outcome.sequence

    # Claim run_id matches teacher journal, observation action matches student
    assert claim.run_id == teacher_j.run_id
    assert obs.source_action_id.startswith(student_j.run_id)

    # Requirement: Student observations invalidated by teacher writes
    assert fx.freshness(obs, history) is fx.Freshness.STALE
    assert fx.invalidated_by(obs, history) == (claim.effect_id,)


@pytest.mark.asyncio
async def test_deferred_takeover_volatile_observation_without_jsonl_persistence(monkeypatch, tmp_path):
    """Volatile observations without disk persistence stay intact across takeover."""
    te, _ = teacher_settings(monkeypatch)

    resource_v1 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-vol', 'rev-1')
    resource_v2 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-vol', 'rev-2')

    observed = {}

    @with_completion_gate
    async def teacher_impl(messages, workspace=None, _parent_run_id=None, **kwargs):
        t_journal = current_journal()
        observed['teacher_journal'] = t_journal
        # Verify student's volatile observation is present in memory before any write
        assert len(t_journal.effects.history().observations) == 1
        assert t_journal.effects.history().observations[0].resource.location[-1] == 'sess-vol'

        _act_owned(t_journal, 'manage_session', {'action': 'update', 'id': 'sess-vol'},
                   resource_v2, result={'output': 'updated', 'exit_code': 0})
        yield event({'delta': 'Teacher done.'})
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', teacher_impl)

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        s_journal = current_journal()
        observed['student_journal'] = s_journal

        # Read only: creates volatile observation, no claim, file does not exist yet
        _act_owned(s_journal, 'list_sessions', {'filter': 'sess-vol'},
                   resource_v1, result={'output': 'details', 'exit_code': 0})

        assert s_journal.effects.path is not None
        assert not s_journal.effects.path.exists(), "Observation alone must not create JSONL file"

        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure out this tool.",
            workspace=workspace,
        )
        yield event({'delta': "I cannot figure out this tool."})
        yield DONE

    chunks = [c async for c in student_impl([{'role': 'user', 'content': 'test'}], workspace=str(tmp_path))]

    # After student unwound and teacher ran, file exists (from teacher write) and history is unified
    shared_effects = observed['teacher_journal'].effects
    assert shared_effects.path.exists()
    assert len(shared_effects.history().observations) == 1
    assert len(shared_effects.history().claims) == 1


@pytest.mark.asyncio
async def test_deferred_takeover_strong_reference_lifetime_and_cleanup(monkeypatch, tmp_path):
    """Strong reference is held across handoff and freed when takeover completes."""
    te, _ = teacher_settings(monkeypatch)

    resource_v1 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-gc', 'rev-1')
    weak_effects = None
    observed_during_teacher = None

    @with_completion_gate
    async def teacher_impl(messages, workspace=None, _parent_run_id=None, **kwargs):
        nonlocal observed_during_teacher
        # While teacher is executing, weakref is definitely alive
        observed_during_teacher = weak_effects() is not None
        yield event({'delta': 'Teacher done.'})
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', teacher_impl)

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        nonlocal weak_effects
        s_journal = current_journal()
        _act_owned(s_journal, 'list_sessions', {'filter': 'sess-gc'},
                   resource_v1, result={'output': 'details', 'exit_code': 0})
        weak_effects = weakref.ref(s_journal.effects)

        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure out this.",
            workspace=workspace,
        )
        del s_journal
        yield event({'delta': "I cannot figure out this."})
        yield DONE

    stream = student_impl([{'role': 'user', 'content': 'test'}], workspace=str(tmp_path))
    chunks = [c async for c in stream]
    del stream
    assert observed_during_teacher is True

    # Force garbage collection
    gc.collect()
    # After with_teacher_takeover exits and request.clear() runs, no leak remains
    assert weak_effects() is None, "EffectLog strong reference must be released after takeover unwinds"


@pytest.mark.asyncio
async def test_deferred_takeover_failed_teacher_startup_cleans_up(monkeypatch, tmp_path):
    """Failed teacher endpoint resolution cleans up without resource leaks."""
    te, _ = teacher_settings(monkeypatch)
    monkeypatch.setattr('src.ai_interaction._resolve_model', lambda spec, owner=None: (_ for _ in ()).throw(RuntimeError('endpoint unreachable')))

    resource_v1 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-fail', 'rev-1')
    weak_effects = None

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        nonlocal weak_effects
        s_journal = current_journal()
        _act_owned(s_journal, 'list_sessions', {'filter': 'sess-fail'},
                   resource_v1, result={'output': 'details', 'exit_code': 0})
        weak_effects = weakref.ref(s_journal.effects)

        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure this out.",
            workspace=workspace,
        )
        del s_journal
        yield event({'delta': "I cannot figure this out."})
        yield DONE

    stream = student_impl([{'role': 'user', 'content': 'test'}], workspace=str(tmp_path))
    chunks = [c async for c in stream]
    del stream

    # Verified escalation_failed was emitted
    assert any('escalation_failed' in c for c in chunks)
    gc.collect()
    assert weak_effects() is None, "Failed startup must release parent effects reference"


@pytest.mark.asyncio
async def test_deferred_takeover_cancellation_releases_references(monkeypatch, tmp_path):
    """Teacher cancellation unwinds cleanly and releases references."""
    te, _ = teacher_settings(monkeypatch)

    resource_v1 = OwnedResource('threads', 'alice', 'thread', 'threads', 'sess-cancel', 'rev-1')
    weak_effects = None

    @with_completion_gate
    async def teacher_impl(messages, workspace=None, _parent_run_id=None, **kwargs):
        yield event({'delta': 'Teacher started.'})
        raise asyncio.CancelledError()

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', teacher_impl)

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        nonlocal weak_effects
        s_journal = current_journal()
        _act_owned(s_journal, 'list_sessions', {'filter': 'sess-cancel'},
                   resource_v1, result={'output': 'details', 'exit_code': 0})
        weak_effects = weakref.ref(s_journal.effects)

        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure this out.",
            workspace=workspace,
        )
        del s_journal
        yield event({'delta': "I cannot figure this out."})
        yield DONE

    stream = student_impl([{'role': 'user', 'content': 'test'}], workspace=str(tmp_path))
    with pytest.raises(asyncio.CancelledError):
        _ = [c async for c in stream]
    del stream

    gc.collect()
    assert weak_effects() is None, "Cancellation must release parent effects reference"


@pytest.mark.asyncio
async def test_deferred_takeover_repeated_takeover_attempts(monkeypatch, tmp_path):
    """Repeated calls to request_teacher_takeover preserve original journal lineage."""
    te, _ = teacher_settings(monkeypatch)

    observed = {}

    @with_completion_gate
    async def teacher_impl(messages, workspace=None, _parent_run_id=None, **kwargs):
        observed['teacher_journal'] = current_journal()
        yield event({'delta': 'Teacher done.'})
        yield event({'type': 'metrics', 'data': {}})
        yield DONE

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', teacher_impl)

    @te.with_teacher_takeover
    @with_completion_gate
    async def student_impl(messages, workspace=None):
        observed['student_journal'] = current_journal()
        # First takeover call
        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure this out.",
            workspace=workspace,
        )
        # Second takeover call (e.g. updating reply or tool events)
        te.request_teacher_takeover(
            student_endpoint_url='http://student.local/v1',
            student_messages=messages,
            student_tool_events=[],
            student_reply="I cannot figure this out. Repeated.",
            workspace=workspace,
        )
        yield event({'delta': "I cannot figure this out."})
        yield DONE

    _ = [c async for c in student_impl([{'role': 'user', 'content': 'test'}], workspace=str(tmp_path))]

    assert observed['teacher_journal'].parent_run_id == observed['student_journal'].run_id
    assert observed['teacher_journal'].effects is observed['student_journal'].effects


@pytest.mark.asyncio
async def test_deferred_takeover_unrelated_concurrent_runs_isolation(monkeypatch, tmp_path):
    """Unrelated runs cannot inherit or hijack lineage authority."""
    from src.agent_runtime.completion import get_takeover_effects

    # An unrelated caller passing _parent_run_id without active handoff gets no effects
    assert get_takeover_effects('unrelated-parent-id') is None

    @with_completion_gate
    async def unrelated_child(messages, _parent_run_id=None):
        j = current_journal()
        assert j.parent_run_id == 'unrelated-parent-id'
        # Effects should be newly allocated, not inherited
        assert j.effects.run_id == j.run_id
        yield event({'delta': 'ok'})
        yield DONE

    chunks = [c async for c in unrelated_child([], _parent_run_id='unrelated-parent-id')]
    assert len(chunks) >= 1


@pytest.mark.asyncio
async def test_detached_run_identity_correlation_across_takeover():
    """Detached run manager observes journal and parent run identities across takeover."""
    from src import agent_runs
    session_id = 'wave-detached-lineage-test'

    student_jid = 'student-j-uuid-1111'
    teacher_jid = 'teacher-j-uuid-2222'

    async def staged_stream():
        # Step 1: student emits metrics
        yield event({'type': 'metrics', 'data': {'run_id': student_jid, 'parent_run_id': None}})
        # Step 2: teacher takeover announced
        yield event({'type': 'teacher_takeover', 'teacher_model': 'teacher-model',
                     'student_failure': 'regex matched', 'parent_run_id': student_jid})
        # Step 3: teacher emits metrics
        yield event({'type': 'metrics', 'data': {'run_id': teacher_jid, 'parent_run_id': student_jid}})
        yield DONE

    run = agent_runs.start(session_id, staged_stream())
    try:
        chunks = [c async for c in agent_runs.subscribe(session_id, run)]

        # Transport identity is preserved
        assert run.run_id != student_jid
        assert run.run_id != teacher_jid
        assert agent_runs.get_run_id(session_id) == run.run_id

        # Observational metadata is accurately projected
        assert run.journal_run_id == teacher_jid
        assert run.parent_run_id == student_jid
        assert agent_runs.get_journal_run_id(session_id) == teacher_jid
        assert agent_runs.get_parent_run_id(session_id) == student_jid
    finally:
        agent_runs._RUNS.pop(session_id, None)


@pytest.mark.asyncio
async def test_detached_run_shutdown_preserves_s6_ownership():
    """Detached run shutdown via stop_all_and_wait completes with zero unhandled drains."""
    from src import agent_runs
    session_id = 'wave-detached-shutdown-test'

    gate = asyncio.Event()

    async def hanging_stream():
        yield event({'type': 'metrics', 'data': {'run_id': 'hung-j', 'parent_run_id': None}})
        await gate.wait()
        yield DONE

    run = agent_runs.start(session_id, hanging_stream())
    try:
        assert agent_runs.is_active(session_id)
        pending = await agent_runs.stop_all_and_wait(timeout=2)
        assert pending == 0
        assert not agent_runs.is_active(session_id)
        assert run.status == 'stopped'
    finally:
        gate.set()
        agent_runs._RUNS.pop(session_id, None)
        from src import shutdown
        shutdown.reset()
