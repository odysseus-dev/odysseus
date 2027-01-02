"""A repeating CalDAV event keeps its moved and excluded occurrences (#3762).

The server stores a moved occurrence as a second VEVENT with the UID of the
series. The pull saved both under that UID, so the moved occurrence replaced the
whole series. Saving the series from Odysseus then deleted the moved occurrence
on the server.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("icalendar")
pytest.importorskip("caldav")

from icalendar import Calendar

import core.database as cdb
from core.database import CalendarCal, CalendarEvent
from routes.calendar_routes import _expand_rrule
from src import caldav_sync, caldav_writeback
from tests.helpers.sqlite_db import make_temp_sqlite

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)
_FIRST_DAY = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=3)


@pytest.fixture(autouse=True)
def _temp_db(monkeypatch):
    monkeypatch.setattr(cdb, "SessionLocal", _TS)
    with _TS() as db:
        db.query(CalendarEvent).delete()
        db.query(CalendarCal).delete()
        db.commit()


def _week(number, hour=9):
    return _FIRST_DAY + timedelta(weeks=number, hours=hour)


def _utc(moment):
    return f":{moment:%Y%m%dT%H%M%S}Z"


def _floating(moment):
    return f":{moment:%Y%m%dT%H%M%S}"


def _date(moment):
    return f";VALUE=DATE:{moment:%Y%m%d}"


def _vevent(start, end, *extra, summary="Standup"):
    return [
        "BEGIN:VEVENT", "UID:standup", f"SUMMARY:{summary}",
        f"DTSTART{start}", f"DTEND{end}", *extra, "END:VEVENT",
    ]


def _ics(*events):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN"]
    return "\r\n".join([*lines, *(line for event in events for line in event), "END:VCALENDAR", ""])


SERIES = _vevent(
    _utc(_week(0)), _utc(_week(0, 10)), "RRULE:FREQ=WEEKLY;COUNT=5", f"EXDATE{_utc(_week(3))}",
)
MOVED = _vevent(
    _utc(_week(2, 12)), _utc(_week(2, 13)), f"RECURRENCE-ID{_utc(_week(2))}", summary="Standup (moved)",
)


class _Server:
    def __init__(self, *events):
        self.name, self.url = "Work", "https://dav.example.com/work/"
        self.objects = [SimpleNamespace(
            url=self.url + "standup.ics", data=_ics(*events),
            save=lambda: None, delete=lambda: self.objects.clear(),
        )]

    def date_search(self, **_):
        return list(self.objects)

    def event_by_uid(self, uid):
        assert uid == "standup"
        return self.objects[0]

    def events(self):
        return {
            str(event["summary"]): event
            for obj in self.objects for event in Calendar.from_ical(obj.data).walk("VEVENT")
        }


@pytest.fixture
def sync(monkeypatch):
    def run(server):
        client = SimpleNamespace(
            principal=lambda: SimpleNamespace(calendars=lambda: [server]), close=lambda: None,
        )
        monkeypatch.setattr(caldav_sync, "_build_dav_client", lambda *_, **__: client)
        result = caldav_sync._sync_blocking("alice", "https://dav.example.com/", "user", "pw")
        assert result["errors"] == []
        return _shown()

    return run


def _shown():
    with _TS() as db:
        return sorted(
            (occurrence["dtstart"], occurrence["summary"])
            for event in db.query(CalendarEvent)
            for occurrence in _expand_rrule(event, _FIRST_DAY, _FIRST_DAY + timedelta(weeks=9))
        )


def _at(number, hour=9, summary="Standup", suffix="Z"):
    return (_week(number, hour).isoformat() + suffix, summary)


EXPECTED = [_at(0), _at(1), _at(2, 12, "Standup (moved)"), _at(4)]


def _save(server, name, **changes):
    with _TS() as db:
        event = db.query(CalendarEvent).filter(CalendarEvent.summary == name).one()
        payload = {**caldav_sync._event_payload(event), **changes}
        return caldav_writeback.push_event([server], event.calendar_id, payload, owner="alice")


def _delete(server, summary):
    with _TS() as db:
        event = db.query(CalendarEvent).filter(CalendarEvent.summary == summary).one()
        return caldav_writeback.push_event(
            [server], event.calendar_id, {"uid": event.uid}, delete=True, owner="alice",
        )


@pytest.mark.parametrize("events", [(SERIES, MOVED), (MOVED, SERIES)], ids=["series-first", "moved-first"])
def test_series_keeps_its_moved_and_excluded_occurrences(sync, events):
    server = _Server(*events)
    for _ in range(3):
        assert sync(server) == EXPECTED


def test_all_day_and_floating_series(sync):
    all_day = _Server(
        _vevent(_date(_week(0)), _date(_week(0, 33)), "RRULE:FREQ=WEEKLY;COUNT=4", f"EXDATE{_date(_week(1))}"),
        _vevent(_date(_week(2, 33)), _date(_week(2, 57)), f"RECURRENCE-ID{_date(_week(2))}", summary="Moved"),
    )
    days = [(f"{_week(n, hour):%Y-%m-%d}", s) for n, hour, s in [(0, 0, "Standup"), (2, 33, "Moved"), (3, 0, "Standup")]]
    assert sync(all_day) == days

    floating = _Server(
        _vevent(_floating(_week(0)), _floating(_week(0, 10)), "RRULE:FREQ=WEEKLY;COUNT=3"),
        _vevent(_floating(_week(1, 12)), _floating(_week(1, 13)), f"RECURRENCE-ID{_floating(_week(1))}", summary="Moved"),
    )
    assert sync(floating) == [_at(0, suffix=""), _at(1, 12, "Moved", ""), _at(2, suffix="")]


def test_cancelled_occurrence_is_not_shown(sync):
    cancelled = [*MOVED[:-1], "STATUS:CANCELLED", MOVED[-1]]
    assert sync(_Server(SERIES, cancelled)) == [_at(0), _at(1), _at(4)]


def test_occurrence_moved_back_on_the_server_returns_to_the_series(sync):
    sync(_Server(SERIES, MOVED))
    assert sync(_Server(SERIES)) == [_at(0), _at(1), _at(2), _at(4)]


def test_saving_the_series_keeps_the_rest_on_the_server(sync):
    server = _Server(SERIES, MOVED)
    sync(server)

    assert _save(server, "Standup", summary="Daily")["updated"]

    events = server.events()
    assert set(events) == {"Daily", "Standup (moved)"}
    assert caldav_sync.occurrence_key(events["Standup (moved)"]["recurrence-id"].dt) == f"{_week(2):%Y-%m-%dT%H:%M}"
    assert sync(server) == [(start, s.replace("Standup", "Daily") if "moved" not in s else s) for start, s in EXPECTED]


def test_saving_a_moved_occurrence_changes_only_that_one(sync):
    server = _Server(SERIES, MOVED)
    sync(server)

    assert _save(server, "Standup (moved)", dtstart=_week(2, 15), dtend=_week(2, 16))["updated"]

    assert sync(server) == [_at(0), _at(1), _at(2, 15, "Standup (moved)"), _at(4)]


def test_deleting_a_moved_occurrence_keeps_the_series(sync):
    server = _Server(SERIES, MOVED)
    sync(server)

    assert _delete(server, "Standup (moved)")["ok"]

    assert sync(server) == [_at(0), _at(1), _at(4)]


def test_deleting_the_only_moved_occurrence_deletes_the_object(sync):
    server = _Server(MOVED)
    assert sync(server) == [_at(2, 12, "Standup (moved)")]

    assert _delete(server, "Standup (moved)")["ok"]

    assert server.objects == []
