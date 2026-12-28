"""A task that was interrupted is not repeated by itself.

Part of its work may already be done, so its owner reads why it ended and decides whether
to run it again. A recurring task continues at its next regular time.
"""
import asyncio
import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

import core.database as database
from core.database import NotificationLog, ScheduledTask, TaskRun
from src import llm_core, task_scheduler
from src.builtin_actions import BUILTIN_ACTIONS
from tests.test_task_interruption_owner import scheduler  # noqa: F401

LOCAL_MODEL = ("http://127.0.0.1:9/v1", "fixture-model")
TASK = "task-alice"
REASONS = {
    "stop button": "Stopped by user",
    "own activity": "Interrupted because you started using Odysseus",
    "chat on the same model": "Interrupted before it finished, for example because a chat needed the model",
    "shutdown": "Stopped for application shutdown",
}


def _change(task_id=TASK, **fields):
    with database.SessionLocal() as db:
        db.query(ScheduledTask).filter_by(id=task_id).update(fields)
        db.commit()


def _record(task_id=TASK):
    with database.SessionLocal() as db:
        runs = db.query(TaskRun).filter_by(task_id=task_id).order_by(TaskRun.started_at).all()
        return db.get(ScheduledTask, task_id), runs


def _schedule(kind):
    """The task is due. Returns the time of day of its next regular run."""
    now = task_scheduler._utcnow()
    due = now - timedelta(minutes=1)
    if kind == "once":
        _change(schedule="once", scheduled_time=None, scheduled_date=due, next_run=due)
    elif kind == "event":
        _change(trigger_type="event", schedule=None, scheduled_time=None, next_run=due)
    else:
        later = f"{now + timedelta(hours=12):%H:%M}"
        _change(scheduled_time=later)
        return later


@pytest.fixture
def work(scheduler, monkeypatch):  # noqa: F811
    """The running task answers with a local model, and says how far it is."""
    work = scheduler.work
    work.calls = 0

    async def answer(owner=None, progress_cb=None, **_kwargs):
        work.calls += 1
        if work.progress:
            progress_cb(work.progress)
        async with llm_core._local_model_slot(*LOCAL_MODEL, "background"):
            return await work(owner=owner)

    work.progress = None
    monkeypatch.setitem(BUILTIN_ACTIONS, "fixture_work", answer)
    return work


async def _interrupt(scheduler, how):  # noqa: F811
    assert await scheduler.run_task_now(TASK)
    await scheduler.work.running("alice")
    run = scheduler._task_handles[TASK]
    if how == "stop button":
        assert await scheduler.stop_task(TASK)
    elif how == "own activity":
        assert await scheduler.stop_background_tasks_for_foreground(owner="alice") == 1
    elif how == "chat on the same model":
        async with asyncio.timeout(5):
            async with llm_core._local_model_slot(*LOCAL_MODEL, "foreground"):
                pass
    else:
        assert await scheduler.stop(timeout=5) == 0
    await asyncio.wait_for(asyncio.wait({run}), 5)


@pytest.mark.parametrize("kind", ["once", "event", "daily"])
@pytest.mark.parametrize("how", REASONS)
async def test_the_owner_decides_whether_an_interrupted_task_runs_again(scheduler, work, how, kind):  # noqa: F811
    for other in ("task-bob", "task-None"):
        _change(other, next_run=None)
    regular = _schedule(kind)
    await _interrupt(scheduler, how)
    task, (run,) = _record()
    assert (run.status, run.error, run.result) == ("aborted", REASONS[how], REASONS[how])
    assert run.finished_at and task.last_run and task.status == "active"

    # Neither the next check nor a restart repeats it.
    if how == "shutdown":
        await scheduler.start()
    await scheduler._check_due_tasks()
    task, runs = _record()
    assert work.calls == len(runs) == 1 and not scheduler._executing
    assert (f"{task.next_run:%H:%M}" if task.next_run else None) == regular

    # The owner can run it again.
    work.finish.set()
    assert await scheduler.run_task_now(TASK)
    await asyncio.wait_for(asyncio.wait({scheduler._task_handles[TASK]}), 5)
    assert [run.status for run in _record()[1]] == ["aborted", "success"] and work.calls == 2
    assert await scheduler.stop(timeout=5) == 0


@pytest.mark.parametrize("how", REASONS)
async def test_the_owner_is_told_unless_they_stopped_the_task(scheduler, work, how):  # noqa: F811
    await _interrupt(scheduler, how)
    assert scheduler.pop_notifications(owner="bob") == []
    told = [(note["task_name"], note["status"], note["task_id"], note["body"])
            for note in scheduler.pop_notifications(owner="alice")]
    expected = [] if how == "stop button" else [("Fixture", "aborted", TASK, REASONS[how])]
    assert told == expected
    with database.SessionLocal() as db:  # the list that survives a restart
        assert [(note.owner, note.status, note.body) for note in db.query(NotificationLog)] == [
            ("alice", "aborted", body) for *_rest, body in expected]


@pytest.mark.parametrize("fields, told", [
    ({"action": "tidy_sessions"}, False),  # looks at everything again on its next run
    ({"action": "tidy_sessions", "schedule": "once"}, True),
    ({"notifications_enabled": False}, False),
])
async def test_housekeeping_and_muted_tasks_stay_quiet(scheduler, work, monkeypatch, fields, told):  # noqa: F811
    monkeypatch.setitem(BUILTIN_ACTIONS, "tidy_sessions", BUILTIN_ACTIONS["fixture_work"])
    from src.agent_runtime.authority import seal_task_authority
    action = fields.get("action", "fixture_work")
    _change(**fields, request_authority_json=seal_task_authority(None, "action", action, owner="alice"))
    await _interrupt(scheduler, "own activity")
    assert _record()[1][0].status == "aborted"
    assert bool(scheduler.pop_notifications(owner="alice")) is told


async def test_the_record_keeps_how_far_the_run_got(scheduler, work):  # noqa: F811
    work.progress = "Checked 2 of 5"
    await _interrupt(scheduler, "own activity")
    assert _record()[1][0].result == REASONS["own activity"] + "\n\nChecked 2 of 5"


async def test_a_finished_answer_survives_an_interrupted_delivery(scheduler, work, monkeypatch):  # noqa: F811
    delivering = asyncio.Event()

    async def deliver(_task, _result, db, **_kwargs):
        db.commit()
        delivering.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(scheduler, "_deliver_task_result", deliver)
    work.finish.set()
    assert await scheduler.run_task_now(TASK)
    await asyncio.wait_for(delivering.wait(), 5)
    run = scheduler._task_handles[TASK]
    assert await scheduler.stop_background_tasks_for_foreground(owner="alice") == 1
    await asyncio.wait_for(asyncio.wait({run}), 5)
    (run,) = _record()[1]
    assert (run.status, run.result) == ("aborted", REASONS["own activity"] + "\n\nDone")


@pytest.mark.parametrize("kind", ["once", "daily"])
async def test_a_crash_does_not_repeat_a_run_that_had_started(scheduler, work, kind):  # noqa: F811
    regular = _schedule(kind)
    now = task_scheduler._utcnow()
    with database.SessionLocal() as db:
        db.add(TaskRun(id="started", task_id=TASK, status="running", started_at=now, result="Starting…"))
        db.add(TaskRun(id="waited", task_id="task-bob", status="queued", started_at=now, result="Queued"))
        db.commit()
    await scheduler.start()
    try:
        task, (run,) = _record()
        assert (run.status, run.result) == ("aborted", "Server restarted while task was running")
        assert (f"{task.next_run:%H:%M}" if task.next_run else None) == regular
        assert [note["status"] for note in scheduler.pop_notifications(owner="alice")] == ["aborted"]
        # The task that only waited did nothing yet. It stays due and says so to nobody.
        task, (run,) = _record("task-bob")
        assert (run.status, run.result) == ("aborted", "Server restarted while task was queued")
        assert now < task.next_run <= task_scheduler._utcnow() + timedelta(seconds=60)
        assert scheduler.pop_notifications(owner="bob") == []
    finally:
        assert await scheduler.stop(timeout=5) == 0


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_the_page_names_an_interruption():
    page = (Path(__file__).resolve().parents[1] / "static/js/tasks.js").read_text(encoding="utf-8")
    poll = page[page.index("async function _pollTaskNotifications"):page.index("function startNotificationPolling")]
    script = """
const said = [], API_BASE = '', _open = false, notes = ['success', 'error', 'aborted'].map(status => ({ status, task_name: 'Brief' }));
const uiModule = { showToast: text => said.push(text), showError: text => said.push(text) };
let marked = 0;
const _setTaskFailurePending = () => { marked += 1; }, _setTaskCompletionPending = () => {};
globalThis.fetch = async () => ({ ok: true, json: async () => ({ notifications: notes }) });
POLL
await _pollTaskNotifications();
console.log(JSON.stringify({ said, marked }));
""".replace("POLL", poll)
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "said": ["Task finished: Brief", "Task failed: Brief", "Task interrupted: Brief"], "marked": 2}
