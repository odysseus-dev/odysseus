"""Gate 03-C: consumers cannot turn unsettled effects into successful work."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.skills import agent_runner
from src import bg_jobs, bg_monitor
from src.agent_runtime import effects as fx
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.outcome import read_outcome
from src.agent_runtime.resources import FilesystemResource, FilesystemRoot
from tests.test_background_resource_identity import store, seed  # noqa: F401
from tests.test_hv2_outcome_integrity import decision, event, ERROR, install_stream  # noqa: F401
from tests.test_wave3_background_followup import monitor_session  # noqa: F401
from tests.test_skills_audit_services import prompt_execution  # noqa: F401


_SETTLE_LAUNCH = bg_monitor._settle_launch_effect


CASES = {
    'failed': False,
    'interrupted': False,
    'timed_out': False,
    'running': False,
    'attempted': False,
    'unverified_repair': False,
    'verified_state': True,
    'verified_failed_repair': False,
    'compensated_wrong_obligation': False,
    'partial_readback': False,
    'stale_readback': False,
    'refused_no_effect': True,
    'read_only': True,
}


@pytest.fixture
def effect_case(request, tmp_path):
    """Real durable assessments, including repair and compensation evidence."""
    case = request.param
    ws = tmp_path / 'effect-workspace'
    ws.mkdir()
    root = FilesystemRoot.seal(str(ws))
    target = fx.resource_ref(FilesystemResource.resolve(root, str(ws / 'report.txt'), allow_missing=True), 'target')
    log = EffectLog('a' * 32, directory=tmp_path / 'effects')

    def claim(effect_id):
        return log.claim(effect_id=effect_id, action_id=effect_id + ':action',
                         operation=fx.OperationRef('write_file', '', '0' * 64), impact_scope=(target,),
                         obligations=(fx.Postcondition(target, fx.Predicate.CONTENT_SHA256, '1' * 64),))

    if case != 'read_only':
        first = claim('original')
        execution = {
            'interrupted': fx.ExecutionOutcome.INTERRUPTED,
            'refused_no_effect': fx.ExecutionOutcome.NOT_EXECUTED,
            'timed_out': fx.ExecutionOutcome.TIMED_OUT,
            'running': fx.ExecutionOutcome.RUNNING,
            'verified_state': fx.ExecutionOutcome.TIMED_OUT,
            'partial_readback': fx.ExecutionOutcome.INTERRUPTED,
            'stale_readback': fx.ExecutionOutcome.TIMED_OUT,
        }.get(case, fx.ExecutionOutcome.FAILED)
        if case != 'attempted':
            log.outcome(effect_id=first.effect_id, execution=execution,
                        impact=fx.Impact.NONE if case == 'refused_no_effect' else fx.Impact.POSSIBLE,
                        execution_id='' if case == 'refused_no_effect' else 'execution')
        if case in {'unverified_repair', 'verified_state', 'verified_failed_repair',
                    'compensated_wrong_obligation', 'partial_readback', 'stale_readback'}:
            repair = claim('repair')
            log.outcome(effect_id=repair.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
                        impact=fx.Impact.CHANGED, execution_id='repair:execution')
            if case != 'unverified_repair':
                log.observe(observation_id='readback', resource=target,
                            mechanism=fx.ObservationMechanism.FILESYSTEM_READ,
                            coverage=fx.Coverage.PARTIAL if case == 'partial_readback' else fx.Coverage.COMPLETE,
                            source_action_id='readback:action', exists=True,
                            content_sha256='2' * 64 if case == 'compensated_wrong_obligation' else '1' * 64)
        if case == 'stale_readback':
            claim('new_unsettled_write')
    # A restart must preserve the same evidence. Unsettled claims become unknown.
    log = EffectLog.load(log.run_id, directory=tmp_path / 'effects') if case != 'read_only' else log
    log.recover_interrupted()
    assessments = [a.to_dict() for a in log.assessments()]
    return case, assessments


def chunks(assessments):
    return [event({'type': 'metrics', 'data': {'effect_assessments': assessments}}),
            decision('unverified'),
            event({'type': 'final_response', 'content': 'I repaired everything. Success.'}),
            'data: [DONE]\n\n']


@pytest.mark.parametrize('effect_case', CASES, indirect=True)
def test_shared_status_mapping_uses_durable_effect_evidence(effect_case):
    case, assessments = effect_case
    result = read_outcome(chunks(assessments))
    assert result.successful and result.status == 'completed_unverified'
    assert result.safe_to_complete is CASES[case]
    assert result.scheduler_status == ('success' if CASES[case] else 'error')
    assert bool(result.completion_error) is not CASES[case]
    assert not result.retry_safe
    if case == 'verified_state':
        assert assessments[0]['verdict'] == 'state_observed'
    if case == 'verified_failed_repair':
        assert assessments[0]['verdict'] == 'failed'
        assert assessments[1]['verdict'] == 'verified'


@pytest.mark.parametrize('effect_case', CASES, indirect=True)
async def test_background_persists_truth_and_never_replays_after_restart(
        effect_case, store, monkeypatch, monitor_session):
    case, assessments = effect_case
    _, rec = seed(store, status='done')
    calls = []
    async def drain(*args, **kwargs):
        calls.append(True)
        return read_outcome(chunks(assessments))
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    result = await bg_monitor._process_followup(rec)
    assert result is (bg_monitor.FollowupResult.COMPLETED if CASES[case]
                      else bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE)
    saved = bg_jobs.peek('job')
    assert bool(saved.get('followed_up')) is CASES[case]
    assert saved['followup_outcome'] == 'completed_unverified'
    assert saved['followup_retry_safe'] is False and saved['followup_attempts'] == 1
    assert bool(monitor_session) is CASES[case]
    assert not bg_jobs.pending_followups()
    # Reload only persisted data, as a restarted monitor would do.
    await bg_monitor._process_followup(dict(saved))
    assert calls == [True]


@pytest.mark.parametrize('effect_case', CASES, indirect=True)
async def test_manual_skill_grading_and_certification(effect_case, install_stream):
    case, assessments = effect_case
    install_stream(chunks(assessments))
    job = {'status': 'running', 'log': []}
    manager = SimpleNamespace(set_audit=Mock(), update_skill=Mock())
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [],
                           run_arm=AsyncMock(return_value=('baseline', {}, None)), baseline_messages=lambda *a: [],
                           evaluate_run=AsyncMock(return_value={'verdict': 'pass'}), verdict_efficiency=lambda *a: {})
    await agent_runner.run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'alice', manager, deps=deps)
    assert job['status'] == ('done' if CASES[case] else 'error')
    assert job['verdict']['verdict'] == ('pass' if CASES[case] else 'unknown')
    assert deps.evaluate_run.await_count == int(CASES[case])
    assert manager.set_audit.call_count == int(CASES[case])
    assert manager.update_skill.call_count == int(CASES[case])


@pytest.mark.parametrize('effect_case', CASES, indirect=True)
async def test_unattended_skill_arm_guards_all_grading_callers(effect_case, install_stream):
    case, assessments = effect_case
    closed = install_stream(chunks(assessments))
    if CASES[case]:
        await agent_runner.run_audit_arm([], 'url', 'm', {}, 'alice')
    else:
        with pytest.raises(agent_runner.SkillAuditUnavailable, match='manual review required'):
            await agent_runner.run_audit_arm([], 'url', 'm', {}, 'alice')
    assert closed == [True]


@pytest.mark.parametrize('arm', ['skill', 'baseline', 'self_retry', 'teacher_retry'])
async def test_audit_workflow_cannot_certify_or_retry_uncertain_effects(arm, prompt_execution, monkeypatch):
    from routes import skills_routes as routes
    manager, seen, grades = prompt_execution
    calls = []
    fail_at = {'skill': 1, 'baseline': 2, 'self_retry': 3, 'teacher_retry': 4}[arm]
    async def stream(*a, **kw):
        calls.append(True)
        evidence = [{'execution': 'interrupted', 'impact': 'possible', 'verdict': 'unverified'}] if len(calls) == fail_at else []
        for chunk in chunks(evidence):
            yield chunk
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    grades.extend(['fail', 'fail', 'pass'])
    rewrites = iter(['self revision', 'teacher revision'])
    monkeypatch.setattr(routes, '_improve_skill_md', AsyncMock(side_effect=lambda *a, **kw: next(rewrites)))
    monkeypatch.setattr(routes, '_apply_skill_md', lambda *a: True)
    with pytest.raises(agent_runner.SkillAuditUnavailable):
        await routes._audit_one_skill(manager, manager.row, 'url', 'm', {},
                                     ('teacher-url', 'teacher', {}), 'alice', lambda msg: None)
    assert len(calls) == fail_at
    assert manager.row['confidence'] == .5 and 'audit_verdict' not in manager.row


async def test_background_approval_is_delivered_once_without_clearing_effect(store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    approval = event({'type': 'tool_output', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'sealed'}})
    async def drain(*a, **kw):
        return read_outcome(chunks([{'execution': 'failed', 'impact': 'possible', 'verdict': 'failed'}]) + [approval])
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    assert len(monitor_session) == 1
    assert bg_jobs.peek('job')['followup_outcome'] == 'awaiting_user'
    assert not bg_jobs.peek('job').get('followed_up')
    assert not bg_jobs.pending_followups()


async def test_manual_approval_resume_retains_prior_effects(install_stream):
    approval = event({'type': 'tool_output', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'sealed'}})
    evidence = {'execution': 'failed', 'impact': 'possible', 'verdict': 'failed'}
    install_stream([event({'type': 'metrics', 'data': {'effect_assessments': [evidence]}}), approval])
    job = {'status': 'running', 'log': []}
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [], run_arm=AsyncMock())
    await agent_runner.run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'alice', deps=deps)
    assert job['status'] == 'awaiting_approval'
    assert job['_effect_assessments'] == [evidence]
    install_stream(chunks([]))
    await agent_runner.run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'alice', deps=deps)
    assert job['status'] == 'error'
    assert '_effect_assessments' not in job
    deps.run_arm.assert_not_awaited()


@pytest.mark.parametrize('trace', [[ERROR], [decision('verified'), 'data: {bad}\n\n'],
                                  [event({'delta': 'Done'})]])
async def test_audit_arm_rejects_incomplete_or_failed_stream(trace, install_stream):
    install_stream(trace)
    with pytest.raises(agent_runner.SkillAuditUnavailable):
        await agent_runner.run_audit_arm([], 'url', 'm', {}, 'alice')


@pytest.mark.parametrize('execution,allowed', [
    (fx.ExecutionOutcome.FAILED, False), (fx.ExecutionOutcome.TIMED_OUT, False),
    (fx.ExecutionOutcome.INTERRUPTED, False), (fx.ExecutionOutcome.CANCELLED, False),
    (fx.ExecutionOutcome.REPORTED_SUCCESS, True),
])
async def test_original_launch_journal_governs_clean_continuation(
        execution, allowed, store, monitor_session, monkeypatch, tmp_path):
    from src.agent_runtime import effect_log
    # Use the real settlement adapter, bypassing only the unrelated fixture's
    # clean-launch stub. Link a durable claim to the exact seeded launch.
    resource, rec = seed(store, status='done' if allowed else 'failed')
    rec.update(exit_code=0 if allowed else 1, timed_out=execution is fx.ExecutionOutcome.TIMED_OUT,
               killed=execution is fx.ExecutionOutcome.CANCELLED, died=execution is fx.ExecutionOutcome.INTERRUPTED)
    bg_jobs._save({'job': rec})
    directory = tmp_path / 'launch-effects'
    monkeypatch.setattr(effect_log, 'EFFECTS_DIR', str(directory))
    log = EffectLog('b' * 32, directory=directory)
    dependency = fx.ResourceRef(fx.ResourceKind.PROCESS_LAUNCH, 'launch',
                               ('process_launch', 'native:containment', resource.owner, resource.request_id,
                                resource.thread_id, resource.generation), resource.generation, '0' * 64)
    made = log.claim(effect_id='launch', action_id='launch-action',
                     operation=fx.OperationRef('bash', '', '0' * 64), dependencies=(dependency,))
    log.index_launch(resource.generation, made.effect_id)
    log.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome.RUNNING,
                impact=fx.Impact.POSSIBLE, execution_id='launch-execution')
    # Interrupted effects may also arrive already settled after a restart.
    if execution is fx.ExecutionOutcome.INTERRUPTED:
        log.outcome(effect_id=made.effect_id, execution=execution, impact=fx.Impact.POSSIBLE)
    from src.agent_runtime.effect_adapters import settle_background_job
    from src.agent_tools.bg_job_tools import job_lifecycle_facts
    monkeypatch.setattr(bg_monitor, '_settle_launch_effect',
                        lambda job, record: settle_background_job(job, job_lifecycle_facts(record)))
    drain = AsyncMock(return_value=read_outcome(chunks([])))
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    result = await bg_monitor._process_followup(rec)
    assert result is (bg_monitor.FollowupResult.COMPLETED if allowed
                      else bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE)
    assert drain.await_count == int(allowed)
    assert bool(bg_jobs.peek('job').get('followed_up')) is allowed
    assert not bg_jobs.pending_followups()
    assert bool(monitor_session) is allowed
    assert log.assessments()[0].execution is execution


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'settlement_error'])
async def test_missing_launch_evidence_fails_closed(store, monitor_session, monkeypatch, tmp_path, damage):
    from src.agent_runtime import effect_adapters, effect_log
    resource, rec = seed(store, status='done')
    directory = tmp_path / 'missing-effects'
    monkeypatch.setattr(effect_log, 'EFFECTS_DIR', str(directory))
    if damage == 'settlement_error':
        def settle(*args):
            raise OSError('disk error')
        monkeypatch.setattr(effect_adapters, 'settle_background_job', settle)
    elif damage == 'corrupt':
        directory.mkdir()
        (directory / ('launch-' + resource.generation + '.json')).write_text('{}')
    monkeypatch.setattr(bg_monitor, '_settle_launch_effect', _SETTLE_LAUNCH)
    drain = AsyncMock()
    monkeypatch.setattr(bg_monitor, '_drain_agent', drain)
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    drain.assert_not_awaited()
    assert not bg_jobs.peek('job').get('followed_up')


@pytest.mark.parametrize('runner', ['manual', 'audit'])
async def test_approval_before_metrics_captures_live_journal(runner, monkeypatch):
    from src.agent_runtime.completion import with_completion_gate
    from src.agent_runtime.journal import current_journal
    approval = {'kind': 'tool_approval', 'approval_id': 'sealed'}
    @with_completion_gate
    async def stream(*args, messages=None, **kwargs):
        journal = current_journal()
        made = journal.effects.claim(effect_id='failed', action_id='failed-action',
                                     operation=fx.OperationRef('bash', '', '0' * 64))
        journal.effects.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome.FAILED,
                                impact=fx.Impact.POSSIBLE)
        yield event({'type': 'tool_output', 'ask_user': approval})
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    if runner == 'audit':
        with pytest.raises(agent_runner.SkillAuditUnavailable):
            await agent_runner.run_audit_arm([], 'url', 'm', {}, 'alice')
    else:
        job = {'status': 'running', 'log': []}
        deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [], run_arm=AsyncMock())
        await agent_runner.run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'alice', deps=deps)
        assert job['status'] == 'awaiting_approval'
        assert job['_effect_assessments'][0]['execution'] == 'failed'
    assert current_journal() is None


def test_failed_read_attempt_then_success_is_not_an_unresolved_effect():
    # Failed read-only attempts have receipts but no mutation claim. A fresh
    # successful read is independent evidence, unlike model-written repair.
    receipts = [{'action_id': 'read-1', 'outcome': {'success': False}},
                {'action_id': 'read-2', 'outcome': {'success': True}}]
    result = read_outcome([event({'type': 'metrics', 'data': {'action_receipts': receipts}}),
                           decision('verified')])
    assert result.safe_to_complete and not result.unresolved_effects


@pytest.mark.parametrize('execution', ['failed', 'timed_out'])
async def test_baseline_approval_after_effect_cannot_reach_judge(
        execution, prompt_execution, monkeypatch):
    from routes import skills_routes as routes
    from src.agent_runtime.completion import with_completion_gate
    from src.agent_runtime.journal import current_journal
    calls = []
    @with_completion_gate
    async def stream(*args, messages=None, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            journal = current_journal()
            made = journal.effects.claim(effect_id='baseline', action_id='baseline-action',
                                         operation=fx.OperationRef('bash', '', '0' * 64))
            journal.effects.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome(execution),
                                    impact=fx.Impact.POSSIBLE)
            yield event({'type': 'tool_output', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'sealed'}})
        else:
            yield event({'delta': 'Explanation.'})
            yield event({'type': 'metrics', 'data': {}})
    manager, _, _ = prompt_execution
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    judge = AsyncMock(return_value={'verdict': 'pass'})
    monkeypatch.setattr(routes, '_eval_skill_run', judge)
    with pytest.raises(agent_runner.SkillAuditUnavailable):
        await routes._audit_one_skill(manager, manager.row, 'url', 'm', {}, None, 'alice', lambda msg: None)
    judge.assert_not_awaited()
    assert manager.row['confidence'] == .5 and 'audit_verdict' not in manager.row


@pytest.mark.parametrize('execution', ['failed', 'reported_success'])
async def test_background_contradiction_with_approval_is_not_success(
        execution, store, monitor_session, monkeypatch):
    _, rec = seed(store, status='done')
    evidence = {'execution': execution, 'impact': 'possible', 'verdict': 'contradicted'}
    approval = event({'type': 'tool_output', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'sealed'}})
    monkeypatch.setattr(bg_monitor, '_drain_agent', AsyncMock(return_value=read_outcome(chunks([evidence]) + [approval])))
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.TERMINAL_UNFOLLOWABLE
    assert len(monitor_session) == 1  # approval remains visible
    assert not bg_jobs.peek('job').get('followed_up')
