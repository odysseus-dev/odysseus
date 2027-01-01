"""The assistant finds an all-day event on its own day, whatever the time zone of the user."""
import json
from datetime import datetime, timedelta

import pytest

from src.tools.calendar import do_manage_calendar
from src.user_time import clear_user_time_context, set_user_timezone
from tests.test_calendar_list_repeating_events import add  # noqa: F401

DAY = datetime(2027, 1, 5)
ONE_DAY = timedelta(days=1)
# The Calendar form saves a one-day event with the same start and end.
FORM = timedelta(0)


@pytest.fixture(params=["America/Toronto", "UTC", "Asia/Tokyo", None])
def zone(request):
    set_user_timezone(request.param)
    yield request.param
    clear_user_time_context()


async def titles(**options):
    result = await do_manage_calendar(json.dumps({"action": "list_events", **options}), owner="alice")
    assert result["exit_code"] == 0, result
    return sorted(event["uid"] for event in result["events"])


@pytest.mark.parametrize("start, end", [
    ("2027-01-05", "2027-01-06"), ("2027-01-05", "2027-01-05"), ("2027-01-05T00:00:00", "2027-01-05T23:59:59"),
    ("2027-01-05T00:00", "2027-01-05T08:00"), ("2027-01-05T09:00", "2027-01-05T17:00"),
    ("2027-01-05T00:00:00Z", "2027-01-06T00:00:00Z"),
])
async def test_a_day_has_its_own_all_day_events(add, zone, start, end):  # noqa: F811
    for offset in (-1, 0, 1):
        day = DAY + offset * ONE_DAY
        add(f"form {day.day}", day, length=FORM, all_day=True)
        add(f"import {day.day}", day, length=ONE_DAY, all_day=True)
        add(f"weekly {day.day}", day - timedelta(days=14), "FREQ=WEEKLY", length=FORM, all_day=True)
    add("trip", DAY - ONE_DAY, length=3 * ONE_DAY, all_day=True)

    assert await titles(start=start, end=end) == ["form 5", "import 5", "trip", "weekly 5"]


async def test_a_missing_end_or_start_still_lists_two_weeks(add, zone):  # noqa: F811
    for offset in (-1, 0, 13, 14):
        add(f"day {offset}", DAY + offset * ONE_DAY, length=FORM, all_day=True)
    assert await titles(start="2027-01-05") == ["day 0", "day 13"]

    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    add("tomorrow", today + ONE_DAY, length=FORM, all_day=True)
    add("in three weeks", today + 21 * ONE_DAY, length=FORM, all_day=True)
    assert "tomorrow" in await titles() and "in three weeks" not in await titles()


async def test_timed_events_keep_the_clock_of_the_user(add):  # noqa: F811
    set_user_timezone("America/Toronto")
    try:
        add("late call", datetime(2027, 1, 6, 3), is_utc=True)
        add("next morning", datetime(2027, 1, 6, 13), is_utc=True)
        add("no length", datetime(2027, 1, 5, 4), length=FORM, is_utc=True)
        assert await titles(start="2027-01-05", end="2027-01-06") == ["late call"]
    finally:
        clear_user_time_context()


async def test_a_stored_time_does_not_move_an_all_day_event_to_the_next_day(add):  # noqa: F811
    """The assistant saves an all-day event that it was given with a time at 05:00, midnight in Toronto."""
    set_user_timezone("America/Toronto")
    try:
        add("birthday", DAY + timedelta(hours=5), length=ONE_DAY, all_day=True)
        add("weekly", DAY + timedelta(days=-14, hours=5), "FREQ=WEEKLY", length=ONE_DAY, all_day=True)
        assert await titles(start="2027-01-05T00:00", end="2027-01-05T04:00") == ["birthday", "weekly"]
        assert await titles(start="2027-01-06", end="2027-01-07") == []
    finally:
        clear_user_time_context()


@pytest.mark.parametrize("zone_name, start, end", [
    ("America/Toronto", "2027-11-07T01:30:00-04:00", "2027-11-07T01:30:00-05:00"),
    ("Asia/Tokyo", "2027-11-07T10:00", "2027-11-07T02:00:00Z"),
])
async def test_a_range_that_ends_earlier_on_the_clock_stays_on_its_day(add, zone_name, start, end):  # noqa: F811
    set_user_timezone(zone_name)
    try:
        for day in (6, 7, 8):
            add(f"day {day}", datetime(2027, 11, day), length=FORM, all_day=True)
        assert await titles(start=start, end=end) == ["day 7"]
    finally:
        clear_user_time_context()


@pytest.mark.parametrize("start", ["0001-01-01", "0001-01-01T00:00:00Z"])
async def test_a_range_from_year_one_lists_every_event(add, zone, start):  # noqa: F811
    add("birthday", DAY, length=FORM, all_day=True)
    add("holiday", DAY, "FREQ=WEEKLY;COUNT=1", length=ONE_DAY, all_day=True)
    add("standup", DAY, "FREQ=WEEKLY;COUNT=1")
    if zone == "Asia/Tokyo" and not start.endswith("Z"):
        pytest.skip("This moment does not exist in UTC.")
    assert await titles(start=start, end="2028-01-01") == ["birthday", "holiday", "standup"]
    assert await titles(start=start, end="0001-12-31") == []


async def test_a_daily_event_counts_only_the_days_of_the_range(add):  # noqa: F811
    add("vitamins", DAY - ONE_DAY, "FREQ=DAILY", length=ONE_DAY, all_day=True, description="With breakfast. " * 9)
    result = await do_manage_calendar(json.dumps({
        "action": "list_events", "start": "2027-01-05", "end": (DAY + 1000 * ONE_DAY).isoformat()}), owner="alice")
    assert " 1000 dates in this range" in result["response"]


async def test_a_date_as_a_number_works_with_a_stated_time_zone(add):  # noqa: F811
    add("birthday", DAY, length=FORM, all_day=True)
    assert await titles(start=20270105, end=20270106, timezone="UTC") == ["birthday"]
