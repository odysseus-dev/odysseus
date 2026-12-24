"""A model server planned for a certain time starts then, also while somebody uses the app."""
import asyncio
from datetime import timedelta

import pytest

import core.database as database
from core.database import ScheduledTask, TaskRun
from src import interactive_gate, task_scheduler
from src.agent_runtime.authority import seal_task_authority
from tests.helpers.database import isolated_session_database


@pytest.fixture
def busy_app(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(interactive_gate, "has_foreground_activity", lambda: True)
    monkeypatch.setattr(task_scheduler, "owner_has_admin_task_privileges", lambda owner: True)
    with isolated_session_database(tmp_path):
        with database.SessionLocal() as db:
            for action in ("cookbook_serve", "tidy_documents"):
                db.add(ScheduledTask(
                    id=action, name=action, task_type="action", action=action, status="active",
                    schedule="daily", scheduled_time="21:00", trigger_type="schedule",
                    next_run=task_scheduler._utcnow() - timedelta(minutes=1),
                    request_authority_json=seal_task_authority(None, "action", action)))
            db.commit()
        yield task_scheduler.TaskScheduler(session_manager=None)


async def test_using_the_app_neither_delays_nor_stops_it(busy_app, monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()

    async def run(task, **kwargs):
        started.set()
        await finish.wait()
        return "Serving", True

    monkeypatch.setattr(busy_app, "_execute_action", run)
    await busy_app._check_due_tasks()
    assert busy_app._executing == {"cookbook_serve"}
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0.5)  # longer than the check that stops other tasks
    assert await busy_app.stop_background_tasks_for_foreground() == 0
    running = busy_app._task_handles["cookbook_serve"]
    finish.set()
    await asyncio.wait_for(running, 5)
    with database.SessionLocal() as db:
        assert [(run.task_id, run.status) for run in db.query(TaskRun)] == [("cookbook_serve", "success")]
        assert db.get(ScheduledTask, "tidy_documents").next_run > task_scheduler._utcnow() + timedelta(minutes=10)
    assert not busy_app._on_time and not busy_app._executing


async def test_its_owner_can_still_stop_it(busy_app, monkeypatch):
    started = asyncio.Event()

    async def run(task, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(busy_app, "_execute_action", run)
    await busy_app._check_due_tasks()
    await asyncio.wait_for(started.wait(), 5)
    assert await busy_app.stop_task("cookbook_serve")
