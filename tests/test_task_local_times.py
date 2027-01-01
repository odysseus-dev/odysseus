"""Tasks made in chat use the user's clock, like the calendar."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src import clean_agent_preview as preview
from src.user_time import clear_user_time_context, now_user_local, set_user_timezone

TOKYO = ZoneInfo("Asia/Tokyo")


@pytest.fixture
def tokyo():
    set_user_timezone("Asia/Tokyo", 540)
    yield
    clear_user_time_context()


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import core.database as database

    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}")
    database.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", session)
    from src.tools.system import do_manage_tasks

    def call(**args):
        return asyncio.run(do_manage_tasks(json.dumps(args), owner="alice"))

    def saved(task_id):
        with session() as db:
            return db.get(database.ScheduledTask, task_id)

    return call, saved


def local(run):
    return run.replace(tzinfo=timezone.utc).astimezone(TOKYO)


def ajax(user_text="", **args):
    preview.split_local_times("manage_tasks", args, user_text)
    return args


def test_a_reminder_for_nine_rings_at_nine_where_the_user_is(tokyo, tasks):
    call, saved = tasks
    day = (now_user_local() + timedelta(days=2)).date()
    for text in (f"{day}T09:00", f"{day}T09:00:00Z", f"{day}T09:00:00+09:00"):
        made = call(**ajax(action="create", name="Bank", prompt="Call the bank", schedule="once", scheduled_date=text))
        assert local(saved(made["task_id"]).next_run) == datetime(day.year, day.month, day.day, 9, tzinfo=TOKYO)
        assert "09:00 (Asia/Tokyo)" in made["response"]


def test_weekday_tasks_keep_their_days_across_midnight(tokyo, tasks):
    call, saved = tasks
    made = call(**ajax(action="create", name="News", prompt="News", scheduled_time="08:00",
                       weekdays=["monday", "tuesday", "wednesday", "thursday", "friday"]))
    task = saved(made["task_id"])
    assert (task.timezone, task.cron_expression) == ("Asia/Tokyo", "0 8 * * 1,2,3,4,5")
    assert local(task.next_run).hour == 8 and local(task.next_run).weekday() < 5

    call(**ajax(action="edit", task_id=made["task_id"], scheduled_time="09:00"))
    task = saved(made["task_id"])
    assert task.cron_expression.startswith("0 9 ") and local(task.next_run).hour == 9
    assert call(action="resume", task_id=made["task_id"])["exit_code"] == 0
    assert local(saved(made["task_id"]).next_run).hour == 9


def test_without_a_zone_times_stay_utc(tasks):
    call, saved = tasks
    made = call(action="create", name="Old", prompt="x", schedule="daily", scheduled_time="08:00")
    task = saved(made["task_id"])
    assert task.timezone is None and task.next_run.hour == 8


def test_retiming_a_utc_task_asks_for_its_days_when_they_would_shift(tokyo, tasks):
    call, saved = tasks
    late = call(action="create", name="Late", prompt="x", schedule="cron", cron_expression="0 23 * * 0-4")
    refused = call(**ajax(action="edit", task_id=late["task_id"], scheduled_time="09:00"))
    assert "weekdays" in refused["error"] and saved(late["task_id"]).timezone is None
    call(**ajax(action="edit", task_id=late["task_id"], scheduled_time="09:00", weekdays=["monday"]))
    task = saved(late["task_id"])
    assert task.timezone == "Asia/Tokyo" and local(task.next_run).strftime("%a %H") == "Mon 09"


def test_an_edit_that_misses_the_time_says_so(tokyo, tasks):
    call, _saved = tasks
    made = call(**ajax(action="create", name="News", prompt="News", schedule="daily", scheduled_time="08:00"))
    told = call(**ajax(action="edit", task_id=made["task_id"], prompt="News at 9am"))["response"]
    assert "schedule was not changed" in told and "08:00 (Asia/Tokyo)" in told


def test_unknown_zone_is_named(tasks):
    call, _saved = tasks
    assert "Mars/Base" in call(action="create", name="x", prompt="x", scheduled_time="08:00", timezone="Mars/Base")["error"]


@pytest.mark.parametrize("model_day", ["2027-01-02", "2027-01-03", "2027-01-04", "2027-01-05"])
def test_an_event_lands_on_the_weekday_the_user_named(monkeypatch, model_day):
    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 1, 5, tzinfo=TOKYO))
    args = {"action": "create_event", "local_start": f"{model_day}T09:30", "local_end": f"{model_day}T10:00"}
    preview.split_local_times("manage_calendar", args, "add dentist monday 9:30 to 10")
    assert args["local_start"] == {"date": "2027-01-04", "time": "09:30"}
    assert args["local_end"] == {"date": "2027-01-04", "time": "10:00"}


@pytest.mark.parametrize("text, args, expected", [
    ("move the dentist from monday to tuesday at 11", {"action": "update_event", "local_start": "2027-01-06T11:00"}, "2027-01-05"),
    ("add lunch on monday 11 january", {"action": "create_event", "local_start": "2027-01-11T12:00"}, "2027-01-11"),
    ("add gym monday and friday", {"action": "create_event", "local_start": "2027-01-02T12:00"}, "2027-01-02"),
    ("lunch tomorrow", {"action": "create_event", "local_start": "2027-01-02T12:00"}, "2027-01-02"),
    ("add drinks friday", {"action": "create_event", "local_start": "2027-01-07T12:00"}, "2027-01-08"),
    ("dentist next monday", {"action": "create_event", "local_start": "2027-01-11T12:00"}, "2027-01-11"),
])
def test_named_weekday_edge_cases(monkeypatch, text, args, expected):
    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 1, 5, tzinfo=TOKYO))
    preview.split_local_times("manage_calendar", args, text)
    assert args["local_start"]["date"] == expected


def test_one_day_lists_move_too_but_weeks_do_not(monkeypatch):
    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 1, 5, tzinfo=TOKYO))
    day = {"action": "list_events", "start": "2027-01-07T00:00:00", "end": "2027-01-08T00:00:00"}
    preview.split_local_times("manage_calendar", day, "clear everything on friday")
    assert (day["start"], day["end"]) == ("2027-01-08T00:00:00", "2027-01-09T00:00:00")
    week = {"action": "list_events", "start": "2027-01-04", "end": "2027-01-11"}
    preview.split_local_times("manage_calendar", week, "what is on from friday")
    assert week["start"] == "2027-01-04"


def test_a_plan_told_in_the_third_person_is_still_only_a_promise():
    assert preview.action_promise_response(
        "The user wants an HTML page with a big red button. I'll create a simple HTML page with a prominent red button.")
    assert not preview.action_promise_response("The user manual is attached. It has 12 pages.")
