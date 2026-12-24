"""Tasks from before permissions were stored: nothing grants one but their owner, by hand."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

import core.auth
import core.database as database
from core.database import ScheduledTask, TaskRun
from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from routes.task import task_routes
from src import task_scheduler
from src.agent_runtime.authority import restore_task_authority, seal_task_authority, task_operation
from tests.helpers.database import isolated_session_database


@pytest.fixture
def tasks(monkeypatch, tmp_path):
    accounts = SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin",
                               get_user_created_stamp=lambda user: 1.0, get_privileges=lambda user: {})
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(core.auth, "AuthManager", lambda *args, **kwargs: accounts)
    monkeypatch.setattr(core.auth, "get_auth_manager", lambda: accounts)
    with isolated_session_database(tmp_path) as (_manager, isolated):
        monkeypatch.setattr(task_routes, "SessionLocal", isolated.SessionLocal)
        yield isolated.SessionLocal


def _request(user="alice", **headers):
    return SimpleNamespace(state=SimpleNamespace(current_user=user), headers=headers)


def _call(path, *args, method="POST"):
    router = task_routes.setup_task_routes(MagicMock())
    return next(route.endpoint for route in router.routes
                if route.path == path and method in route.methods)(*args)


def _allow(task_id, request=None):
    return _call("/api/tasks/{task_id}/allow", request or _request(), task_id)


def _add(sessions, task_id="old", *, owner="alice", action="daily_brief", status="active", error=None, **fields):
    with sessions() as db:
        db.add(ScheduledTask(id=task_id, owner=owner, name=task_id, task_type="action", action=action,
                             schedule="daily", scheduled_time="03:00", status=status, **fields))
        if error:
            db.add(TaskRun(id=task_id + "-run", task_id=task_id, status="skipped", error=error))
        db.commit()


def _may_run(sessions, task_id="old"):
    with sessions() as db:
        task = db.get(ScheduledTask, task_id)
        return restore_task_authority(
            task.request_authority_json, task.prompt, task.task_type, task.action, owner=task.owner,
        ).permits(task_operation(task.task_type, task.action, task.prompt))


@pytest.mark.parametrize("snapshot", [None, "", "{}", "not json", '{"task_input": ["other", "action", "x"]}'])
async def test_the_owner_sees_and_allows_a_task_without_permission(tasks, snapshot):
    _add(tasks, request_authority_json=snapshot)
    listed = await _call("/api/tasks/{task_id}", _request(), "old", method="GET")
    assert listed["needs_permission"] is True and not _may_run(tasks)
    allowed = await _allow("old")
    assert allowed["task"]["needs_permission"] is False and _may_run(tasks)


async def test_only_the_owner_can_allow_it_and_never_a_tool(tasks):
    _add(tasks)
    _add(tasks, "serve", action="cookbook_serve")
    refused = [("old", _request("bob"), 403), ("missing", _request(), 404),
               ("old", _request(**{INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}), 403),
               # An action for administrators stays one.
               ("serve", _request(), 403)]
    for task_id, request, status in refused:
        with pytest.raises(HTTPException) as failure:
            await _allow(task_id, request)
        assert failure.value.status_code == status
    assert not _may_run(tasks) and not _may_run(tasks, "serve")


@pytest.mark.parametrize("error, status", [
    *((message, "active") for message in sorted(task_scheduler.PERMISSION_PAUSE_ERRORS)),
    ("Something else", "paused"), (None, "paused"),
])
async def test_only_a_pause_for_want_of_permission_ends_with_it(tasks, error, status):
    _add(tasks, status="paused", error=error)
    task = (await _allow("old"))["task"]
    assert task["status"] == status and (task["next_run"] is not None) is (status == "active")
    assert _may_run(tasks)


async def test_a_limited_task_is_not_offered_for_permission(tasks):
    """A model created it with less than its action needs. That is no gap to fill with one click."""
    snapshot = seal_task_authority(None, "action", "daily_brief", owner="alice", parent_authority=None)
    _add(tasks, request_authority_json=snapshot)
    task = (await _allow("old"))["task"]
    assert task["needs_permission"] is False and not _may_run(tasks)


async def test_the_run_says_what_to_do(tasks, monkeypatch):
    _add(tasks)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: default)
    with tasks() as db:
        text, ok = await task_scheduler.TaskScheduler(session_manager=None)._execute_action(
            db.get(ScheduledTask, "old"))
    assert not ok and text == task_scheduler.TASK_NEEDS_PERMISSION
