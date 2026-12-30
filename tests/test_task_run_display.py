"""Cancelled task runs should explain why they ended in every task view."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from core.database import Base, ScheduledTask, TaskRun
from routes.task import task_routes


def test_task_views_distinguish_foreground_pause_from_user_stop(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(task_routes, "SessionLocal", sessions)
    monkeypatch.setattr(task_routes, "get_current_user", lambda request: "reader")

    # Same-minute urgency scans are grouped in Activity only if their results match.
    reasons = {"pause": "Paused because Odysseus became active", "stop": "Stopped by user"}
    with sessions.begin() as db:
        for key, reason in reasons.items():
            task = ScheduledTask(id=key, owner="reader", task_type="action", action="check_email_urgency")
            db.add(TaskRun(
                id=key, task=task, started_at=datetime(2026, 1, 1, 12),
                status="aborted", result="Starting…", error=reason,
            ))

    app = FastAPI()
    app.include_router(task_routes.setup_task_routes(AsyncMock()))
    with TestClient(app) as client:
        recent = client.get("/api/tasks/runs/recent").json()["runs"]
        assert {r["task_id"]: r["result"] for r in recent} == reasons
        tasks = client.get("/api/tasks?include_last_run=true").json()["tasks"]
        assert {t["id"]: t["last_run_result"] for t in tasks} == reasons
        for key, reason in reasons.items():
            (run,) = client.get(f"/api/tasks/{key}/runs").json()["runs"]
            assert run["status"] == "aborted"
            assert run["result"] == run["error"] == reason


@pytest.mark.parametrize("progress", [
    "Starting...", "Queued — waiting for a free slot…", "Queued — waiting for Odysseus to be idle…",
])
def test_aborted_run_replaces_only_the_displayed_progress(progress):
    run = TaskRun(status="aborted", result=progress, error="Stopped by user")
    assert task_routes._run_to_dict(run)["result"] == "Stopped by user"
    assert run.result == progress


@pytest.mark.parametrize(("status", "result", "error"), [
    ("aborted", "Starting…\nFirst part complete", "Stopped by user"),
    ("aborted", "Starting…", None),
    ("aborted", "Starting…", "  "),
    ("running", "Starting…", None),
    ("queued", "Queued — waiting for a free slot…", None),
    ("success", "Briefing complete", None),
    ("error", "Starting…", "Task failed"),
    ("skipped", None, "No changes"),
])
def test_run_preserves_other_results(status, result, error):
    data = task_routes._run_to_dict(TaskRun(status=status, result=result, error=error))
    assert (data["status"], data["result"], data["error"]) == (status, result, error)
