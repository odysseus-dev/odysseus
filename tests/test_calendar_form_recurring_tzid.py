"""Recurring events created from the calendar form expand in the browser zone.

The form posts dtstart with an offset only (e.g. 2026-06-01T06:00:00+07:00),
which create_event stores as naive UTC. Without the zone name the RRULE was
expanded in UTC: BYDAY landed on the wrong weekday when the conversion crossed
midnight, and weekly events moved an hour after DST.
"""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from tests.helpers.import_state import clear_fake_database_modules
from tests.helpers.sqlite_db import make_temp_sqlite
clear_fake_database_modules()
import core.database as cdb
import routes.calendar_routes as cr

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)


def _setup(monkeypatch):
    monkeypatch.setattr(cdb, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "SessionLocal", _TS)
    monkeypatch.setattr(cr, "require_user", lambda request: "tester")
    eps = {}
    for r in cr.setup_calendar_routes().routes:
        if r.path == "/api/calendar/events":
            eps["POST" if "POST" in r.methods else "GET"] = r.endpoint
    req = SimpleNamespace(state=SimpleNamespace(current_user="tester"))
    return eps, req


def _local(evs, uid, zone):
    return [datetime.fromisoformat(e["dtstart"].replace("Z", "+00:00")).astimezone(zone)
            for e in evs if e["series_uid"] == uid]


def test_weekdays_event_in_jakarta_lands_on_weekdays(monkeypatch):
    eps, req = _setup(monkeypatch)
    created = asyncio.run(eps["POST"](req, cr.EventCreate(
        summary="Standup", dtstart="2026-06-01T06:00:00+07:00",
        dtend="2026-06-01T06:30:00+07:00", rrule="FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
        tzid="Asia/Jakarta")))
    out = asyncio.run(eps["GET"](req, start="2026-05-31T00:00:00Z", end="2026-06-06T00:00:00Z"))
    days = [d.strftime("%a %H:%M") for d in _local(out["events"], created["uid"], ZoneInfo("Asia/Jakarta"))]
    assert days == ["Mon 06:00", "Tue 06:00", "Wed 06:00", "Thu 06:00", "Fri 06:00"]


def test_weekly_event_in_new_york_keeps_9am_across_dst(monkeypatch):
    eps, req = _setup(monkeypatch)
    created = asyncio.run(eps["POST"](req, cr.EventCreate(
        summary="1:1", dtstart="2026-02-02T09:00:00-05:00",
        dtend="2026-02-02T09:30:00-05:00", rrule="FREQ=WEEKLY", tzid="America/New_York")))
    out = asyncio.run(eps["GET"](req, start="2026-03-01T00:00:00Z", end="2026-03-20T00:00:00Z"))
    times = [d.strftime("%H:%M") for d in _local(out["events"], created["uid"], ZoneInfo("America/New_York"))]
    assert times == ["09:00", "09:00", "09:00"]


def test_unknown_tzid_is_ignored(monkeypatch):
    eps, req = _setup(monkeypatch)
    created = asyncio.run(eps["POST"](req, cr.EventCreate(
        summary="x", dtstart="2026-06-01T06:00:00+07:00", rrule="FREQ=DAILY", tzid="Not/AZone")))
    assert created["ok"] is True
    with _TS() as db:
        assert db.query(cr.CalendarEvent).filter_by(uid=created["uid"]).one().tzid is None
