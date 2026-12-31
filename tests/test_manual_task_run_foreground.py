"""Regression tests for manually triggered tasks under active foreground usage.

An explicit Run now or Run anyway from the UI must proceed while the user's
browser is active and survive opening a chat, finishing once. Automatic
scheduled jobs, webhooks, and event triggers must stay subject to existing
idle checks, per-owner foreground interruption, and background model gating.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.database as database
from core.database import ScheduledTask, TaskRun
from src import interactive_gate, llm_core, task_endpoint, task_scheduler
from src.agent_runtime.authority import seal_task_authority
from tests.helpers.database import isolated_session_database

REPO = Path(__file__).resolve().parents[1]


# --- Live ASGI + local HTTP model stub end-to-end probe -----------------

LIVE_PROBE = r'''
import asyncio
import json
import os
import sys
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

sys.modules["fastembed"] = MagicMock()

stub_calls = []
stub_entered = threading.Event()
stub_release = threading.Event()


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/models"):
            body = json.dumps({"data": [{"id": "stub-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        stub_calls.append(self.path)
        stub_entered.set()
        stub_release.wait(timeout=15)
        sse = (
            'data: {"choices":[{"delta":{"content":"stub task reply"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
        except BrokenPipeError:
            pass


server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()

from httpx import ASGITransport, AsyncClient
import app
from core.database import ModelEndpoint, ScheduledTask, SessionLocal, TaskRun
from src import interactive_gate, task_scheduler
from src.agent_runtime.authority import seal_task_authority


async def _wait_for_stub(timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not stub_entered.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _wait_for_run_terminal(client, task_id, expected_count, timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        resp = await client.get(f"/api/tasks/{task_id}/runs")
        runs = resp.json().get("runs", [])
        if len(runs) >= expected_count and runs[0]["status"] not in ("queued", "running"):
            return runs
        if asyncio.get_running_loop().time() >= deadline:
            return runs
        await asyncio.sleep(0.05)


async def main():
    accounts = app.app.state.auth_manager
    assert accounts.setup("alice", "alice-password-1234")
    assert accounts.create_user("bob", "bob-password-12345", is_admin=False)

    ep_url = f"http://127.0.0.1:{port}/v1"
    with SessionLocal() as db:
        db.add(ModelEndpoint(id="ep-stub", name="stub", owner="alice", base_url=ep_url, is_enabled=True))
        db.add(ScheduledTask(
            id="manual-task",
            owner="alice",
            name="Manual LLM Task",
            task_type="llm",
            prompt="Summarize fixture",
            endpoint_url=ep_url,
            model="stub-model",
            status="active",
            trigger_type="schedule",
            schedule="daily",
            scheduled_time="23:59",
            next_run=task_scheduler._utcnow() + timedelta(hours=12),
            request_authority_json=seal_task_authority("Summarize fixture", "llm", None, owner="alice"),
        ))
        db.add(ScheduledTask(
            id="scheduled-task",
            owner="alice",
            name="Scheduled LLM Task",
            task_type="llm",
            prompt="Auto fixture",
            endpoint_url=ep_url,
            model="stub-model",
            status="active",
            trigger_type="schedule",
            schedule="daily",
            scheduled_time="23:59",
            next_run=task_scheduler._utcnow() - timedelta(minutes=1),
            request_authority_json=seal_task_authority("Auto fixture", "llm", None, owner="alice"),
        ))
        db.commit()

    transport = ASGITransport(app=app.app, raise_app_exceptions=False, client=("203.0.113.9", 1234))
    alice = AsyncClient(transport=transport, base_url="http://test")
    bob = AsyncClient(transport=transport, base_url="http://test")
    assert (await alice.post("/api/auth/login", json={"username": "alice", "password": "alice-password-1234"})).status_code == 200
    assert (await bob.post("/api/auth/login", json={"username": "bob", "password": "bob-password-12345"})).status_code == 200

    # Create a real chat session for Alice to open while tasks run.
    chat_resp = await alice.post("/api/session", data={
        "name": "Live Chat", "endpoint_url": ep_url, "model": "stub-model",
    })
    assert chat_resp.status_code == 200, chat_resp.text
    sid = chat_resp.json()["id"]

    results = {}

    # 1. Default POST /api/tasks/{id}/run with active heartbeat + open chat mid-run
    stub_calls.clear(); stub_entered.clear(); stub_release.clear()
    assert (await alice.post("/api/activity/heartbeat")).status_code == 200
    r_run = await alice.post("/api/tasks/manual-task/run")
    entered = await _wait_for_stub()
    # Open a chat + send heartbeat while the manual run is in flight
    r_sessions = await alice.get("/api/sessions")
    r_history = await alice.get(f"/api/history/{sid}")
    r_hb2 = await alice.post("/api/activity/heartbeat")
    await asyncio.sleep(0.15)
    mid_runs = (await alice.get("/api/tasks/manual-task/runs")).json()["runs"]
    # Duplicate non-force trigger must still be rejected (concurrency limit)
    r_dup = await alice.post("/api/tasks/manual-task/run")
    # Another owner must not trigger or cancel Alice's task
    r_bob_run = await bob.post("/api/tasks/manual-task/run")
    r_bob_stop = await bob.post("/api/tasks/manual-task/stop")
    stub_release.set()
    runs_after = await _wait_for_run_terminal(alice, "manual-task", 1)
    # Scheduler tick must not re-run the manual task
    await app.task_scheduler._check_due_tasks()
    await asyncio.sleep(0.1)
    runs_after_tick = (await alice.get("/api/tasks/manual-task/runs")).json()["runs"]
    results["manual_default"] = {
        "trigger_status": r_run.status_code,
        "stub_entered": entered,
        "stub_calls": len(stub_calls),
        "chat_statuses": [r_sessions.status_code, r_history.status_code, r_hb2.status_code],
        "mid_status": mid_runs[0]["status"] if mid_runs else None,
        "dup_status": r_dup.status_code,
        "bob_statuses": [r_bob_run.status_code, r_bob_stop.status_code],
        "final_count": len(runs_after_tick),
        "final_status": runs_after[0]["status"] if runs_after else None,
        "final_result": runs_after[0]["result"] if runs_after else None,
    }

    # 2. Forced POST /api/tasks/{id}/run?force=true with active heartbeat + open chat mid-run
    stub_calls.clear(); stub_entered.clear(); stub_release.clear()
    assert (await alice.post("/api/activity/heartbeat")).status_code == 200
    r_force = await alice.post("/api/tasks/manual-task/run?force=true")
    entered = await _wait_for_stub()
    await alice.get("/api/sessions")
    await alice.get(f"/api/history/{sid}")
    await alice.post("/api/activity/heartbeat")
    await asyncio.sleep(0.15)
    mid_runs = (await alice.get("/api/tasks/manual-task/runs")).json()["runs"]
    stub_release.set()
    runs_after = await _wait_for_run_terminal(alice, "manual-task", 2)
    results["manual_force"] = {
        "trigger_status": r_force.status_code,
        "stub_entered": entered,
        "stub_calls": len(stub_calls),
        "mid_status": mid_runs[0]["status"] if mid_runs else None,
        "final_count": len(runs_after),
        "final_status": runs_after[0]["status"] if runs_after else None,
        "final_result": runs_after[0]["result"] if runs_after else None,
    }

    # 3. Deliberate cancellation of manual runs (default and force=true)
    for label, qs, expected_n in (("cancel_default", "", 3), ("cancel_force", "?force=true", 4)):
        stub_calls.clear(); stub_entered.clear(); stub_release.clear()
        assert (await alice.post("/api/activity/heartbeat")).status_code == 200
        r_start = await alice.post(f"/api/tasks/manual-task/run{qs}")
        entered = await _wait_for_stub()
        r_stop = await alice.post("/api/tasks/manual-task/stop")
        stub_release.set()
        runs_after = await _wait_for_run_terminal(alice, "manual-task", expected_n)
        results[label] = {
            "trigger_status": r_start.status_code,
            "stub_entered": entered,
            "stop_status": r_stop.status_code,
            "final_status": runs_after[0]["status"] if runs_after else None,
            "final_error": runs_after[0]["error"] if runs_after else None,
        }

    # 4a. Genuinely scheduled job defers while browser heartbeat is active
    stub_calls.clear(); stub_entered.clear(); stub_release.set()
    assert (await alice.post("/api/activity/heartbeat")).status_code == 200
    before_due = task_scheduler._utcnow()
    await app.task_scheduler._check_due_tasks()
    await asyncio.sleep(0.15)
    with SessionLocal() as db:
        sched_row = db.get(ScheduledTask, "scheduled-task")
        sched_runs = db.query(TaskRun).filter_by(task_id="scheduled-task").all()
        deferred_ok = sched_row.next_run is not None and sched_row.next_run > before_due + timedelta(minutes=10)
    results["scheduled_deferred"] = {
        "deferred_ok": deferred_ok,
        "run_count": len(sched_runs),
        "stub_calls": len(stub_calls),
    }

    # 4b. Genuinely scheduled job runs when quiet, ignores Bob's activity, stops on Alice's chat open
    stub_calls.clear(); stub_entered.clear(); stub_release.clear()
    with SessionLocal() as db:
        db.query(ScheduledTask).filter_by(id="scheduled-task").update({
            "next_run": task_scheduler._utcnow() - timedelta(minutes=1),
        })
        db.commit()
    interactive_gate._LAST_BROWSER_ACTIVITY = 0.0
    interactive_gate._LAST_ACTIVITY = 0.0
    os.environ["BACKGROUND_TASK_QUIET_MS"] = "0"
    await app.task_scheduler._check_due_tasks()
    entered = await _wait_for_stub()
    os.environ["BACKGROUND_TASK_QUIET_MS"] = "1500"
    # Another owner (Bob) opens a chat and sends heartbeat -> Alice's scheduled job stays intact
    await bob.get("/api/sessions")
    await bob.post("/api/activity/heartbeat")
    await asyncio.sleep(0.2)
    after_bob = (await alice.get("/api/tasks/scheduled-task/runs")).json()["runs"]
    # Alice opens a chat -> Alice's scheduled job is interrupted
    await alice.get("/api/sessions")
    await alice.get(f"/api/history/{sid}")
    stub_release.set()
    after_alice = await _wait_for_run_terminal(alice, "scheduled-task", 1)
    results["scheduled_interruption"] = {
        "stub_entered": entered,
        "status_after_bob": after_bob[0]["status"] if after_bob else None,
        "status_after_alice": after_alice[0]["status"] if after_alice else None,
        "error_after_alice": after_alice[0]["error"] if after_alice else None,
    }

    server.shutdown()
    print("RESULT " + json.dumps(results))
    sys.stdout.flush()
    os._exit(0)


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def live_results(tmp_path_factory):
    data = tmp_path_factory.mktemp("manual_task_live")
    env = {
        **os.environ,
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_DATA_DIR": str(data),
        "DATABASE_URL": f"sqlite:///{data}/app.db",
        "BACKGROUND_TASK_FOREGROUND_GATE": "true",
        "BACKGROUND_TASK_QUIET_MS": "1500",
        "BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS": "45",
    }
    proc = subprocess.run(
        [sys.executable, "-c", LIVE_PROBE],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(lines[0].removeprefix("RESULT "))


def test_live_manual_run_default_reaches_stub_and_survives_open_chat(live_results):
    res = live_results["manual_default"]
    assert res["trigger_status"] == 200
    assert res["stub_entered"] is True
    assert res["stub_calls"] == 1
    assert res["chat_statuses"] == [200, 200, 200]
    assert res["mid_status"] == "running"
    assert res["dup_status"] == 409
    assert res["bob_statuses"] == [403, 403]
    assert res["final_count"] == 1
    assert res["final_status"] == "success"
    assert "stub task reply" in (res["final_result"] or "")


def test_live_manual_run_force_reaches_stub_and_survives_open_chat(live_results):
    res = live_results["manual_force"]
    assert res["trigger_status"] == 200
    assert res["stub_entered"] is True
    assert res["stub_calls"] == 1
    assert res["mid_status"] == "running"
    assert res["final_count"] == 2
    assert res["final_status"] == "success"
    assert "stub task reply" in (res["final_result"] or "")


@pytest.mark.parametrize("case", ["cancel_default", "cancel_force"])
def test_live_manual_run_supports_deliberate_cancellation(live_results, case):
    res = live_results[case]
    assert res["trigger_status"] == 200
    assert res["stub_entered"] is True
    assert res["stop_status"] == 200
    assert res["final_status"] == "aborted"
    assert res["final_error"] == "Stopped by user"


def test_live_scheduled_job_remains_gated_and_per_owner_interruptible(live_results):
    deferred = live_results["scheduled_deferred"]
    assert deferred["deferred_ok"] is True
    assert deferred["run_count"] == 0
    assert deferred["stub_calls"] == 0

    interrupted = live_results["scheduled_interruption"]
    assert interrupted["stub_entered"] is True
    assert interrupted["status_after_bob"] == "running"
    assert interrupted["status_after_alice"] == "aborted"
    assert interrupted["error_after_alice"] == "Interrupted because you started using Odysseus"


# --- Focused unit tests for task-scoped gate bypass and workload routing ---

@pytest.mark.asyncio
async def test_bypass_foreground_gate_is_strictly_task_scoped(monkeypatch):
    monkeypatch.setenv("BACKGROUND_TASK_FOREGROUND_GATE", "true")
    monkeypatch.setenv("BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS", "60")
    await interactive_gate.mark_browser_activity()
    assert interactive_gate.has_foreground_activity() is True
    assert interactive_gate.foreground_gate_bypassed() is False

    sibling_waited = asyncio.Event()

    async def sibling_background_waiter():
        sibling_waited.set()
        return await interactive_gate.wait_for_interactive_quiet("sibling")

    sibling = asyncio.create_task(sibling_background_waiter())
    try:
        await asyncio.wait_for(sibling_waited.wait(), 2)
        with interactive_gate.bypass_foreground_gate():
            assert interactive_gate.foreground_gate_bypassed() is True
            # Global foreground state stays intact for automatic jobs.
            assert interactive_gate.has_foreground_activity() is True
            waited = await interactive_gate.wait_for_interactive_quiet("manual")
            assert waited is False
            assert not sibling.done()
        assert interactive_gate.foreground_gate_bypassed() is False
    finally:
        sibling.cancel()
        await asyncio.gather(sibling, return_exceptions=True)
        interactive_gate._LAST_BROWSER_ACTIVITY = 0.0


@pytest.mark.asyncio
async def test_task_llm_call_uses_manual_workload_only_when_gate_bypassed(monkeypatch):
    wait_calls = []
    seen_workloads = []

    async def fake_wait(label=""):
        wait_calls.append(label)
        return False

    async def fake_llm(candidates, messages, **kwargs):
        seen_workloads.append(kwargs.get("workload"))
        return "ok"

    monkeypatch.setattr(task_endpoint, "wait_for_interactive_quiet", fake_wait)
    monkeypatch.setattr(
        task_endpoint,
        "resolve_task_candidates",
        lambda **kwargs: [("http://127.0.0.1:9999/v1/chat/completions", "m", {})],
    )
    monkeypatch.setattr(task_endpoint, "llm_call_async_with_fallback", fake_llm)

    await task_endpoint.task_llm_call_async([{"role": "user", "content": "auto"}])
    with interactive_gate.bypass_foreground_gate():
        await task_endpoint.task_llm_call_async([{"role": "user", "content": "manual"}])

    assert wait_calls == ["background task LLM"]
    assert seen_workloads == ["background", "manual"]
    assert llm_core._gate_workload("background") == "background"
    assert llm_core._gate_workload("manual") == "foreground"


@pytest.mark.asyncio
async def test_manual_run_preserves_concurrency_semaphore_and_harness_v2_workload(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("BACKGROUND_TASK_FOREGROUND_GATE", "true")
    monkeypatch.setenv("BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS", "60")
    await interactive_gate.mark_browser_activity()

    seen_workloads = []
    first_started = asyncio.Event()
    first_release = asyncio.Event()

    async def fake_stream_llm(url, model, messages, **kwargs):
        seen_workloads.append(kwargs.get("workload"))
        if messages and "first" in str(messages[-1].get("content", "")):
            first_started.set()
            await first_release.wait()
        yield 'data: {"delta": "done"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr("src.llm_core.stream_llm", fake_stream_llm)
    monkeypatch.setattr("src.llm_core.get_context_length", lambda *args: 128_000)
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", lambda db, url, owner: SimpleNamespace())
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint_runtime", lambda ep, owner=None: ("http://127.0.0.1:9999/v1", ""))
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **kwargs: [])
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)

    try:
        with isolated_session_database(tmp_path):
            with database.SessionLocal() as db:
                for tid, prompt in (("t1", "first task"), ("t2", "second task")):
                    db.add(ScheduledTask(
                        id=tid,
                        owner="alice",
                        name=tid,
                        task_type="llm",
                        prompt=prompt,
                        endpoint_url="http://127.0.0.1:9999/v1",
                        model="stub-model",
                        status="active",
                        trigger_type="schedule",
                        schedule="daily",
                        scheduled_time="23:59",
                        request_authority_json=seal_task_authority(prompt, "llm", None, owner="alice"),
                    ))
                db.commit()

            scheduler = task_scheduler.TaskScheduler(session_manager=None)
            assert await scheduler.run_task_now("t1", manual=True) is True
            await asyncio.wait_for(first_started.wait(), 5)
            # Duplicate non-force run of t1 rejected; t2 queues behind semaphore.
            assert await scheduler.run_task_now("t1", manual=True) is False
            assert await scheduler.run_task_now("t2", manual=True) is True
            await asyncio.sleep(0.1)
            assert seen_workloads == ["manual"]
            assert not scheduler._interruptible
            assert await scheduler.stop_background_tasks_for_foreground(owner="alice") == 0

            first_release.set()
            handles = list(scheduler._task_handles.values())
            await asyncio.wait_for(asyncio.gather(*handles), 5)
            assert seen_workloads == ["manual", "manual"]
            with database.SessionLocal() as db:
                statuses = {r.task_id: r.status for r in db.query(TaskRun).all()}
            assert statuses == {"t1": "success", "t2": "success"}
    finally:
        interactive_gate._LAST_BROWSER_ACTIVITY = 0.0


@pytest.mark.asyncio
async def test_route_flags_manual_on_explicit_run_only(monkeypatch, tmp_path):
    from routes import assistant_routes
    from routes.task import task_routes

    calls = []

    class FakeScheduler:
        async def run_task_now(self, task_id, *, force=False, manual=False):
            calls.append((task_id, force, manual))
            return True

    fake = FakeScheduler()
    task_router = task_routes.setup_task_routes(fake)
    assistant_router = assistant_routes.setup_assistant_routes(fake)

    run_ep = next(r.endpoint for r in task_router.routes if getattr(r, "path", None) == "/api/tasks/{task_id}/run")
    webhook_ep = next(r.endpoint for r in task_router.routes if getattr(r, "path", None) == "/api/tasks/{task_id}/webhook/{token}")
    checkin_ep = next(r.endpoint for r in assistant_router.routes if getattr(r, "path", None) == "/api/assistant/run/{task_id}")

    req = SimpleNamespace(state=SimpleNamespace(current_user="alice"))
    with isolated_session_database(tmp_path):
        monkeypatch.setattr(task_routes, "SessionLocal", database.SessionLocal)
        monkeypatch.setattr(assistant_routes, "SessionLocal", database.SessionLocal)
        with database.SessionLocal() as db:
            crew = database.CrewMember(
                id="crew-1", owner="alice", name="Assistant", is_default_assistant=True,
            )
            db.add(crew)
            db.add(ScheduledTask(
                id="task-1",
                owner="alice",
                name="Check-in",
                task_type="llm",
                prompt="Hi",
                status="active",
                webhook_token="tok-123",
                crew_member_id="crew-1",
            ))
            db.commit()

        await run_ep(req, "task-1", force=False)
        await run_ep(req, "task-1", force=True)
        await checkin_ep("task-1", req)
        await webhook_ep("task-1", "tok-123")

    assert calls == [
        ("task-1", False, True),
        ("task-1", True, True),
        ("task-1", False, True),
        ("task-1", False, False),
    ]
