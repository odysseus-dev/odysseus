"""The assistant lists a repeating event on each of its dates, as the Calendar does."""
import json
from datetime import datetime, timedelta

import pytest

from backend.agent.compact_responses import preview_tool_result_text
from core import database
from src.tools.calendar import do_manage_calendar
from tests.helpers.database import disposable_database

MONDAY = datetime(2026, 6, 15)


@pytest.fixture
def add(tmp_path, monkeypatch):
    with disposable_database(tmp_path) as sessions:
        monkeypatch.setattr(database, "SessionLocal", sessions)
        with sessions() as db:
            db.add(database.CalendarCal(id="calendar", owner="alice", name="Calendar"))
            db.commit()

        def add_event(uid, start, rrule="", *, length=timedelta(hours=1), **fields):
            with sessions() as db:
                db.add(database.CalendarEvent(uid=uid, calendar_id="calendar", summary=uid.title(), dtstart=start,
                                              dtend=start + length, rrule=rrule, **fields))
                db.commit()
        yield add_event


async def listed(start, end, **options):
    result = await do_manage_calendar(json.dumps({
        "action": "list_events", "start": start.isoformat(), "end": end.isoformat(), **options}), owner="alice")
    assert result["exit_code"] == 0, result
    return result["response"], [(event["uid"], event["dtstart"]) for event in result["events"]]


async def test_repeats_are_listed_on_their_dates_in_order(add):
    add("standup", MONDAY - timedelta(days=14) + timedelta(hours=10), "FREQ=WEEKLY;BYDAY=MO,WE")
    add("dentist", MONDAY + timedelta(days=1, hours=9))
    add("cleaning", MONDAY - timedelta(days=5), "FREQ=WEEKLY", length=timedelta(days=1), all_day=True)
    add("finished", MONDAY - timedelta(days=5), "FREQ=DAILY;COUNT=2")
    add("skipped", MONDAY - timedelta(days=7), "FREQ=WEEKLY", recurrence_exdates=json.dumps(["2026-06-15T00:00"]))
    add("blank rule", MONDAY - timedelta(days=7), " \t")

    text, events = await listed(MONDAY, MONDAY + timedelta(days=7))

    assert events == [
        ("standup", "2026-06-15T10:00:00"), ("dentist", "2026-06-16T09:00:00"),
        ("cleaning", "2026-06-17"), ("standup", "2026-06-17T10:00:00"),
    ]
    # Updates and deletes change the series, so every date names the series and the text says so.
    assert text.count("(#event-standup)") == 2
    assert "Changing or deleting a repeating event changes all of its dates" in text.splitlines()[0]


async def test_a_title_search_finds_a_repeat(add):
    add("standup", MONDAY - timedelta(days=14) + timedelta(hours=10), "FREQ=WEEKLY")
    add("finished standup", MONDAY - timedelta(days=14), "FREQ=WEEKLY;COUNT=1")
    add("dentist", MONDAY + timedelta(hours=9))

    _, events = await listed(MONDAY, MONDAY + timedelta(days=1), query="stand")
    assert events == [("standup", "2026-06-15T10:00:00")]


NOTES = {"description": "Bring the blue notebook. " * 8, "location": "Room 12, Main Street"}
QUOTES = {"description": '"A" "B" ' * 20}


async def test_events_that_repeat_most_take_one_row_when_the_list_is_long(add):
    for hour in range(5):
        add(f"habit {hour}", MONDAY - timedelta(days=30) + timedelta(hours=hour), "FREQ=DAILY", **NOTES)
    add("standup", MONDAY - timedelta(days=14) + timedelta(hours=10), "FREQ=WEEKLY")

    _, events = await listed(MONDAY, MONDAY + timedelta(days=3))
    assert len(events) == 5 * 3 + 1

    text, events = await listed(MONDAY, MONDAY + timedelta(days=14))
    assert [uid for uid, _ in events].count("standup") == 2
    assert "repeats(FREQ=DAILY) 14 dates in this range, first one shown" in text

    text, _ = await listed(MONDAY, MONDAY + timedelta(days=1100), query="habit 0")
    assert "1000+ dates in this range" in text


@pytest.mark.parametrize("count, rule, days, fields", [
    (5, "FREQ=DAILY", 14, NOTES), (1, "FREQ=DAILY", 24, QUOTES),
    (24, "FREQ=WEEKLY", 14, NOTES), (30, "FREQ=WEEKLY", 7, NOTES),
])
async def test_repeats_do_not_push_a_one_time_event_out_of_the_result(add, count, rule, days, fields):
    for number in range(count):
        add(f"00000000-0000-0000-0000-{number:012}", MONDAY - timedelta(days=28) + timedelta(hours=number / 2), rule,
            **fields)
    add("dentist", MONDAY + timedelta(days=days, hours=-1))

    result = await do_manage_calendar(json.dumps({
        "action": "list_events", "start": MONDAY.isoformat(), "end": (MONDAY + timedelta(days=days)).isoformat(),
    }), owner="alice")
    assert "[Dentist](#event-dentist)" in preview_tool_result_text(result, "manage_calendar", {})
    assert " 1 dates" not in result["response"]


@pytest.mark.parametrize("query, found", [("gym", True), ("next week", False), ("friday", False)])
async def test_a_name_is_searched_without_dates(add, query, found):
    add("gym", datetime.utcnow() + timedelta(days=60))
    result = await do_manage_calendar(json.dumps({"action": "list_events", "query": query}), owner="alice")
    assert [event["uid"] for event in result.get("events", [])] == (["gym"] if found else [])
    assert ("needs explicit start/end" in result.get("error", "")) is not found


@pytest.mark.parametrize("engine", ["backend.agent.compact_responses", "src.clean_agent_preview"])
async def test_the_model_gets_each_time_once_on_the_users_clock(add, engine):
    from importlib import import_module
    from src.user_time import clear_user_time_context, set_user_timezone

    set_user_timezone("Asia/Tokyo", 540)
    try:
        created = await do_manage_calendar(json.dumps({
            "action": "create_event", "summary": "Gym", "local_start": {"date": "2027-03-09", "time": "18:00"}}), owner="alice")
        listed = await do_manage_calendar(json.dumps({
            "action": "list_events", "start": "2027-03-09", "end": "2027-03-10"}), owner="alice")
        texts = [import_module(engine).preview_tool_result_text(result, "manage_calendar", {}) for result in (created, listed)]
    finally:
        clear_user_time_context()
    for text in texts:
        assert "Tuesday 2027-03-09 18:00" in text and "09:00" not in text and created["uid"] in text
    assert created["dtstart"] == "2027-03-09T09:00:00Z"


async def test_the_list_in_the_reply_is_easy_to_read(add):
    from src.ajax_loop import _calendar_list_summary_from_tool_output
    from src.clean_agent_preview import preview_tool_result_text
    from src.user_time import clear_user_time_context, set_user_timezone

    set_user_timezone("Asia/Tokyo", 540)
    try:
        await do_manage_calendar(json.dumps({
            "action": "create_event", "summary": "Gym", "local_start": {"date": "2027-03-09", "time": "18:00"}}), owner="alice")
        listed, empty = [await do_manage_calendar(json.dumps({
            "action": "list_events", "start": start, "end": end}), owner="alice")
            for start, end in (("2027-03-09", "2027-03-10"), ("2027-03-20", "2027-03-21"))]
        text = preview_tool_result_text(listed, "manage_calendar", {})
        reply = _calendar_list_summary_from_tool_output(json.loads(text)["response"])
    finally:
        clear_user_time_context()
    assert "Mar 9, 6:00 PM–7:00 PM" in reply and "Tuesday" not in reply
    assert "between 2027-03-09 and 2027-03-10" in listed["response"]
    assert "between 2027-03-20 and 2027-03-21" in empty["response"]


async def test_a_search_in_a_range_names_the_next_match_after_it(add):
    add("car service", MONDAY + timedelta(days=90))
    add("gym", MONDAY + timedelta(hours=8), "FREQ=WEEKLY")

    text, events = await listed(MONDAY, MONDAY + timedelta(days=7), query="car service")

    assert events == []
    assert "The next event that matches is after that range: 2026-09-13" in text
    text, _ = await listed(MONDAY, MONDAY + timedelta(days=7), query="boat trip")
    assert "next event" not in text
