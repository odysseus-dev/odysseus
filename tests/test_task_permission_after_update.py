"""Tasks from before permissions were stored: their owner allows them, except those the app made itself."""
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


async def _allow(task_id, request=None):
    if request is None:
        request = _request()
        shown = await _call("/api/tasks/{task_id}", request, task_id, method="GET")
        if shown.get("permission_revision"):
            request.headers["if-match"] = f'"{shown["permission_revision"]}"'
    return await _call("/api/tasks/{task_id}/allow", request or _request(), task_id)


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


async def _start(sessions, owner="alice"):
    await task_scheduler.TaskScheduler(session_manager=None).ensure_defaults(owner)
    with sessions() as db:
        return {task.action: (task.status, task.next_run) for task in db.query(ScheduledTask).filter_by(owner=owner)}


async def test_a_built_in_task_continues_after_the_update(tasks, monkeypatch):
    monkeypatch.setattr("routes.prefs_routes._load_for_user", lambda owner: {"tasks_enabled": True})
    message = min(task_scheduler.PERMISSION_PAUSE_ERRORS)
    _add(tasks, "ran", action="audit_skills", status="paused", error=message)
    _add(tasks, "off", action="tidy_documents", status="paused")
    after = await _start(tasks)
    assert after["audit_skills"][0] == "active" and after["audit_skills"][1] is not None
    assert after["tidy_documents"][0] == "paused"
    assert _may_run(tasks, "ran") and _may_run(tasks, "off")


@pytest.mark.parametrize("fields", [
    dict(action="daily_brief"),
    dict(action="audit_skills", prompt="Also mail me the result"),
    dict(action="audit_skills", request_authority_json="not json"),
])
async def test_the_update_allows_nothing_else(tasks, monkeypatch, fields):
    """Not another action, not one with a text of its own, and not one whose permission is broken."""
    monkeypatch.setattr("routes.prefs_routes._load_for_user", lambda owner: {"tasks_enabled": True})
    _add(tasks, **fields)
    await _start(tasks)
    assert not _may_run(tasks)


@pytest.mark.parametrize("fields", [
    dict(prompt="Also mail me the result"),
    dict(request_authority_json="not json"),
    dict(prompt="Also mail me the result", request_authority_json="not json"),
])
async def test_a_task_switched_on_by_the_update_still_needs_permission(tasks, monkeypatch, fields):
    """Built-in tasks are switched on for someone who never opened Tasks. That is not a permission."""
    monkeypatch.setattr("routes.prefs_routes._load_for_user", lambda owner: {})
    _add(tasks, action="audit_skills", status="paused", **fields)
    after = await _start(tasks)
    assert after["audit_skills"][0] == "active"
    assert not _may_run(tasks)


async def test_a_limited_built_in_task_stays_limited(tasks, monkeypatch):
    monkeypatch.setattr("routes.prefs_routes._load_for_user", lambda owner: {"tasks_enabled": True})
    _add(tasks, action="audit_skills", request_authority_json=seal_task_authority(
        None, "action", "audit_skills", owner="alice", parent_authority=None))
    await _start(tasks)
    assert not _may_run(tasks)

@pytest.mark.parametrize("field,value", [("prompt", "Changed"), ("scheduled_time", "05:00"),
                                         ("output_target", "email:self"), ("action", "weekly_brief")])
async def test_stale_or_missing_approval_cannot_resume_a_task(tasks, field, value):
    _add(tasks)
    shown = await _call("/api/tasks/{task_id}", _request(), "old", method="GET")
    with tasks() as db:
        setattr(db.get(ScheduledTask, "old"), field, value)
        db.commit()
    for headers in ({}, {"if-match": f'"{shown["permission_revision"]}"'}):
        with pytest.raises(HTTPException) as failure:
            await _allow("old", _request(**headers))
        assert failure.value.status_code == 412
    with tasks() as db:
        assert db.get(ScheduledTask, "old").request_authority_json is None


async def test_second_approval_of_an_already_sealed_revision_is_stale(tasks):
    _add(tasks)
    shown = await _call("/api/tasks/{task_id}", _request(), "old", method="GET")
    request = _request(**{"if-match": f'"{shown["permission_revision"]}"'})
    await _allow("old", request)
    with pytest.raises(HTTPException) as stale:
        await _allow("old", request)
    assert stale.value.status_code == 412 and _may_run(tasks)


@pytest.mark.parametrize("fields,routine,approved", [
    (dict(trigger_type="event", trigger_event="memory_added", trigger_count=5),
     dict(trigger_counter=3, run_count=2, next_run="now", last_run="now"), True),
    (dict(), dict(run_count=2, last_run="now"), True),
    (dict(), dict(next_run="now"), False),
    (dict(trigger_type="event", trigger_event="memory_added", trigger_count=5), dict(trigger_count=1), False),
    (dict(trigger_type="event", trigger_event="memory_added", trigger_count=5),
     dict(trigger_event="session_created"), False),
])
async def test_only_routine_activity_leaves_a_shown_task_approvable(tasks, fields, routine, approved):
    from datetime import datetime
    _add(tasks, **fields)
    shown = await _call("/api/tasks/{task_id}", _request(), "old", method="GET")
    with tasks() as db:
        for name, value in routine.items():
            setattr(db.get(ScheduledTask, "old"), name, datetime(2030, 1, 1) if value == "now" else value)
        db.commit()
    request = _request(**{"if-match": f'"{shown["permission_revision"]}"'})
    if approved:
        await _allow("old", request)
    else:
        with pytest.raises(HTTPException) as stale:
            await _allow("old", request)
        assert stale.value.status_code == 412
    assert _may_run(tasks) is approved


def test_a_new_task_column_counts_as_a_change_until_someone_decides_otherwise():
    """Leaving a column out is a decision about permissions, so the list is closed."""
    assert task_routes._ROUTINE_TASK_FIELDS == {"trigger_counter", "last_run", "run_count", "updated_at"}
    assert task_routes._ROUTINE_TASK_FIELDS < {column.name for column in ScheduledTask.__table__.columns}


@pytest.mark.parametrize("how", ["allow", "resume", "agent"])
async def test_a_check_in_resumes_at_the_local_time_of_its_assistant(tasks, monkeypatch, how):
    from src.tools import system

    with tasks() as db:
        db.add(database.CrewMember(id="crew", owner="alice", name="Assistant", timezone="Asia/Tokyo"))
        db.commit()
    _add(tasks, status="paused", error=sorted(task_scheduler.PERMISSION_PAUSE_ERRORS)[0], crew_member_id="crew")
    with tasks() as db:
        db.get(ScheduledTask, "old").scheduled_time = "09:00"
        db.commit()

    if how == "allow":
        assert (await _allow("old"))["task"]["status"] == "active"
    elif how == "resume":
        assert (await _call("/api/tasks/{task_id}/resume", _request(), "old"))["status"] == "active"
    else:
        answer = await system.do_manage_tasks('{"action": "resume", "task_id": "old"}', owner="alice")
        assert answer["exit_code"] == 0, answer
    with tasks() as db:
        # 9:00 in Tokyo is midnight UTC, all year.
        assert db.get(ScheduledTask, "old").next_run.strftime("%H:%M") == "00:00"


def _add_check_in(sessions, **fields):
    with sessions() as db:
        db.add(database.CrewMember(id="crew", owner="alice", name="Assistant", timezone="Asia/Tokyo"))
        db.commit()
    _add(sessions, crew_member_id="crew", **fields)


@pytest.mark.parametrize("change, clock", [
    ({"scheduled_time": "10:00"}, "01:00"),
    ({"schedule": "cron", "cron_expression": "30 10 * * *"}, "01:30"),
])
async def test_an_edited_check_in_runs_at_the_local_time_of_its_assistant(tasks, change, clock):
    _add_check_in(tasks)
    edited = await _call("/api/tasks/{task_id}", _request(), "old", task_routes.TaskUpdate(**change), method="PUT")
    # The form needs the zone to show and send the time as it is stored.
    assert edited["timezone"] == "Asia/Tokyo"
    assert edited["next_run"].endswith(f"T{clock}:00Z")


async def test_the_agent_edits_a_check_in_in_the_time_zone_that_it_was_shown(tasks):
    from src.tools import system

    _add_check_in(tasks)
    _add(tasks, "plain")
    listed = (await system.do_manage_tasks('{"action": "list"}', owner="alice"))["response"]
    assert listed.count("in Asia/Tokyo time") == 1

    answer = await system.do_manage_tasks(
        '{"action": "edit", "task_id": "old", "scheduled_time": "10:00"}', owner="alice")
    assert "in Asia/Tokyo time, not UTC" in answer["response"] and "T01:00:00Z" in answer["response"]
    with tasks() as db:
        assert db.get(ScheduledTask, "old").next_run.strftime("%H:%M") == "01:00"


async def test_a_task_without_an_assistant_stays_in_utc(tasks):
    from src.tools import system

    _add(tasks)
    edited = await _call("/api/tasks/{task_id}", _request(), "old",
                         task_routes.TaskUpdate(scheduled_time="10:00"), method="PUT")
    assert edited["timezone"] is None and edited["next_run"].endswith("T10:00:00Z")
    answer = await system.do_manage_tasks(
        '{"action": "edit", "task_id": "old", "scheduled_time": "11:00"}', owner="alice")
    assert answer["response"] == "Updated task 'old': scheduled_time"


@pytest.mark.parametrize("schedule,extra,expected_utc", [
    ("weekly", {"scheduled_day": 6}, "2026-11-01T06:30:00Z"),
    ("daily", {}, "2026-11-01T06:30:00Z"),
    ("monthly", {"scheduled_day": 1}, "2026-11-01T06:30:00Z"),
])
def test_compute_next_run_stays_in_future_during_dst_fallback_hour(schedule, extra, expected_utc):
    from datetime import datetime

    # 2026-11-01T06:15Z is the second 01:15 (EST, fold=1) in America/New_York.
    now = datetime(2026, 11, 1, 6, 15)
    nxt = task_scheduler.compute_next_run(
        schedule, "01:30", after=now, tz_name="America/New_York", **extra)
    assert nxt is not None and nxt > now
    assert nxt.isoformat() + "Z" == expected_utc


async def test_editing_weekly_check_in_during_dst_fallback_stays_in_future(tasks, monkeypatch):
    from datetime import datetime
    from src.tools import system

    fixed_now = datetime(2026, 11, 1, 6, 15)
    monkeypatch.setattr(task_scheduler, "_utcnow", lambda: fixed_now)
    with tasks() as db:
        db.add(database.CrewMember(id="crew", owner="alice", name="Assistant", timezone="America/New_York"))
        db.commit()
    _add(tasks, crew_member_id="crew")

    edited = await _call(
        "/api/tasks/{task_id}", _request(), "old",
        task_routes.TaskUpdate(schedule="weekly", scheduled_day=6, scheduled_time="01:30"),
        method="PUT",
    )
    assert edited["timezone"] == "America/New_York"
    assert edited["next_run"] == "2026-11-01T06:30:00Z"

    answer = await system.do_manage_tasks(
        '{"action": "edit", "task_id": "old", "schedule": "weekly", "scheduled_day": 6, "scheduled_time": "01:30"}',
        owner="alice",
    )
    assert answer["exit_code"] == 0, answer
    assert "2026-11-01T06:30:00Z" in answer["response"]
    with tasks() as db:
        stored = db.get(ScheduledTask, "old").next_run
        assert stored > fixed_now and stored == datetime(2026, 11, 1, 6, 30)
