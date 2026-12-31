"""Automatic runs share one idle deadline across the queue and model dispatch."""
import asyncio
from types import SimpleNamespace

import pytest

from core import database
from src import interactive_gate, task_scheduler
from src.agent_runtime.authority import seal_task_authority
from src.builtin_actions import BUILTIN_ACTIONS
from tests.helpers.database import isolated_session_database


@pytest.fixture
async def queue(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("BACKGROUND_TASK_FOREGROUND_GATE", "true")
    monkeypatch.setenv("BACKGROUND_TASK_MAX_WAIT_SECONDS", "10")
    monkeypatch.setenv("BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS", "60")
    monkeypatch.setenv("BACKGROUND_TASK_QUIET_MS", "0")
    # Advance only the idle clock, keeping asyncio's own timeouts real.
    clock = SimpleNamespace(now=100)
    clock.monotonic = lambda: clock.now
    for module in (interactive_gate, task_scheduler):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(interactive_gate, "_LAST_ACTIVITY", 0)
    monkeypatch.setattr(interactive_gate, "_LAST_BROWSER_ACTIVITY", 0)
    await interactive_gate.mark_browser_activity()
    scheduler = task_scheduler.TaskScheduler(session_manager=None)
    calls = []

    async def action(task_name, **kwargs):
        calls.append((task_name, clock.now))
        return "done", True

    async def stream(url, model, messages, **kwargs):
        calls.append((kwargs["workload"], clock.now))
        yield 'data: {"delta": "done"}\n\n'
        yield "data: [DONE]\n\n"

    endpoint = "http://127.0.0.1:9999/v1"
    monkeypatch.setitem(BUILTIN_ACTIONS, "summarize_emails", action)
    monkeypatch.setattr("src.llm_core.stream_llm", stream)
    monkeypatch.setattr("src.llm_core.get_context_length", lambda *args: 128_000)
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", lambda *args: SimpleNamespace())
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint_runtime", lambda ep, owner=None: (endpoint, ""))
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **kwargs: [])
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    with isolated_session_database(tmp_path):
        with database.SessionLocal() as db:
            for name in ("auto", "manual", "llm"):
                kind = "llm" if name == "llm" else "action"
                action_name = None if kind == "llm" else "summarize_emails"
                db.add(database.ScheduledTask(
                    id=name, owner="alice", name=name, task_type=kind, action=action_name,
                    prompt=name, endpoint_url=endpoint, model="stub", status="active",
                    trigger_type="schedule", schedule="daily", scheduled_time="23:59",
                    request_authority_json=seal_task_authority(name, kind, action_name, owner="alice"),
                ))
            db.commit()
        try:
            yield scheduler, clock, calls
        finally:
            await scheduler.stop()


def run_status(name):
    with database.SessionLocal() as db:
        return db.query(database.TaskRun).filter_by(task_id=name).one().status


@pytest.mark.parametrize(("name", "expected"), [("auto", "auto"), ("llm", "background")])
async def test_active_browser_allows_one_run_at_the_deadline(queue, name, expected):
    scheduler, clock, calls = queue
    assert await scheduler.run_task_now(name)
    handle = scheduler._task_handles[name]
    await asyncio.sleep(0)
    assert run_status(name) == "queued"
    assert not scheduler._run_semaphore.locked()
    assert not calls

    clock.now += 10
    await interactive_gate.mark_browser_activity()
    await asyncio.wait_for(handle, 5)
    assert calls == [(expected, 110)]
    assert run_status(name) == "success"
    assert not scheduler._run_semaphore.locked()


@pytest.mark.parametrize(("initially_active", "release_at", "expected_start"), [
    (True, 105, 110),   # Retry with five seconds left.
    (True, 111, 111),   # Deadline passed while another run held the slot.
    (False, 111, 121),  # A quiet queue does not consume any idle time.
])
async def test_activity_while_queued_for_slot(queue, monkeypatch, initially_active, release_at, expected_start):
    scheduler, clock, calls = queue
    queued = asyncio.Event()
    acquire = scheduler._run_semaphore.acquire

    async def waiting_for_slot():
        queued.set()
        return await acquire()

    async with scheduler._run_semaphore:
        monkeypatch.setattr(scheduler._run_semaphore, "acquire", waiting_for_slot)
        if not initially_active:
            interactive_gate._LAST_BROWSER_ACTIVITY = 0
        assert await scheduler.run_task_now("auto")
        handle = scheduler._task_handles["auto"]
        await asyncio.sleep(0)
        clock.now += 2
        interactive_gate._LAST_BROWSER_ACTIVITY = 0
        await asyncio.wait_for(queued.wait(), 2)
        await interactive_gate.mark_browser_activity()
        clock.now = release_at
        assert not calls

    if release_at < expected_start:
        await asyncio.sleep(0)
        assert not scheduler._run_semaphore.locked()
        assert not calls
        clock.now = expected_start
        await interactive_gate.mark_browser_activity()
    await asyncio.wait_for(handle, 5)
    assert calls == [("auto", expected_start)]


async def test_zero_limit_leaves_slot_free_for_manual_run_until_quiet(queue, monkeypatch):
    scheduler, clock, calls = queue
    monkeypatch.setenv("BACKGROUND_TASK_MAX_WAIT_SECONDS", "0")
    assert await scheduler.run_task_now("auto")
    await asyncio.sleep(0)
    clock.now += 30
    await interactive_gate.mark_browser_activity()
    assert not scheduler._run_semaphore.locked()
    assert await scheduler.run_task_now("manual", manual=True)
    await asyncio.wait_for(scheduler._task_handles["manual"], 3)
    assert calls == [("manual", 130)]
    assert run_status("auto") == "queued"
    assert not scheduler._run_semaphore.locked()

    interactive_gate._LAST_BROWSER_ACTIVITY = 0
    await asyncio.wait_for(scheduler._task_handles["auto"], 3)
    assert calls == [("manual", 130), ("auto", 130)]
    assert run_status("auto") == "success"
