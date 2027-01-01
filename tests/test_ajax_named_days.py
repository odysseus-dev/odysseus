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
