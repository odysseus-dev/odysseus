"""S1 F1 regressions. Local fixtures only; E02 can reuse the trace table."""
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_headless_completion_consumers import registered_scheduler_endpoint, _task


def event(payload):
    return 'data: ' + json.dumps(payload) + '\n\n'


def decision(status):
    return event({'type': 'completion_decision', 'data': {'status': status, 'reason': 'test reason'}})


ERROR = 'event: error\ndata: {"error": "private upstream detail"}\n\n'
TRACES = {
    'early_error': [ERROR],
    'partial_error': [event({'delta': 'partial answer'}), ERROR],
    'failed': [event({'delta': 'looks successful'}), decision('failed')],
    'premature': [event({'delta': 'looks successful'})],
    'blocked': [decision('blocked')],
    'exhausted': [event({'type': 'tool_output', 'tool': 'bash', 'output': 'done'}), decision('exhausted'), 'data: [DONE]\n\n'],
    'malformed': ['data: {broken}\n\n'],
}


@pytest.fixture
def install_stream(monkeypatch):
    def install(chunks):
        closed = []
        async def stream(*args, **kwargs):
            try:
                for chunk in chunks:
                    yield chunk
            finally:
                closed.append(True)
        import src.agent_loop as loop
        monkeypatch.setattr(loop, 'stream_agent_loop', stream)
        monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
        monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])
        return closed
    return install


@pytest.mark.parametrize('case', TRACES)
async def test_scheduler_rejects_untrusted_success(case, install_stream, monkeypatch):
    from src.task_scheduler import TaskScheduler
    closed = install_stream(TRACES[case])
    grace = AsyncMock(return_value='Summary: I completed the task.')
    monkeypatch.setattr('src.task_endpoint.task_llm_call_async', grace)
    result = await TaskScheduler(None)._run_agent_loop('http://ep/v1', 'm', _task(), 's')
    assert getattr(getattr(result, 'outcome', None), 'status', None) in {'failed', 'blocked', 'exhausted', 'interrupted'}
    grace.assert_not_awaited()
    assert closed == [True]


@pytest.mark.parametrize('case', TRACES)
async def test_background_drain_retains_non_success(case, install_stream):
    from src.bg_monitor import _drain_agent
    install_stream(TRACES[case])
    sess = SimpleNamespace(endpoint_url='http://ep/v1', model='m', id='s', owner='admin')
    result = await _drain_agent(sess, [])
    assert getattr(result, 'status', None) in {'failed', 'blocked', 'exhausted', 'interrupted'}


@pytest.mark.parametrize('status', ['verified', 'satisfied', 'unverified'])
async def test_successful_answer_preserved(status, install_stream):
    from src.task_scheduler import TaskScheduler
    install_stream([decision(status), event({'type': 'final_response', 'content': 'Useful result.'}), 'data: [DONE]\n\n'])
    assert await TaskScheduler(None)._run_agent_loop('http://ep/v1', 'm', _task(), 's') == 'Useful result.'


@pytest.mark.parametrize('case', ['early_error', 'partial_error', 'failed', 'premature', 'malformed'])
async def test_skill_failure_is_not_judged_or_certified(case, install_stream):
    from services.skills.agent_runner import run_test_job
    install_stream(TRACES[case])
    job = {'status': 'running', 'log': []}
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [],
                           run_arm=AsyncMock(return_value=('', {}, None)), baseline_messages=lambda *a: [],
                           evaluate_run=AsyncMock(return_value={'verdict': 'pass'}), verdict_efficiency=lambda *a: {})
    manager = SimpleNamespace(set_audit=lambda *a, **kw: pytest.fail('Failed execution certified'))
    await run_test_job('key', 'skill', 'md', 'task', 'url', 'model', {}, 'admin', manager, deps=deps)
    assert job['status'] == 'error'
    assert job['verdict']['verdict'] == 'unknown'
    deps.evaluate_run.assert_not_awaited()
    deps.run_arm.assert_not_awaited()


@pytest.mark.parametrize('case,status', [('early_error', 'error'), ('partial_error', 'error'),
    ('failed', 'error'), ('premature', 'error'), ('blocked', 'error'), ('exhausted', 'error'),
    ('verified', 'success'), ('satisfied', 'success'), ('unverified', 'success'),
    ('approval', 'error'), ('cancelled', 'aborted')])
async def test_scheduler_persists_execution_status(case, status, install_stream, monkeypatch):
    import core.database as database
    from src.task_scheduler import TaskScheduler
    chunks = TRACES.get(case, [decision(case), event({'delta': 'Useful result.'})])
    if case == 'approval':
        chunks = [event({'type': 'tool_output', 'tool': 'bash', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'missing'}})]
    elif case == 'cancelled':
        chunks = [event({'type': 'agent_terminal', 'data': {'status': 'stopped'}})]
    install_stream(chunks)
    monkeypatch.setattr('src.settings.get_setting', lambda k, default=None: default)
    monkeypatch.setattr('src.task_scheduler._resolve_task_timezone', lambda *a: 'UTC')
    monkeypatch.setattr('src.tool_index.get_tool_index', lambda: None)
    with database.SessionLocal() as db:
        db.add(database.Session(id='s', owner='admin', name='Outcome session', endpoint_url='http://ep/v1', model='m'))
        db.commit()
        db.add(database.ScheduledTask(id='task', owner='admin', name='Outcome test', status='active',
            task_type='llm', endpoint_url='http://ep/v1', model='m', session_id='s', prompt='Explain this',
            trigger_type='event'))
        db.add(database.TaskRun(id='run', task_id='task', status='queued'))
        db.commit()
    scheduler = TaskScheduler(None)
    delivery = AsyncMock()
    monkeypatch.setattr(scheduler, '_deliver_task_result', delivery)
    monkeypatch.setattr(scheduler, 'add_notification', lambda *a, **k: None)
    monkeypatch.setattr(scheduler, '_log_to_assistant', lambda *a: None)
    await scheduler._execute_task_locked('task', 'run', gate_foreground=False)
    with database.SessionLocal() as db:
        run = db.get(database.TaskRun, 'run')
        assert run.status == status
        if case in {'verified', 'satisfied', 'unverified', 'failed', 'blocked', 'exhausted'}:
            completion = json.loads(run.steps)[0]['data']
            assert completion['status'] == case
            assert completion['reason'] == 'test reason'
        if status != 'success':
            assert run.error and 'private upstream' not in run.error
        else:
            assert run.result == 'Useful result.'
    assert delivery.await_count == (1 if status == 'success' else 0)


@pytest.mark.parametrize('consumer', ['scheduler', 'background', 'skill'])
async def test_stream_cancellation_closes_in_consumer_task(consumer, monkeypatch):
    from src.task_scheduler import TaskScheduler
    from src.bg_monitor import _drain_agent
    from services.skills.agent_runner import run_test_job
    entered = asyncio.Event()
    closed = []
    async def stream(*a, **kw):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield event({'delta': 'unreachable'})
        finally:
            closed.append(asyncio.current_task())
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])
    job = {'status': 'running', 'log': []}
    if consumer == 'scheduler':
        coro = TaskScheduler(None)._run_agent_loop('http://ep/v1', 'm', _task(), 's')
    elif consumer == 'background':
        coro = _drain_agent(SimpleNamespace(endpoint_url='url', model='m', id='s'), [])
    else:
        deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [])
        coro = run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'admin', deps=deps)
    pending = asyncio.create_task(coro)
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert closed == [pending]
    if consumer == 'skill':
        assert job['status'] == 'cancelled'


async def test_skill_exception_after_decision_cannot_be_certified(monkeypatch):
    import src.agent_loop
    from services.skills.agent_runner import run_test_job
    async def stream(*a, **kw):
        yield decision('verified')
        raise RuntimeError('private exception')
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    job = {'status': 'running', 'log': []}
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [], run_arm=AsyncMock())
    await run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'admin', deps=deps)
    assert job['status'] == 'error'
    deps.run_arm.assert_not_awaited()


@pytest.mark.parametrize('prefix', [[], [ERROR]])
async def test_skill_approval_preserves_pause_but_never_overrides_failure(prefix, install_stream):
    from services.skills.agent_runner import run_test_job
    approval = {'kind': 'tool_approval', 'approval_id': 'sealed'}
    closed = install_stream(prefix + [event({'type': 'tool_output', 'tool': 'bash', 'ask_user': approval})])
    job = {'status': 'running', 'log': []}
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [], run_arm=AsyncMock())
    await run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'admin', deps=deps)
    assert job['status'] == ('error' if prefix else 'awaiting_approval')
    if not prefix:
        assert job['approval'] == approval
    deps.run_arm.assert_not_awaited()
    assert closed == [True]


@pytest.mark.parametrize('status', ['verified', 'satisfied', 'unverified'])
async def test_successful_skill_execution_still_evaluates(status, install_stream):
    from services.skills.agent_runner import run_test_job
    install_stream([decision(status), event({'type': 'final_response', 'content': 'Useful result.'})])
    job = {'status': 'running', 'log': []}
    deps = SimpleNamespace(test_jobs={'key': job}, test_messages=lambda *a: [],
        run_arm=AsyncMock(return_value=('baseline', {}, None)), baseline_messages=lambda *a: [],
        evaluate_run=AsyncMock(return_value={'verdict': 'pass'}))
    await run_test_job('key', 'skill', 'md', 'task', 'url', 'm', {}, 'admin', deps=deps)
    assert job['status'] == 'done'
    assert job['verdict']['verdict'] == 'pass'
    assert deps.evaluate_run.await_args.args[2] == 'Useful result.'


@pytest.mark.parametrize('partial', [False, True])
async def test_real_completion_gate_error_is_not_scheduler_success(partial, monkeypatch):
    from src.agent_runtime.completion import with_completion_gate
    from src.task_scheduler import TaskScheduler
    import src.agent_loop
    @with_completion_gate
    async def stream(*a, messages=None, **kw):
        if partial:
            yield event({'delta': 'Partial provider answer.'})
            yield event({'type': 'metrics', 'data': {}})
        yield ERROR
    monkeypatch.setattr(src.agent_loop, 'stream_agent_loop', stream)
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])
    result = await TaskScheduler(None)._run_agent_loop('http://ep/v1', 'm', _task(), 's')
    assert result.outcome.status == 'failed'
    assert result.outcome.scheduler_status == 'error'
