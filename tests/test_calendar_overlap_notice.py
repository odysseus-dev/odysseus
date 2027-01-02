"""Booking a time that is taken says so, and names what is there."""
import json
from datetime import timedelta

from src.tools.calendar import calendar_result_for_model, do_manage_calendar
from tests.test_calendar_list_repeating_events import MONDAY, add  # noqa: F401


async def book(action="create_event", **fields):
    result = await do_manage_calendar(json.dumps({"action": action, **fields}), owner="alice")
    assert result["exit_code"] == 0, result
    return result


async def booked(hour, minutes=60, **fields):
    start = MONDAY + timedelta(hours=hour)
    return await book(summary="Nora", dtstart=start.isoformat(),
                      dtend=(start + timedelta(minutes=minutes)).isoformat(), **fields)


async def test_a_taken_time_names_the_other_event(add):  # noqa: F811
    add("budget", MONDAY + timedelta(hours=10), is_utc=(await booked(20))["is_utc"])
    result = await booked(10.5)
    assert "NOT free" in result["response"] and "[Budget](#event-budget)" in result["response"]
    assert "NOT free" in calendar_result_for_model(result)["response"]


async def test_a_repeating_event_counts_on_its_dates(add):  # noqa: F811
    utc = (await booked(20))["is_utc"]
    add("standup", MONDAY - timedelta(days=14) + timedelta(hours=10), "FREQ=WEEKLY", is_utc=utc)
    add("tuesdays", MONDAY - timedelta(days=13) + timedelta(hours=10), "FREQ=WEEKLY", is_utc=utc)
    text = (await booked(10))["response"]
    assert "Standup" in text and "Tuesdays" not in text


async def test_a_free_time_says_nothing(add):  # noqa: F811
    utc = (await booked(20))["is_utc"]
    add("before", MONDAY + timedelta(hours=9), is_utc=utc)
    add("after", MONDAY + timedelta(hours=11), is_utc=utc)
    add("holiday", MONDAY, length=timedelta(days=1), all_day=True)
    add("cancelled", MONDAY + timedelta(hours=10), is_utc=utc, status="cancelled")
    assert "NOT free" not in (await booked(10))["response"]


async def test_moving_an_event_checks_the_new_time_and_a_new_title_does_not(add):  # noqa: F811
    first = await booked(15)
    add("budget", MONDAY + timedelta(hours=10), is_utc=first["is_utc"])
    start = MONDAY + timedelta(hours=10)
    moved = await book("update_event", uid=first["uid"], dtstart=start.isoformat())
    assert "NOT free" in moved["response"]
    assert "NOT free" not in (await book("update_event", uid=first["uid"], summary="Nora again"))["response"]
