"""A reminder for "the evening before" rings in the evening, not 24 hours before."""

from datetime import date

import pytest

from src import clean_agent_preview as preview
from src.date_facts import date_facts, day_before_clock
from tests.test_calendar_reminder_minutes_parsing import _bind_temp_db  # noqa: F401


@pytest.mark.parametrize("text, clock", [
    ("remind me the evening before", "19:00"),
    ("Remind me the night before my flight at 7am", "20:00"),
    ("remind me the day before at 6pm", "18:00"),
    ("with a reminder at 6:30 pm the day before", "18:30"),
    ("the evening before at 8", "20:00"),
    ("remind me a day before", None),
    ("the dentist is at 10am, remind me 30 minutes before", None),
])
def test_clock_of_the_day_before(text, clock):
    assert day_before_clock(text) == clock


@pytest.mark.parametrize("text, args, expected", [
    ("Dentist on 14 April 2027 at 10am, remind me the evening before",
     {"local_start": {"date": "2027-04-14", "time": "10:00"}, "reminder_minutes": 1440},
     {"local_start": {"date": "2027-04-14", "time": "10:00"}, "reminder": "the day before at 19:00"}),
    ("Remind me the evening before my flight on 20 April 2027 at 7am to pack",
     {"local_start": {"date": "2027-04-19", "time": "07:00"}, "timezone": "Asia/Tokyo"},
     {"local_start": {"date": "2027-04-19", "time": "19:00"}, "reminder_minutes": 0}),
    ("Dentist on 14 April 2027 at 10am, remind me a day before",
     {"local_start": {"date": "2027-04-14", "time": "10:00"}, "reminder_minutes": 1440},
     {"local_start": {"date": "2027-04-14", "time": "10:00"}, "reminder_minutes": 1440}),
])
def test_call_gets_the_time_the_user_named(text, args, expected):
    args = {"action": "create_event", **args}
    preview.match_day_before(args, text)
    assert args == {"action": "create_event", **expected}


@pytest.mark.parametrize("reminder, minutes", [
    ("the day before at 19:00", 900), ("Rings 1 day before at 6pm", 960), ("1 day before", 1440), (-1440, 1440), ("2 days", 2880),
])
async def test_calendar_reads_the_day_before(reminder, minutes):
    import json
    from src.tool_implementations import do_manage_calendar
    result = await do_manage_calendar(json.dumps({
        "action": "create_event", "summary": f"Dentist {minutes} {reminder}", "dtstart": "2030-01-02T10:00:00", "reminder": reminder,
    }), owner="tester-day-before")
    assert result["reminder_minutes"] == minutes, result


async def test_unreadable_reminder_keeps_the_one_that_is_set():
    import json
    from src.tool_implementations import do_manage_calendar

    async def call(**args):
        return await do_manage_calendar(json.dumps(args), owner="tester-keeps")
    made = await call(action="create_event", summary="Flight", dtstart="2030-01-02T10:00:00", reminder_minutes=30)
    failed = await call(action="update_event", uid=made["uid"], reminder="some time earlier")
    assert failed["exit_code"] == 1 and "Could not read" in failed["error"]
    kept = await call(action="update_event", uid=made["uid"], location="Gate 4")
    assert kept["has_reminder"]
    assert not (await call(action="update_event", uid=made["uid"], reminder="off"))["has_reminder"]


def test_model_is_told_the_moment():
    facts = date_facts("Set a reminder for the night before 22 April 2027: take out the trash", date(2027, 1, 2))
    assert "Wednesday 2027-04-21 20:00, once" in facts
    assert "once" not in date_facts("Dentist on 22 April 2027, remind me a day before", date(2027, 1, 2))
