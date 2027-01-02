"""An event that gives DURATION instead of DTEND keeps its length.

RFC 5545 lets a VEVENT carry either DTEND or DURATION. Both the ICS file import
and the CalDAV pull only read DTEND and stored every DURATION event with the
default span: one hour, or one day when all-day.
"""
import asyncio
import io
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("icalendar")
pytest.importorskip("caldav")

from tests.helpers.import_state import clear_fake_database_modules
from tests.helpers.sqlite_db import make_temp_sqlite

clear_fake_database_modules()

import core.database as cdb  # noqa: E402
import routes.calendar_routes as cr  # noqa: E402
from core.database import CalendarEvent  # noqa: E402
from src import caldav_sync  # noqa: E402

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)

_CASES = [
    pytest.param("DTSTART:20270111T090000Z", "DURATION:PT3H", timedelta(hours=3), id="utc"),
    pytest.param("DTSTART:20270111T090000", "DURATION:PT1H30M", timedelta(minutes=90), id="floating"),
    pytest.param("DTSTART;VALUE=DATE:20270111", "DURATION:P3D", timedelta(days=3), id="all-day"),
    pytest.param(
        "DTSTART;TZID=America/New_York:20270313T230000", "DURATION:PT6H",
        timedelta(hours=6), id="across-dst-change",
    ),
    pytest.param("DTSTART:20270111T090000Z", "DURATION:PT0S", timedelta(hours=1), id="zero"),
    pytest.param("DTSTART:20270111T090000Z", None, timedelta(hours=1), id="timed-default"),
    pytest.param("DTSTART;VALUE=DATE:20270111", None, timedelta(days=1), id="all-day-default"),
]


@pytest.fixture(autouse=True)
def _bind_temp_db(monkeypatch):
    monkeypatch.setattr(cdb, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "require_user", lambda request: "tester")
    db = _TS()
    try:
        db.query(CalendarEvent).delete()
        db.commit()
    finally:
        db.close()


def _ics(start, duration):
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN",
        "BEGIN:VEVENT", "UID:workshop-1", "SUMMARY:Workshop", start, duration,
        "END:VEVENT", "END:VCALENDAR", "",
    ]
    return "\r\n".join(line for line in lines if line is not None)


def _stored_span():
    db = _TS()
    try:
        event = db.query(CalendarEvent).one()
        return event.dtend - event.dtstart
    finally:
        db.close()


@pytest.mark.parametrize("start, duration, span", _CASES)
def test_ics_import_keeps_event_duration(start, duration, span):
    from fastapi import UploadFile

    endpoint = next(
        route.endpoint for route in cr.setup_calendar_routes().routes
        if route.path == "/api/calendar/import"
    )
    upload = UploadFile(file=io.BytesIO(_ics(start, duration).encode()), filename="work.ics")
    request = SimpleNamespace(state=SimpleNamespace(current_user="tester"))

    assert asyncio.run(endpoint(request, file=upload, calendar_name=""))["imported"] == 1
    assert _stored_span() == span


@pytest.mark.parametrize("start, duration, span", _CASES)
def test_caldav_pull_keeps_event_duration(monkeypatch, start, duration, span):
    remote = SimpleNamespace(
        url="https://dav.example.com/cal/", name="Work",
        date_search=lambda **_: [SimpleNamespace(data=_ics(start, duration), url="")],
    )
    client = SimpleNamespace(
        principal=lambda: SimpleNamespace(calendars=lambda: [remote]),
        close=lambda: None,
    )
    monkeypatch.setattr(caldav_sync, "_build_dav_client", lambda *_, **__: client)

    result = caldav_sync._sync_blocking("tester", "https://dav.example.com/", "u", "p")

    assert result["events"] == 1, result
    assert _stored_span() == span
