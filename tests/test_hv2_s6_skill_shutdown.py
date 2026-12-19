import asyncio
from dataclasses import replace

import pytest

from routes import skills_routes as routes
from services.skills import agent_runner, job_coordinator


def _deps(**changes):
    values = {"test_jobs": {}, "audit_jobs": {}, "run_test_job": _never(), "run_batch": _never()}
    values.update(changes)
    return replace(routes._audit_dependencies(), **values)


def _never():
    async def run(*args, **kwargs):
        await asyncio.Event().wait()
    return run


@pytest.mark.asyncio
async def test_start_test_retains_background_task_handle():
    deps = _deps()
    job_coordinator.start_test_job(
        "demo", "skill", "task", "url", "model", {}, "alice", None, None,
        deps=deps,
    )
    job = deps.test_jobs[("alice", "demo")]
    assert isinstance(job.get("_task"), asyncio.Task)
    job["_task"].cancel()
    await asyncio.gather(job["_task"], return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_cancels_test_task_before_coroutine_starts():
    invoked = []
    async def run(*args, **kwargs):
        invoked.append(True)
    deps = _deps(run_test_job=run)
    job_coordinator.start_test_job(
        "demo", "skill", "task", "url", "model", {}, "alice", None, None,
        deps=deps,
    )
    task = deps.test_jobs[("alice", "demo")]["_task"]
    tasks = job_coordinator.cancel_jobs_for_shutdown(deps=deps)
    assert task in tasks and task.cancelling() == 1
    await asyncio.gather(task, return_exceptions=True)
    assert invoked == []
    assert deps.test_jobs[("alice", "demo")]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_shutdown_cancels_running_jobs_once_and_leaves_approval_jobs_alone():
    test_task = asyncio.create_task(asyncio.Event().wait())
    audit_task = asyncio.create_task(asyncio.Event().wait())
    approval_task = asyncio.create_task(asyncio.Event().wait())
    deps = _deps(test_jobs={
        ("alice", "running"): {"status": "running", "run_outcome": "running", "_task": test_task},
        ("alice", "approval"): {"status": "awaiting_approval", "_task": approval_task},
    }, audit_jobs={
        ("alice",): {"status": "running", "cancel": False, "task": audit_task},
    })

    tasks = job_coordinator.cancel_jobs_for_shutdown(deps=deps)
    assert set(tasks) == {test_task, audit_task}
    assert test_task.cancelling() == audit_task.cancelling() == 1
    assert deps.test_jobs[("alice", "running")]["status"] == "cancelled"
    assert deps.test_jobs[("alice", "running")]["run_outcome"] == "cancelled"
    assert deps.audit_jobs[("alice",)]["cancel"] is True
    assert deps.audit_jobs[("alice",)]["status"] == "cancelled"
    assert deps.test_jobs[("alice", "approval")]["status"] == "awaiting_approval"
    assert not approval_task.cancelling()
    for task in (test_task, audit_task, approval_task):
        task.cancel()
    await asyncio.gather(test_task, audit_task, approval_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_rejects_new_test_audit_and_approval_continuation(monkeypatch):
    deps = _deps()
    monkeypatch.setattr("src.shutdown.is_shutting_down", lambda: True)
    result = job_coordinator.start_test_job(
        "demo", "skill", "task", "url", "model", {}, "alice", None, None,
        deps=deps,
    )
    assert result["status"] == "shutting_down"
    assert deps.test_jobs == {}

    job = {"status": "awaiting_approval", "task": "task", "log": [],
           "_run": {}, "_transcript": []}
    result = job_coordinator.continue_test_job(
        job, ("alice", "demo"), "demo", "approve", {"question": "approve"},
        object(), None, deps=deps,
    )
    assert result["status"] == "shutting_down"
    assert job["status"] == "awaiting_approval"

    result = job_coordinator.start_audit_job(
        ("alice",), None, ["demo"], "url", "model", {}, None, "alice", "all",
        deps=deps,
    )
    assert result["status"] == "shutting_down"
    assert deps.audit_jobs == {}


@pytest.mark.asyncio
async def test_cancelled_test_job_does_not_evaluate_or_write_done(monkeypatch):
    events = []
    async def stream(*args, **kwargs):
        yield 'data: {"delta":"work"}\n\n'
        await asyncio.Event().wait()
    monkeypatch.setattr("src.agent_loop.stream_agent_loop", stream)
    async def arm(*args, **kwargs):
        events.append("arm")
        return "baseline", {}, None
    async def evaluate(*args, **kwargs):
        events.append("evaluate")
        return {"verdict": "pass"}
    job = {"status": "running", "run_outcome": "running", "log": []}
    deps = _deps(test_jobs={("alice", "demo"): job}, run_arm=arm, evaluate_run=evaluate)
    task = asyncio.create_task(agent_runner.run_test_job(
        ("alice", "demo"), "demo", "md", "task", "url", "model", {}, "alice",
        deps=deps,
    ))
    await asyncio.sleep(0)
    job["status"] = "cancelled"
    job["run_outcome"] = "cancelled"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert job["status"] == "cancelled"
    assert job["run_outcome"] == "cancelled"
    assert events == []


async def test_shutdown_retains_replaced_skill_task_cleanup():
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    deps = _deps(run_test_job=run)
    for _ in range(2):
        entered.clear()
        job_coordinator.start_test_job('demo', 'skill', 'task', 'url', 'model', {},
            'alice', None, None, deps=deps)
        await entered.wait()
    tasks = job_coordinator.cancel_jobs_for_shutdown(deps=deps)
    assert len(tasks) == 2
    await cleaning.wait()
    assert job_coordinator.cancel_jobs_for_shutdown(deps=deps) == tasks
    assert all(task.cancelling() == 1 for task in tasks)
    release.set()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_shutdown_during_approval_cleanup_preserves_paused_state(monkeypatch):
    import json
    closing, release = asyncio.Event(), asyncio.Event()
    approval = {'kind': 'tool_approval', 'approval_id': 'pending'}

    async def stream(*args, **kwargs):
        try:
            yield 'data: ' + json.dumps({'type': 'tool_output', 'tool': 'bash', 'ask_user': approval}) + '\n\n'
        finally:
            closing.set()
            await release.wait()

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream)
    job = {'status': 'running', 'log': [], '_run': {'md': 'saved'}}
    deps = _deps(test_jobs={('alice', 'demo'): job})
    task = asyncio.create_task(agent_runner.run_test_job(
        ('alice', 'demo'), 'demo', 'md', 'task', 'url', 'model', {}, 'alice', deps=deps))
    job['_tasks'] = {task}
    try:
        await asyncio.wait_for(closing.wait(), 1)
        assert job['status'] == 'awaiting_approval'
        tasks = job_coordinator.cancel_jobs_for_shutdown(deps=deps)
        await asyncio.gather(*tasks, return_exceptions=True)
        assert job['status'] == 'awaiting_approval'
        assert job['run_outcome'] == 'awaiting_user'
        assert job['approval'] == approval and '_run' in job
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


from tests.test_skills_audit_services import approval_route  # noqa: E402,F401


async def test_shutdown_rejection_does_not_consume_pending_approval(approval_route, monkeypatch):
    from fastapi import HTTPException
    from tests.test_skills_audit_characterization import request
    approve, store, pending, job = approval_route
    monkeypatch.setattr('src.shutdown.is_shutting_down', lambda: True)
    with pytest.raises(HTTPException) as failure:
        await approve(request(body={'approval_id': pending.approval_id, 'decision': 'approve'}), 'demo')
    assert failure.value.status_code == 503
    assert store.peek(pending.approval_id) is pending
    assert job['status'] == 'awaiting_approval'
    assert job['approval']['approval_id'] == pending.approval_id
