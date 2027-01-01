"""Ajax's reminders land on the day the user named."""
from datetime import datetime, timezone

import pytest

from src import clean_agent_preview as preview
from src import user_time


@pytest.fixture(autouse=True)
def friday_afternoon(monkeypatch):
    now = datetime(2027, 1, 1, 17, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(user_time, "now_user_local", lambda _now=None: now)
    monkeypatch.setattr(user_time, "get_user_tz_name", lambda: "UTC")


@pytest.mark.parametrize("text, given, saved", [
    ("Remind me tonight at 11 to feed the cat", "2027-01-02T23:00", "2027-01-01T23:00"),
    ("Remind me tomorrow at 9 to call", "2027-01-03T09:00", "2027-01-02T09:00"),
    ("Remind me the day after tomorrow at 9 to call", "2027-01-04T09:00", "2027-01-03T09:00"),
    ("Remind me in 20 minutes to stretch", "2027-01-01T16:00", "2027-01-01T17:50"),
    ("Remind me tonight at 1 to take the pill", "2027-01-02T01:00", "2027-01-02T01:00"),
    ("Remind me today at 9 to call", "2027-01-02T09:00", "2027-01-02T09:00"),  # 9:00 has passed
    ("Tomorrow remind me of what I did today", "2027-01-05T09:00", "2027-01-05T09:00"),  # two days named
    ("Remind me today about the party on Sunday", "2027-01-03T20:00", "2027-01-03T20:00"),
    ("Remind me on May 4 to call", "2027-05-04T09:00", "2027-05-04T09:00"),
])
@pytest.mark.parametrize("key", ["scheduled_date", "scheduled_time"])
def test_one_off_task(text, given, saved, key):
    args = {"action": "create", "schedule": "once", key: given}
    preview.split_local_times("manage_tasks", args, text)
    assert (args["schedule"], args["scheduled_date"], "scheduled_time" in args) == ("once", saved, False)


def test_repeating_tasks_stay_as_they_are():
    args = {"action": "create", "weekdays": ["monday"], "scheduled_time": "08:00"}
    preview.split_local_times("manage_tasks", args, "Starting today, remind me every Monday at 8")
    assert args["scheduled_time"] == "08:00" and "scheduled_date" not in args


def test_calendar_event_moves_with_its_end():
    args = {"action": "create_event", "summary": "Gym", "local_start": {"date": "2027-01-02", "time": "21:00"},
            "local_end": {"date": "2027-01-02", "time": "22:00"}}
    preview.split_local_times("manage_calendar", args, "Put gym in my calendar tonight at 9")
    assert args["local_start"] == {"date": "2027-01-01", "time": "21:00"}
    assert args["local_end"] == {"date": "2027-01-01", "time": "22:00"}


@pytest.mark.parametrize("text, given, saved", [
    ("Remind me in an hour to call Tom", {}, "2027-01-01T18:30"),
    ("Remind me in 4 minutes to check the oven", {"scheduled_time": "21:07"}, "2027-01-01T17:34"),
    ("Remind me in 4 minutes to check the oven", {"schedule": "daily", "scheduled_time": "21:07"}, "2027-01-01T17:34"),
    ("Remind me at 9pm to lock up", {"scheduled_time": "21:00"}, "2027-01-01T21:00"),
    ("Remind me at 9 to call", {"scheduled_time": "09:00"}, "2027-01-02T09:00"),
    ("Tomorrow at 8 send me the news", {"schedule": "daily", "scheduled_time": "08:00"}, "2027-01-02T08:00"),
    ("Remind me in 4 minutes to check the oven", {"trigger_type": "event", "trigger_event": "message_sent",
                                                  "task_type": "action", "action_name": "tidy_sessions"}, "2027-01-01T17:34"),
    ("Remind me in 4 minutes to check the oven", {"output_target": "session"}, "2027-01-01T17:34"),
    ("Remind me in 4 minutes to check the oven", {"weekdays": ["friday"], "scheduled_time": "21:07"}, "2027-01-01T17:34"),
    ("Remind me at 9pm to lock up", {"schedule": "once", "scheduled_time": "21:00"}, "2027-01-01T21:00"),
    ("Remind me on Monday at 10 to call", {"weekdays": ["monday"], "scheduled_time": "10:00"}, "2027-01-04T10:00"),
    ("Remind me on Friday at 10 to call", {"scheduled_time": "10:00"}, "2027-01-08T10:00"),
    ("Tonight at 11 check the backup", {"scheduled_time": "23:00"}, "2027-01-01T23:00"),
    ("Remind me the day after tomorrow at 9 to call", {"scheduled_time": "09:00"}, "2027-01-03T09:00"),
])
def test_a_reminder_for_one_moment_does_not_run_every_day(text, given, saved):
    args = {"action": "create", "prompt": "Call", **given}
    preview.split_local_times("manage_tasks", args, text)
    if "emind me" in text:
        assert args.pop("output_target") == "reminder"
    assert args == {"action": "create", "prompt": "Call", "schedule": "once", "scheduled_date": saved, "timezone": "UTC"}


@pytest.mark.parametrize("text, given", [
    ("Every day at 9 remind me to stretch", {"scheduled_time": "09:00"}),
    ("Remind me daily at 9 to stretch", {"schedule": "daily", "scheduled_time": "09:00"}),
    ("Send me the news at 8", {"schedule": "daily", "scheduled_time": "08:00"}),
    ("Remind me on Sundays at 9 to call", {"scheduled_time": "09:00"}),
    ("Remind me every Monday at 9 to call", {"weekdays": ["monday"], "scheduled_time": "09:00"}),
    ("Remind me Monday and Friday at 9 to call", {"weekdays": ["monday", "friday"], "scheduled_time": "09:00"}),
    ("Remind me on the 5th at 9 to pay", {"day_of_month": 5, "scheduled_time": "09:00"}),
    ("Starting tomorrow, remind me each morning at 7", {"scheduled_time": "07:00"}),
    ("In 5 minutes start checking my email every hour", {"schedule": "daily", "scheduled_time": "09:00"}),
    ("Remind me in 10 minutes when I open a chat", {"trigger_type": "event", "trigger_event": "session_created"}),
])
def test_other_tasks_keep_their_schedule(text, given):
    args = {"action": "create", **given}
    preview.split_local_times("manage_tasks", args, text)
    args.pop("timezone", None)
    assert args == {"action": "create", **given}


@pytest.mark.parametrize("text, day, saved", [
    ("Remind me at 9pm to lock the door", 2, 1),
    ("Remind me at 9pm to lock the door", 1, 1),
    ("Remind me at 9pm to lock the door", 4, 4),
    ("Remind me at 9pm tomorrow to lock the door", 2, 2),
    ("Remind me at 9pm on Saturday to lock the door", 2, 2),
    ("Remind me at 9pm the next day to lock the door", 2, 2),
    ("Put dinner at 9pm in my calendar", 2, 2),
])
def test_a_time_still_to_come_is_today(text, day, saved):
    event = {"action": "create_event", "local_start": {"date": f"2027-01-0{day}", "time": "21:00"},
             "local_end": {"date": f"2027-01-0{day}", "time": "22:00"}}
    preview.split_local_times("manage_calendar", event, text)
    assert [event[key]["date"] for key in ("local_start", "local_end")] == [f"2027-01-0{saved}"] * 2
    task = {"action": "create", "scheduled_date": f"2027-01-0{day}T21:00"}
    preview.split_local_times("manage_tasks", task, text)
    assert (task["schedule"], task["scheduled_date"]) == ("once", f"2027-01-0{saved}T21:00")


def test_a_passed_time_stays_tomorrow():
    event = {"action": "create_event", "local_start": {"date": "2027-01-02", "time": "09:00"}}
    preview.split_local_times("manage_calendar", event, "Remind me at 9 to call")
    assert event["local_start"]["date"] == "2027-01-02"


@pytest.mark.parametrize("given, used", [
    ({"prompt": "Call the bank"}, "llm"), ({}, "action"), ({"prompt": "x", "action_name": "ssh_command"}, "action")])
def test_an_action_without_a_name_is_a_request_in_words(given, used):
    args = {"action": "create", "task_type": "action", "schedule": "daily", **given}
    preview.split_local_times("manage_tasks", args, "Every day call the bank")
    assert args["task_type"] == used


@pytest.mark.parametrize("text, given", [
    ("Every day at 9 remind me to drink water", {"schedule": "daily", "scheduled_time": "09:00"}),
    ("Remind me tomorrow at 9 what is on my calendar", {"schedule": "once", "scheduled_date": "2027-01-02T09:00"}),
])
def test_a_reminder_task_reminds_and_does_not_act(text, given):
    args = {"action": "create", "prompt": "Drink water", **given}
    for _ in range(2):  # the model may copy its first call
        preview.split_local_times("manage_tasks", args, text)
    assert args["prompt"].count("remind the user of this: Drink water\n") == 1 and args["output_target"] == "notification"


@pytest.mark.parametrize("given", [
    {"name": "Email Anna", "prompt": "Write to her"}, {"prompt": "Email Anna"},
    {"prompt": "Remind me in 2 minutes to email Anna."}])
async def test_a_single_reminder_rings_without_the_model(monkeypatch, given):
    import json

    from src.tools import calendar, system
    saved = []

    async def create(content, owner=None):
        saved.append((json.loads(content), owner))
        return {"response": "Created event", "exit_code": 0}

    monkeypatch.setattr(calendar, "do_manage_calendar", create)
    args = {"action": "create", **given}
    preview.split_local_times("manage_tasks", args, "Remind me in 2 minutes to email Anna")
    assert (await system.do_manage_tasks(json.dumps(args), owner="alice"))["exit_code"] == 0
    assert saved == [({"action": "create_event", "summary": "Email Anna", "reminder_minutes": 0,
                       "local_start": {"date": "2027-01-01", "time": "17:32"}}, "alice")]


@pytest.mark.parametrize("text, saved", [
    ("Remind me in 4 minutes to walk the dog", "17:34"), ("Remind me at 9pm to walk the dog", "21:30"),
    ("Move dinner to 21:30", "21:30")])
def test_a_second_thought_keeps_the_named_delay(text, saved):
    args = {"action": "update_event", "uid": "1", "local_start": {"date": "2027-01-01", "time": "21:30"}, "reminder_minutes": 1}
    preview.split_local_times("manage_calendar", args, text)
    assert args["local_start"] == {"date": "2027-01-01", "time": saved}
    assert args["reminder_minutes"] == (0 if saved == "17:34" else 1)
