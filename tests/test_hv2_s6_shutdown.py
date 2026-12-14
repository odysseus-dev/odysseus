"""Deterministic S6 ownership tests. No provider or external service calls."""
import asyncio

import pytest

from src import agent_runs, shutdown
from src.task_scheduler import TaskScheduler
from tests.test_task_scheduler_cancel import scheduler_db  # noqa: F401  (fixture)

DONE = 'data: [DONE]\n\n'
LATE = 'data: {"delta":"late success"}\n\n'


@pytest.fixture(autouse=True)
async def isolated_runs(monkeypatch):
    shutdown.reset()
    monkeypatch.setattr(agent_runs, '_RUNS', {})
    yield
    tasks = [t for r in agent_runs._RUNS.values() for t in (r.task, r.evict_task) if t]
    for task in tasks:
        if not task.done():
            task.cancel()
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        shutdown.reset()


async def test_stop_rejects_late_events_from_cancellation_suppressing_stream():
    entered = asyncio.Event()

    async def stream():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            yield LATE
            yield DONE

    run = agent_runs.start('late', stream())
    await entered.wait()
    assert agent_runs.stop('late', run.run_id)
    await run.task
    assert run.status == 'stopped'
    assert run.buffer == []


async def test_stop_cleanup_error_retains_frozen_error_terminal_contract():
    entered = asyncio.Event()

    async def stream():
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError('late backend failure')
        yield DONE

    run = agent_runs.start('late-error', stream())
    await entered.wait()
    agent_runs.stop('late-error', run.run_id)
    await run.task
    assert run.status == 'error'
    assert run.buffer[-1] == DONE
    assert run.buffer[0].startswith('event: error')
    assert 'late backend failure' not in ''.join(run.buffer)


@pytest.mark.parametrize('prestart', [True, False])
async def test_shutdown_before_response_closes_owned_iterator(prestart):
    entered = asyncio.Event()
    closed = []

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            entered.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.append(True)

    run = agent_runs.start('pending', Stream())
    if not prestart:
        await entered.wait()
    assert await agent_runs.stop_all_and_wait(timeout=1) == 0
    assert closed == [True]
    assert run.status == 'stopped'
    assert [e async for e in agent_runs.subscribe('pending', run)] == []
    assert await agent_runs.stop_all_and_wait(timeout=0) == 0
    assert run.evict_task is None or run.evict_task.done()


async def test_shutdown_timeout_keeps_cleanup_owned_and_terminal():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def stream():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            calls.append('saved')
        yield DONE

    run = agent_runs.start('blocked-save', stream())
    await entered.wait()
    try:
        assert await agent_runs.stop_all_and_wait(timeout=0.01) == 1
        await cleaning.wait()
        assert run.status == 'stopped'
        assert run.subscribers_woken
        assert not run.task.done()
        assert await agent_runs.stop_all_and_wait(timeout=0) == 1
        assert run.task.cancelling() == 1
        release.set()
        await run.task
        assert calls == ['saved']
        assert run.buffer == []
    finally:
        release.set()


async def test_shutdown_preserves_completed_run_and_blocks_new_execution():
    async def complete():
        yield DONE

    run = agent_runs.start('finished', complete())
    await run.task
    assert await agent_runs.stop_all_and_wait(timeout=1) == 0
    assert run.status == 'done'
    assert run.buffer == [DONE]
    entered = []

    async def late():
        entered.append(True)
        yield DONE

    late_run = agent_runs.start('new', late())
    await late_run.task
    assert late_run.status == 'stopped'
    assert late_run.buffer == entered == []


@pytest.mark.parametrize('immediate', [True, False])
async def test_scheduler_stop_owns_dispatched_execution(scheduler_db, tmp_path, monkeypatch, immediate):
    session_local, ScheduledTask, TaskRun = scheduler_db
    with session_local() as db:
        db.add(ScheduledTask(id='fixture', owner='alice', name='Fixture', task_type='llm'))
        db.commit()
    scheduler = TaskScheduler(None)
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def work(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(scheduler, '_execute_task_locked', work)
    monkeypatch.setattr(scheduler, '_task_needs_model_slot', lambda _: False)
    try:
        assert await scheduler.run_task_now('fixture')
        if not immediate:
            await entered.wait()
        await scheduler.stop()
        assert not any(not t.done() for t in scheduler._task_handles.values())
        assert not scheduler._executing
        assert not entered.is_set() or cleaned.is_set()
        assert await scheduler.run_task_now('fixture') is False
    finally:
        for task in list(scheduler._task_handles.values()):
            task.cancel()
        await asyncio.gather(*scheduler._task_handles.values(), return_exceptions=True)


async def test_chained_dispatch_cannot_start_after_stop(monkeypatch):
    scheduler = TaskScheduler(None)
    calls = []

    async def execute(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(scheduler, '_execute_task', execute)
    await scheduler.stop()
    await scheduler._run_chained('child')
    assert calls == []


async def test_runtime_shutdown_stops_producers_and_waits_for_active_work():
    events = []
    entered = asyncio.Event()

    async def producer():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append('producer-closed')

    class Owner:
        async def stop(self, timeout=10):
            events.append('scheduler-stopped')
            return 0

        async def shutdown(self, timeout=10):
            events.append('research-stopped')
            return 0

    task = asyncio.create_task(producer())
    await entered.wait()
    try:
        assert await shutdown.stop_runtime(scheduler=Owner(), research_handler=Owner(),
            startup_tasks=[task], timeout=1) == 0
        assert task.done()
        assert set(events) == {'producer-closed', 'scheduler-stopped', 'research-stopped'}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_signal_flag_eof_is_interrupted_even_before_cancel_task_runs():
    async def stream():
        shutdown.request_shutdown()
        if False:
            yield DONE

    run = agent_runs.start('signal-race', stream())
    await run.task
    assert run.status == 'stopped'
    assert run.buffer == []


@pytest.mark.parametrize('streaming', [False, True])
async def test_shutdown_closes_provider_through_real_agent_forwarder(monkeypatch, streaming):
    from src import llm_core
    from src.agent_runtime.authority import RequestAuthority
    from routes.chat_routes import _stream_agent_with_execution_bridge
    entered, closed = asyncio.Event(), asyncio.Event()

    async def provider(*args, **kwargs):
        try:
            if streaming:
                yield 'data: {"delta":"partial"}\n\n'
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    run = agent_runs.start('provider', _stream_agent_with_execution_bridge(
        None, 'http://unused.invalid/v1', 'fixture', [{'role': 'user', 'content': 'hello'}],
        max_tokens=256, max_rounds=2, max_tool_calls=0, context_length=4096,
        owner='alice', session_id='provider',
        request_authority=RequestAuthority.empty(owner='alice', session_id='provider')))
    await asyncio.wait_for(entered.wait(), 2)
    assert await agent_runs.stop_all_and_wait(timeout=2) == 0
    assert closed.is_set()
    assert run.status == 'stopped'
    assert DONE not in run.buffer


async def test_shutdown_partial_write_uses_existing_effect_log(tmp_path, monkeypatch):
    import importlib
    import json
    from src import tool_execution
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.agent_runtime.effect_log import EffectLog
    from src.agent_runtime.effects import ExecutionOutcome
    from src.agent_runtime.journal import ActionJournal, bind_journal
    from src.agent_runtime.tool_task import ToolTask
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / 'effects')
    authority = RequestAuthority('s6', 'alice', 'partial', str(workspace), (OperationGrant('write_file'),))
    mutated = asyncio.Event()
    calls = []

    async def partial_write(content, context):
        calls.append(1)
        (workspace / 'a.txt').write_text('partial effect')
        mutated.set()
        await asyncio.Event().wait()

    monkeypatch.setitem(importlib.import_module('src.agent_tools').TOOL_HANDLERS, 'write_file', partial_write)
    monkeypatch.setattr(tool_execution, '_owner_is_admin', lambda _: True)

    async def dispatch(progress):
        return await tool_execution.execute_tool_block(
            ToolBlock('write_file', json.dumps({'path': 'a.txt', 'content': 'requested complete effect'})),
            owner='alice', session_id='partial', workspace=str(workspace), request_authority=authority,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=False))

    async def stream():
        with bind_journal(journal):
            async with ToolTask(dispatch) as tool:
                while await tool.next_progress() is not None:
                    pass
                await tool.result()
        yield DONE

    run = agent_runs.start('partial', stream())
    await asyncio.wait_for(mutated.wait(), 2)
    assert await agent_runs.stop_all_and_wait(timeout=2) == 0
    assert await agent_runs.stop_all_and_wait(timeout=0) == 0
    assert calls == [1]
    assert (workspace / 'a.txt').read_text() == 'partial effect'
    assessment, = journal.effects.assessments()
    assert assessment.execution is ExecutionOutcome.CANCELLED
    assert assessment.unresolved_impact
    assert EffectLog.load(journal.run_id, directory=tmp_path / 'effects').history().outcomes[-1].execution is ExecutionOutcome.CANCELLED
    assert run.status == 'stopped'
    assert DONE not in run.buffer


async def test_shutdown_reaps_real_native_process_tree_and_preserves_bystander(tmp_path, monkeypatch):
    import json
    import os
    import shlex
    import sys
    from src import containment, tool_execution
    from src.agent_runtime import process_resources
    from src.agent_runtime.authority import OperationGrant, RequestAuthority
    from src.agent_runtime.journal import ActionJournal, bind_journal
    from src.agent_runtime.effect_log import EffectLog
    from src.agent_runtime.tool_task import ToolTask
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    from tests.test_c5_integrated_runtime import _is_pid_alive
    monkeypatch.setattr(process_resources, '_LAUNCH_DIR', tmp_path / 'launches')
    monkeypatch.setattr(containment, '_store_path', lambda: tmp_path / 'grants.json')
    monkeypatch.setattr(containment, 'CONTAINMENT_MODE', containment.MODE_REPORT_ONLY)
    monkeypatch.setattr(containment, 'MECHANISMS', tuple(m for m in containment.MECHANISMS if m.name == 'process_group'))
    monkeypatch.setattr(tool_execution, '_owner_is_admin', lambda _: True)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    marker = workspace / 'pids.json'
    code = ('import os,sys,subprocess,time,json,pathlib; '
            'child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"]); '
            'pending=pathlib.Path("pids.tmp"); pending.write_text(json.dumps([os.getpid(),child.pid])); '
            'pending.replace("pids.json"); time.sleep(60)')
    from pathlib import Path
    command = f'{shlex.quote(str(Path(sys.executable).resolve()))} -c {shlex.quote(code)}'
    authority = RequestAuthority('s6-process', 'alice', 'native', str(workspace), (OperationGrant('bash'),))
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / 'effects')

    results = []

    async def dispatch(progress):
        result = await tool_execution.execute_tool_block(
            ToolBlock('bash', command), owner='alice', session_id='native',
            workspace=str(workspace), request_authority=authority, progress_cb=progress,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=False))
        results.append(result)
        return result

    async def stream():
        with bind_journal(journal):
            async with ToolTask(dispatch) as tool:
                while await tool.next_progress() is not None:
                    pass
                await tool.result()
        yield DONE

    bystander = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import time; time.sleep(60)')
    run = agent_runs.start('native', stream())
    try:
        async def launched():
            while not marker.exists():
                if run.task.done():
                    pytest.fail(f'Native producer exited before starting: {results}')
                await asyncio.sleep(0.01)
        await asyncio.wait_for(launched(), 5)
        pids = json.loads(marker.read_text())
        assert all(_is_pid_alive(pid) for pid in pids)
        assert await agent_runs.stop_all_and_wait(timeout=5) == 0
        assert not any(_is_pid_alive(pid) for pid in pids)
        assert bystander.returncode is None and _is_pid_alive(bystander.pid)
        assert run.status == 'stopped'
        assert DONE not in run.buffer
    finally:
        if bystander.returncode is None:
            bystander.kill()
        await bystander.wait()


@pytest.mark.parametrize(('signum_name', 'mode'), [('SIGTERM', 'runtime'), ('SIGINT', 'runtime'), ('SIGTERM', 'mcp')])
def test_real_application_signal_stops_work_before_uvicorn_wait(tmp_path, signum_name, mode):
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path
    from tests.test_c5_integrated_runtime import _is_pid_alive
    log_path = tmp_path / 'server.log'
    with log_path.open('w') as log:
        server = subprocess.Popen([sys.executable, '-m', 'tests.manual_hv2_s6_shutdown_smoke', str(tmp_path), mode],
                                  stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while not (tmp_path / 'ready').exists():
                assert server.poll() is None, log_path.read_text()
                assert time.monotonic() < deadline, log_path.read_text()
                time.sleep(0.02)
            server.send_signal(getattr(signal, signum_name))
            server.wait(timeout=12)
            expected = (('tool-closed', 'provider-closed', 'producer-closed', 'transports-closed')
                        if mode == 'runtime' else ('mcp-registration-closed', 'transports-closed'))
            for name in expected:
                assert (tmp_path / name).exists(), log_path.read_text()
            if mode == 'runtime':
                assert not _is_pid_alive(int((tmp_path / 'child.pid').read_text()))
            else:
                assert not (tmp_path / 'mcp-connected').exists(), log_path.read_text()
            assert 'Application shutdown complete' in log_path.read_text()
        finally:
            if server.poll() is None:
                server.kill()
            server.wait(timeout=5)
            marker = tmp_path / 'child.pid'
            if marker.exists() and _is_pid_alive(int(marker.read_text())):
                os.kill(int(marker.read_text()), signal.SIGKILL)


@pytest.mark.parametrize('queued', [False, True])
async def test_scheduler_shutdown_persists_aborted_and_never_delivers_late_success(scheduler_db, tmp_path, monkeypatch, queued):
    session_local, ScheduledTask, TaskRun = scheduler_db
    monkeypatch.setenv('BACKGROUND_TASK_FOREGROUND_GATE', 'false')
    with session_local() as db:
        db.add(ScheduledTask(id='late-task', owner='alice', name='Late fixture', task_type='action',
                             action='fixture', schedule='once'))
        db.commit()
    scheduler = TaskScheduler(None)
    entered, cleaned = asyncio.Event(), asyncio.Event()
    delivered = []

    async def action(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaned.set()
            return 'late success', True

    async def deliver(*args, **kwargs):
        delivered.append(True)

    monkeypatch.setattr(scheduler, '_execute_action', action)
    monkeypatch.setattr(scheduler, '_deliver_task_result', deliver)
    monkeypatch.setattr(scheduler, '_task_needs_model_slot', lambda _: queued)
    if queued:
        await scheduler._run_semaphore.acquire()
    try:
        assert await scheduler.run_task_now('late-task')
        if queued:
            await asyncio.sleep(0)
        else:
            await asyncio.wait_for(entered.wait(), 2)
        assert await scheduler.stop(timeout=2) == 0
        assert await scheduler.stop(timeout=0) == 0
        assert not scheduler._task_handles and not scheduler._owned_tasks
        with session_local() as db:
            record = db.query(TaskRun).one()
            assert record.status == 'aborted'
            assert record.finished_at is not None
        assert not delivered
        assert queued or cleaned.is_set()
    finally:
        if queued:
            scheduler._run_semaphore.release()


async def test_forced_duplicate_scheduler_runs_remain_owned_until_cleanup(scheduler_db, tmp_path, monkeypatch):
    scheduler = TaskScheduler(None)
    entered = asyncio.Queue()
    cleaned = []

    async def execute(*args, **kwargs):
        await entered.put(asyncio.current_task())
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(asyncio.current_task())

    monkeypatch.setattr(scheduler, '_execute_task_locked', execute)
    for _ in range(2):
        assert await scheduler.run_task_now('forced', force=True)
    handles = [await asyncio.wait_for(entered.get(), 2) for _ in range(2)]
    assert await scheduler.stop(timeout=2) == 0
    assert set(cleaned) == set(handles)
    assert all(handle.done() for handle in handles)


async def test_scheduler_restart_waits_for_owned_shutdown_cleanup(scheduler_db, tmp_path, monkeypatch):
    session_local, ScheduledTask, TaskRun = scheduler_db
    with session_local() as db:
        db.add(ScheduledTask(id='held', owner='alice', name='Held', task_type='action', action='fixture'))
        db.commit()
    scheduler = TaskScheduler(None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            await release.wait()

    monkeypatch.setattr(scheduler, '_execute_task_locked', execute)
    async with asyncio.timeout(5):
        await scheduler.start()
        loop_task = scheduler._task
        await scheduler.start()
        assert scheduler._task is loop_task
        try:
            assert await scheduler.run_task_now('held', force=True)
            await entered.wait()
            assert await scheduler.stop(timeout=0) >= 1
            with pytest.raises(RuntimeError, match='prior execution cleanup'):
                await scheduler.start()
            with session_local() as db:
                assert db.query(TaskRun).one().status == 'queued'
        finally:
            release.set()
            assert await scheduler.stop(timeout=2) == 0
        await scheduler.start()
        try:
            assert scheduler._task is not loop_task
            with session_local() as db:
                record = db.query(TaskRun).one()
                assert record.status == 'aborted' and record.finished_at is not None
        finally:
            assert await scheduler.stop(timeout=2) == 0


async def test_approval_pause_stays_awaiting_user_through_shutdown(tmp_path):
    import json
    from src.agent_runtime.authority import RequestAuthority
    from src.agent_runtime.outcome import read_outcome
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import capabilities_for_action
    store = ToolApprovalStore()
    authority = RequestAuthority('s6-approval', 'alice', 'approval', str(tmp_path), ())
    content = 'a.txt\nprotected'
    record = store.create(owner='alice', session_id='approval', origin_run_id='pending',
        tool_name='write_file', content=content, workspace=str(tmp_path), request_authority=authority,
        external_untrusted_context_seen=True, capabilities=capabilities_for_action('write_file', content))
    card = {'kind': 'tool_approval', 'approval_id': record.approval_id}

    async def stream():
        yield 'data: ' + json.dumps({'type': 'tool_output', 'tool': 'write_file', 'ask_user': card}) + '\n\n'
        yield DONE

    run = agent_runs.start('approval', stream())
    await run.task
    assert await agent_runs.stop_all_and_wait(timeout=1) == 0
    outcome = read_outcome(run.buffer)
    assert outcome.status == 'awaiting_user'
    assert not outcome.successful and not outcome.retry_safe
    assert store.consume(record.approval_id, owner='mallory', session_id='approval', decision='approve') is None
    assert store.consume(record.approval_id, owner='alice', session_id='approval', decision='approve') is not None
    assert not (tmp_path / 'a.txt').exists()


async def test_resource_close_deadline_does_not_wait_for_suppressed_cancellation():
    release, entered, cancelling = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelling.set()
            await release.wait()

    try:
        assert await shutdown.close_resource(close(), timeout=0.01) is False
        assert entered.is_set()
        await asyncio.wait_for(cancelling.wait(), 1)
    finally:
        release.set()
        await asyncio.sleep(0)


async def test_normal_and_forced_prestart_shutdown_clears_membership():
    scheduler = TaskScheduler(None)
    assert await scheduler.run_task_now('overlap')
    assert await scheduler.run_task_now('overlap', force=True)
    assert await scheduler.stop(timeout=1) == 0
    assert not scheduler._executing
    assert not scheduler._task_handles
    assert not scheduler._owned_tasks


async def test_chat_shutdown_rejection_does_not_consume_pending_approval(monkeypatch):
    from fastapi import HTTPException
    from routes import chat_routes
    from src.tool_capabilities import capabilities_for_action
    from src.tool_approvals import ToolApprovalStore
    from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest
    store = ToolApprovalStore()
    monkeypatch.setattr(chat_routes, 'tool_approval_store', store)
    monkeypatch.setattr(chat_routes, '_active_streams', {})
    endpoint = _chat_stream_endpoint(monkeypatch, 'agent', {})
    content = 'printf approved'
    pending = store.create(owner='alice', session_id='session-1', origin_run_id='pending', tool_name='bash',
        content=content, workspace=None, external_untrusted_context_seen=True,
        capabilities=capabilities_for_action('bash', content))
    request = _RouteRequest('agent')
    request._form.update(tool_approval_id=pending.approval_id, tool_approval_decision='approve')
    with pytest.raises(HTTPException) as failure:
        shutdown.request_shutdown()
        await endpoint(request)
    assert failure.value.status_code == 503
    assert store.peek(pending.approval_id) is pending


async def test_direct_foreground_stream_observes_shutdown_while_provider_is_blocked(monkeypatch):
    from routes import chat_routes
    from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest
    entered, closed = asyncio.Event(), asyncio.Event()
    endpoint = _chat_stream_endpoint(monkeypatch, 'agent', {})

    async def provider(*args, **kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield DONE
        finally:
            closed.set()

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', provider)
    monkeypatch.setattr(chat_routes, '_active_streams', {})
    response = await endpoint(_RouteRequest('agent'))

    async def drain():
        async def send(message):
            pass
        await response.stream_response(send)

    consumer = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        shutdown.request_shutdown()
        done, _ = await asyncio.wait({consumer}, timeout=1)
        assert done, 'Request-owned provider never observed shutdown before its next chunk'
        assert consumer.cancelled()
        assert closed.is_set()
    finally:
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.parametrize('spec_version', ['2.0', '2.4'])
async def test_direct_shutdown_closes_provider_when_asgi_send_is_blocked(monkeypatch, spec_version):
    from routes import chat_routes
    from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest
    sending, closed = asyncio.Event(), asyncio.Event()
    endpoint = _chat_stream_endpoint(monkeypatch, 'agent', {})

    async def provider(*args, **kwargs):
        try:
            yield 'data: {"delta":"blocked-send-marker"}\n\n'
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def send(message):
        if b'blocked-send-marker' in message.get('body', b''):
            sending.set()
            await asyncio.Event().wait()

    async def receive():
        await asyncio.Event().wait()

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', provider)
    monkeypatch.setattr(chat_routes, '_active_streams', {})
    response = await endpoint(_RouteRequest('agent'))
    consumer = asyncio.create_task(response({'type': 'http', 'asgi': {'spec_version': spec_version}}, receive, send))
    try:
        await asyncio.wait_for(sending.wait(), 2)
        shutdown.request_shutdown()
        done, _ = await asyncio.wait({consumer}, timeout=1)
        assert done, 'ASGI response did not exit on shutdown'
        assert closed.is_set(), 'Provider was left open at the ASGI send boundary'
        assert not chat_routes._active_streams
    finally:
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await response.body_iterator.aclose()


@pytest.mark.parametrize('spec_version', ['2.0', '2.4'])
async def test_direct_shutdown_awaits_async_provider_finalizer(monkeypatch, spec_version):
    from routes import chat_routes
    from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest
    entered, closing, release, closed = (asyncio.Event() for _ in range(4))
    endpoint = _chat_stream_endpoint(monkeypatch, 'agent', {})

    async def provider(*args, **kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield DONE
        finally:
            closing.set()
            await release.wait()
            closed.set()

    async def send(message):
        pass

    async def receive():
        await asyncio.Event().wait()

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', provider)
    monkeypatch.setattr(chat_routes, '_active_streams', {})
    response = await endpoint(_RouteRequest('agent'))
    consumer = asyncio.create_task(response({'type': 'http', 'asgi': {'spec_version': spec_version}}, receive, send))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        shutdown.request_shutdown()
        await asyncio.wait_for(closing.wait(), 2)
        # Give AnyIO's cancelled scope another checkpoint during the finalizer.
        await asyncio.sleep(0.01)
        release.set()
        done, _ = await asyncio.wait({consumer}, timeout=1)
        assert done and closed.is_set(), 'Shutdown interrupted asynchronous provider cleanup'
    finally:
        release.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
