"""An event the source marks STATUS:CANCELLED is stored as cancelled.

Calendar servers and .ics exports keep a called-off meeting as a VEVENT with
STATUS:CANCELLED. Both the ICS file import and the CalDAV pull ignored STATUS
and stored it as an active event, so it showed up in the calendar, in the
assistant's schedule and in exports as if it were still on.
"""
import asyncio
import io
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


def _vevent(status=None, extra=()):
    return [
        "BEGIN:VEVENT", "UID:standup-1", "SUMMARY:Standup",
        "DTSTART:20270111T090000Z", "DTEND:20270111T093000Z",
        *extra, status, "END:VEVENT",
    ]


def _ics(*events):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN"]
    for event in events:
        lines += event
    lines += ["END:VCALENDAR", ""]
    return "\r\n".join(line for line in lines if line is not None)


def _stored_statuses():
    db = _TS()
    try:
        return sorted(event.status for event in db.query(CalendarEvent).all())
    finally:
        db.close()


def _import(ics):
    from fastapi import UploadFile

    endpoint = next(
        route.endpoint for route in cr.setup_calendar_routes().routes
        if route.path == "/api/calendar/import"
    )
    upload = UploadFile(file=io.BytesIO(ics.encode()), filename="work.ics")
    request = SimpleNamespace(state=SimpleNamespace(current_user="tester"))
    return asyncio.run(endpoint(request, file=upload, calendar_name=""))


def _pull(monkeypatch, ics):
    remote = SimpleNamespace(
        url="https://dav.example.com/cal/", name="Work",
        date_search=lambda **_: [SimpleNamespace(data=ics, url="")],
    )
    client = SimpleNamespace(
        principal=lambda: SimpleNamespace(calendars=lambda: [remote]),
        close=lambda: None,
    )
    monkeypatch.setattr(caldav_sync, "_build_dav_client", lambda *_, **__: client)
    result = caldav_sync._sync_blocking("tester", "https://dav.example.com/", "u", "p")
    assert result["events"] >= 1, result
    return result


_STATUSES = [
    pytest.param("STATUS:CANCELLED", "cancelled", id="cancelled"),
    pytest.param("STATUS:cancelled", "cancelled", id="lowercase"),
    pytest.param("STATUS:CONFIRMED", "confirmed", id="confirmed"),
    pytest.param("STATUS:TENTATIVE", "confirmed", id="tentative"),
    pytest.param(None, "confirmed", id="no-status"),
]


@pytest.mark.parametrize("status, stored", _STATUSES)
def test_ics_import_keeps_cancelled_status(status, stored):
    assert _import(_ics(_vevent(status)))["imported"] == 1
    assert _stored_statuses() == [stored]


@pytest.mark.parametrize("status, stored", _STATUSES)
def test_caldav_pull_keeps_cancelled_status(monkeypatch, status, stored):
    _pull(monkeypatch, _ics(_vevent(status)))
    assert _stored_statuses() == [stored]


def test_caldav_pull_cancels_an_event_cancelled_upstream(monkeypatch):
    _pull(monkeypatch, _ics(_vevent("STATUS:CONFIRMED")))
    assert _stored_statuses() == ["confirmed"]

    _pull(monkeypatch, _ics(_vevent("STATUS:CANCELLED")))
    assert _stored_statuses() == ["cancelled"]


def test_caldav_pull_keeps_a_local_cancellation(monkeypatch):
    # An email invitation can cancel a CalDAV event locally. The write-back
    # does not send STATUS, so the server still says CONFIRMED on the next
    # pull; that must not bring the event back.
    _pull(monkeypatch, _ics(_vevent("STATUS:CONFIRMED")))
    db = _TS()
    try:
        db.query(CalendarEvent).one().status = "cancelled"
        db.commit()
    finally:
        db.close()

    _pull(monkeypatch, _ics(_vevent("STATUS:CONFIRMED")))
    assert _stored_statuses() == ["cancelled"]


def test_caldav_pull_does_not_cancel_a_series_for_one_cancelled_occurrence(monkeypatch):
    series = _vevent(extra=["RRULE:FREQ=DAILY;COUNT=5"])
    one_off = _vevent(
        "STATUS:CANCELLED",
        extra=["RECURRENCE-ID:20270112T090000Z"],
    )
    one_off[3:5] = ["DTSTART:20270112T090000Z", "DTEND:20270112T093000Z"]
    _pull(monkeypatch, _ics(series, one_off))
    assert _stored_statuses() == ["confirmed"]
