"""Whoever uses Odysseus stops the background tasks that run for them, and nobody else's.

Being signed in gives no control over the tasks of another account. A visitor, an API
token and the calls of the agent itself stop nothing.
"""
import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import core.database as database
from core.database import ScheduledTask, TaskRun
from src import interactive_gate, task_scheduler
from src.agent_runtime.authority import seal_task_authority
from src.builtin_actions import BUILTIN_ACTIONS
from tests.helpers.database import isolated_session_database

REPO = Path(__file__).resolve().parents[1]


class Work:
    """A built-in action that runs until it may finish."""

    def __init__(self):
        self.started, self.finish = {}, asyncio.Event()

    async def __call__(self, owner=None, **_kwargs):
        self.started.setdefault(owner, asyncio.Event()).set()
        await self.finish.wait()
        return "Done", True

    async def running(self, *owners):
        async with asyncio.timeout(5):
            for owner in owners:
                await self.started.setdefault(owner, asyncio.Event()).wait()


@pytest.fixture
def scheduler(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("BACKGROUND_TASK_QUIET_MS", "0")
    monkeypatch.setattr(interactive_gate, "has_foreground_activity", lambda: False)
    work = Work()
    monkeypatch.setitem(BUILTIN_ACTIONS, "fixture_work", work)
    with isolated_session_database(tmp_path):
        with database.SessionLocal() as db:
            for owner in ("alice", "bob", None):
                db.add(ScheduledTask(
                    id=f"task-{owner}", owner=owner, name="Fixture", task_type="action", action="fixture_work",
                    status="active", trigger_type="schedule", schedule="daily", scheduled_time="21:00",
                    next_run=task_scheduler._utcnow() - timedelta(minutes=1),
                    request_authority_json=seal_task_authority(None, "action", "fixture_work", owner=owner)))
            db.commit()
        scheduler = task_scheduler.TaskScheduler(session_manager=None)
        scheduler.work = work
        yield scheduler


async def _finish(scheduler):
    runs = list(scheduler._task_handles.values())
    scheduler.work.finish.set()
    await asyncio.wait_for(asyncio.gather(*runs, return_exceptions=True), 5)
    assert not scheduler._interruptible
    with database.SessionLocal() as db:
        return {run.task_id.removeprefix("task-"): run.status for run in db.query(TaskRun)}


@pytest.mark.parametrize("active, stopped", [
    ("alice", {"alice"}), ("bob", {"bob"}), ("carol", set()),
    (None, {"alice", "bob", "None"}),  # without accounts every task belongs to the one user
])
async def test_activity_stops_only_the_runs_of_the_same_person(scheduler, active, stopped):
    for owner in ("alice", "bob", None):
        assert await scheduler.run_task_now(f"task-{owner}")
    await scheduler.work.running("alice", "bob", None)
    assert await scheduler.stop_background_tasks_for_foreground(owner=active) == len(stopped)
    assert await _finish(scheduler) == {
        owner: "aborted" if owner in stopped else "success" for owner in ("alice", "bob", "None")}


async def test_a_run_does_not_stop_because_somebody_uses_the_server(scheduler, monkeypatch):
    assert await scheduler.run_task_now("task-alice")
    await scheduler.work.running("alice")
    monkeypatch.setattr(interactive_gate, "has_foreground_activity", lambda: True)
    await asyncio.sleep(0.5)  # a run used to look at this four times a second
    assert await _finish(scheduler) == {"alice": "success"}


async def test_a_run_that_waits_for_a_quiet_moment_keeps_waiting(scheduler, monkeypatch):
    waiting, quiet = asyncio.Event(), asyncio.Event()

    async def wait_for_quiet(_label):
        waiting.set()
        await quiet.wait()

    monkeypatch.setattr(interactive_gate, "wait_for_interactive_quiet", wait_for_quiet)
    assert await scheduler.run_task_now("task-alice")
    await asyncio.wait_for(waiting.wait(), 5)
    assert await scheduler.stop_background_tasks_for_foreground(owner="alice") == 0
    quiet.set()
    await scheduler.work.running("alice")
    assert await _finish(scheduler) == {"alice": "success"}


# --- the real application: which requests are the activity of whom ----------------------

PROBE = r'''
import asyncio, json, os, sys
from unittest.mock import MagicMock
sys.modules["fastembed"] = MagicMock()
from httpx import ASGITransport, AsyncClient
import app
from core.database import ScheduledTask, SessionLocal, TaskRun
from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from src import interactive_gate
from src.agent_runtime.authority import seal_task_authority
from src.builtin_actions import BUILTIN_ACTIONS

accounts, scheduler, seen = app.app.state.auth_manager, app.task_scheduler, {}
assert accounts.setup("alice", "alice-password-1234")
assert accounts.create_user("bob", "bob-password-12345", is_admin=False)
started, finish = {}, asyncio.Event()

async def work(owner=None, **_kwargs):
    started[owner].set()
    await finish.wait()
    return "Done", True

BUILTIN_ACTIONS["fixture_work"] = work
with SessionLocal() as db:
    for owner in ("alice", "bob"):
        db.add(ScheduledTask(id=owner, owner=owner, name="Fixture", task_type="action", action="fixture_work",
                             status="active", trigger_type="event",
                             request_authority_json=seal_task_authority(None, "action", "fixture_work", owner=owner)))
    db.commit()

async def case(name, client, method, path, **options):
    """Which of the two running tasks does this request stop?"""
    finish.clear()
    os.environ["BACKGROUND_TASK_QUIET_MS"] = "0"
    for owner in ("alice", "bob"):
        started[owner] = asyncio.Event()
        assert await scheduler.run_task_now(owner)
    runs = {owner: scheduler._task_handles[owner] for owner in ("alice", "bob")}
    async with asyncio.timeout(10):
        for event in started.values():
            await event.wait()
    interactive_gate._LAST_ACTIVITY = 0
    os.environ["BACKGROUND_TASK_QUIET_MS"] = "60000"
    response = await client.request(method, path, **options)
    waits = interactive_gate.has_foreground_activity()
    await asyncio.sleep(0.05)
    finish.set()
    await asyncio.gather(*runs.values(), return_exceptions=True)
    with SessionLocal() as db:
        stopped = sorted(run.task_id for run in db.query(TaskRun).filter(TaskRun.status == "aborted"))
        db.query(TaskRun).delete()
        db.commit()
    seen[name] = {"status": response.status_code, "stopped": stopped, "new_runs_wait": waits}

async def main():
    transport = ASGITransport(app=app.app, raise_app_exceptions=False, client=("203.0.113.9", 1234))
    local = ASGITransport(app=app.app, raise_app_exceptions=False, client=("127.0.0.1", 1234))
    clients = [AsyncClient(transport=t, base_url="http://test") for t in (transport, transport, transport, local)]
    visitor, alice, bob, machine = clients
    for client, name, password in ((alice, "alice", "alice-password-1234"), (bob, "bob", "bob-password-12345")):
        assert (await client.post("/api/auth/login", json={"username": name, "password": password})).status_code == 200
    token = (await alice.post("/api/tokens", data={"name": "fixture", "scopes": "chat"})).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    agent = {INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN, "X-Odysseus-Owner": "alice"}
    await case("visitor: sign-in page", visitor, "GET", "/login")
    await case("visitor: version", visitor, "GET", "/api/version")
    await case("visitor: health", visitor, "GET", "/api/health")
    await case("visitor: sign-in state", visitor, "GET", "/api/auth/status")
    await case("visitor: missing file", visitor, "GET", "/static/no-such-file.css")
    await case("visitor: wrong password", visitor, "POST", "/api/auth/login", json={"username": "alice", "password": "x"})
    await case("visitor: private page", visitor, "GET", "/api/sessions")
    await case("token of alice", visitor, "GET", "/api/sessions", headers=bearer)
    await case("agent for alice", machine, "GET", "/api/sessions", headers=agent)
    app.LOCALHOST_BYPASS = True
    await case("nobody in particular on this machine", machine, "GET", "/api/runtime")
    await case("nobody in particular on this machine: heartbeat", machine, "POST", "/api/activity/heartbeat")
    app.LOCALHOST_BYPASS = False
    await case("alice", alice, "GET", "/api/sessions")
    await case("alice: heartbeat", alice, "POST", "/api/activity/heartbeat")
    await case("bob", bob, "GET", "/api/sessions")
    await case("bob: heartbeat", bob, "POST", "/api/activity/heartbeat")
    print("RESULT " + json.dumps(seen))
    sys.stdout.flush()
    os._exit(0)

asyncio.run(main())
'''


@pytest.fixture(scope="module")
def requests(tmp_path_factory):
    data = tmp_path_factory.mktemp("interruption")
    environment = {**os.environ, "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "ODYSSEUS_DATA_DIR": str(data),
                   "DATABASE_URL": f"sqlite:///{data}/app.db", "BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS": "0"}
    environment.pop("BACKGROUND_TASK_FOREGROUND_GATE", None)  # on, as shipped
    done = subprocess.run([sys.executable, "-c", PROBE], cwd=REPO, env=environment, capture_output=True, text=True,
                          timeout=120)
    lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, done.stdout[-2000:] + done.stderr[-4000:]
    return json.loads(lines[0].removeprefix("RESULT "))


@pytest.mark.parametrize("name, status", [
    ("visitor: sign-in page", 200), ("visitor: version", 200), ("visitor: health", 200),
    ("visitor: sign-in state", 200), ("visitor: missing file", 404), ("visitor: wrong password", 401),
    ("visitor: private page", 401), ("token of alice", 200), ("agent for alice", 200),
    ("nobody in particular on this machine", 200), ("nobody in particular on this machine: heartbeat", 200)])
def test_these_requests_stop_no_task(requests, name, status):
    assert requests[name]["status"] == status
    assert requests[name]["stopped"] == []


@pytest.mark.parametrize("name", ["alice", "alice: heartbeat", "bob", "bob: heartbeat"])
def test_a_person_at_the_browser_stops_only_their_own_task(requests, name):
    assert requests[name]["status"] == 200
    assert requests[name]["stopped"] == [name.partition(":")[0]]


def test_a_visitor_and_the_agent_do_not_delay_background_work(requests):
    waits = {name: result["new_runs_wait"] for name, result in requests.items()}
    assert waits["alice"] and waits["bob"]
    assert not any(waits[name] for name in waits if name.startswith(("visitor", "agent")))
