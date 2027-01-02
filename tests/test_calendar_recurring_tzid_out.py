"""A repeating event keeps its time zone when it leaves Odysseus.

Repeating events are stored as a UTC start plus the source TZID and expand in
that zone. CalDAV write-back and the ICS export wrote only the UTC start, so a
Friday 21:00 New York series (Saturday 02:00 UTC) came back with BYDAY=FR
applied in UTC: on Thursday evenings, an hour off after the DST change.
"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("sqlalchemy")
icalendar = pytest.importorskip("icalendar")
rrulestr = pytest.importorskip("dateutil.rrule").rrulestr

from tests.helpers.import_state import clear_fake_database_modules
from tests.helpers.sqlite_db import make_temp_sqlite

clear_fake_database_modules()

import core.database as cdb  # noqa: E402
import routes.calendar_routes as cr  # noqa: E402
from core.database import CalendarCal, CalendarEvent  # noqa: E402
from src.caldav_sync import _event_payload  # noqa: E402
from src.caldav_writeback import build_event_ical  # noqa: E402

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)
_NEW_YORK = ZoneInfo("America/New_York")
_FRIDAYS_AT_NINE_PM = ["2027-03-05 21:00", "2027-03-12 21:00", "2027-03-19 21:00", "2027-03-26 21:00"]


@pytest.fixture(autouse=True)
def _bind_temp_db(monkeypatch):
    monkeypatch.setattr(cdb, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "require_user", lambda request: "tester")
    db = _TS()
    try:
        db.query(CalendarEvent).delete()
        db.query(CalendarCal).delete()
        db.add(CalendarCal(id="cal", owner="tester", name="Work", source="caldav"))
        db.commit()
    finally:
        db.close()


def _standup(**fields):
    return CalendarEvent(**{
        "uid": "standup", "calendar_id": "cal", "summary": "Late standup",
        "description": "", "location": "",
        "dtstart": datetime(2027, 3, 6, 2, 0), "dtend": datetime(2027, 3, 6, 2, 30),
        "all_day": False, "is_utc": True, "tzid": "America/New_York",
        "rrule": "FREQ=WEEKLY;COUNT=4;BYDAY=FR", **fields,
    })


def _write_back(event):
    return build_event_ical(_event_payload(event))


def _export(event):
    db = _TS()
    try:
        db.add(event)
        db.commit()
    finally:
        db.close()
    endpoint = next(
        route.endpoint for route in cr.setup_calendar_routes().routes
        if route.path == "/api/calendar/export/{cal_id}"
    )
    request = SimpleNamespace(state=SimpleNamespace(current_user="tester"))
    return asyncio.run(endpoint(request, cal_id="cal")).body.decode()


def _only_event(ics):
    parsed = icalendar.Calendar.from_ical(ics)
    (event,) = parsed.walk("VEVENT")
    return parsed, event


@pytest.mark.parametrize("serialize", [_write_back, _export])
def test_repeating_event_keeps_weekday_and_local_time(serialize):
    parsed, event = _only_event(serialize(_standup()))
    start = event["DTSTART"].dt

    occurrences = rrulestr(event["RRULE"].to_ical().decode(), dtstart=start)

    assert [f"{day.astimezone(_NEW_YORK):%Y-%m-%d %H:%M}" for day in occurrences] == _FRIDAYS_AT_NINE_PM
    assert event["DTEND"].dt - start == datetime(2027, 3, 6, 2, 30) - datetime(2027, 3, 6, 2, 0)
    assert [str(zone["TZID"]) for zone in parsed.walk("VTIMEZONE")] == ["America/New_York"]


def test_deleted_date_is_written_in_the_event_zone():
    _, event = _only_event(_write_back(_standup(recurrence_exdates=json.dumps(["2027-03-13T02:00"]))))

    assert event["EXDATE"].dts[0].dt == datetime(2027, 3, 12, 21, 0, tzinfo=_NEW_YORK)
    assert event["EXDATE"].params["TZID"] == "America/New_York"


@pytest.mark.parametrize("serialize", [_write_back, _export])
@pytest.mark.parametrize("fields", [
    pytest.param({"rrule": ""}, id="single-event"),
    pytest.param({"tzid": None}, id="no-source-zone"),
    pytest.param({"tzid": "Not/AZone"}, id="unknown-zone"),
])
def test_other_events_stay_in_utc(serialize, fields):
    ics = serialize(_standup(**fields))

    assert "DTSTART:20270306T020000Z" in ics.splitlines()
    assert "VTIMEZONE" not in ics
