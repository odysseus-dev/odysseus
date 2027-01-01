"""Ajax knows the time, and "in 20 minutes" is counted from it."""
from datetime import datetime, timedelta, timezone

import pytest

from src.clean_agent_preview import add_clock, match_relative_start

NOW = datetime(2027, 1, 1, 23, 50, tzinfo=timezone(timedelta(hours=9)))


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr("src.user_time.now_user_local", lambda now=None: NOW)


@pytest.mark.parametrize("text, day, clock", [
    ("Remind me to water the plants in 20 minutes", "2027-01-02", "00:10"),
    ("remind me in an hour to call mom", "2027-01-02", "00:50"),
    ("Set a reminder for 5 mins from now: pizza", "2027-01-01", "23:55"),
    ("remind me in half an hour", "2027-01-02", "00:20"),
])
def test_delay_is_counted_from_now(text, day, clock):
    args = {"action": "create_event", "summary": "x", "dtstart": "2027-01-02T12:00", "timezone": "UTC",
            "reminder_minutes": 120}
    match_relative_start(args, text)
    assert args == {"action": "create_event", "summary": "x", "reminder_minutes": 0,
                    "local_start": {"date": day, "time": clock}}


def test_reminder_at_a_stated_time_rings_at_that_time():
    args = {"action": "create_event", "local_start": {"date": "2027-01-01", "time": "21:00"}, "reminder_minutes": 30}
    match_relative_start(args, "Remind me tonight at 9 to lock the door")
    assert args["local_start"]["time"] == "21:00" and args["reminder_minutes"] == 0


@pytest.mark.parametrize("action, text", [
    ("create_event", "Dentist tomorrow at 4pm, remind me 30 minutes before"),
    ("create_event", "Meeting tomorrow at 3pm for 2 hours"),
    ("list_events", "what is on in 20 minutes?"),
])
def test_other_requests_are_left_alone(action, text):
    args = {"action": action, "local_start": {"date": "2027-01-02", "time": "16:00"}, "reminder_minutes": 30}
    before = dict(args)
    match_relative_start(args, text)
    assert args == before


def test_clock_stands_before_the_request():
    history = [{"role": "system", "content": "s"}, {"role": "user", "content": "what time is it?"},
               {"role": "user", "content": "mail", "metadata": {"trusted": False}}]
    add_clock(history)
    assert [m["role"] for m in history] == ["system", "user", "user", "user"]
    assert "11:50 PM" in history[1]["content"] and history[1]["metadata"]["trusted"] is False
    assert history[2]["content"] == "what time is it?"
