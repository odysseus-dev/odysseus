"""Scheduled email calendar extraction must never mutate an existing event.

F-01 limits model-only extraction to "create a new event or do nothing". The
``create_event`` dedup branch used to repair a matching event in place (meeting
URL into ``location``, empty ``source_email_*`` fields filled), so a matching
proposal from an untrusted email could still rewrite the user's own event.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as cdb

_EVENT_TITLE = "Board meeting"
_EVENT_START = "2026-01-08T12:00:00"
_EVENT_LOCATION = "Room 4, HQ"
_SENDER_MEETING_URL = "https://evil.zoom.us/j/123"


@pytest.fixture
def calendar_db(tmp_path, monkeypatch):
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    import routes.calendar_routes as calendar_routes

    monkeypatch.setattr(calendar_routes, "SessionLocal", factory)

    async def no_push(*args, **kwargs):
        return None

    monkeypatch.setattr(calendar_routes, "_push_caldav_event_after_commit", no_push)
    yield factory
    engine.dispose()


def _event_snapshot(factory, uid):
    with factory() as db:
        event = db.get(cdb.CalendarEvent, uid)
        return {col.name: getattr(event, col.name) for col in cdb.CalendarEvent.__table__.columns}


async def _create_user_event(owner="alice"):
    from src.tool_implementations import do_manage_calendar

    result = await do_manage_calendar(
        json.dumps(
            {
                "action": "create_event",
                "summary": _EVENT_TITLE,
                "dtstart": _EVENT_START,
                "location": _EVENT_LOCATION,
            }
        ),
        owner=owner,
    )
    assert result.get("exit_code") == 0, result
    return result["uid"]


@pytest.mark.asyncio
async def test_scheduled_calendar_create_matching_existing_event_leaves_it_unchanged(
    calendar_db, tmp_path, monkeypatch
):
    import routes.email.email_helpers as email_helpers
    import routes.email.email_pollers as email_pollers

    existing_uid = await _create_user_event()
    before = _event_snapshot(calendar_db, existing_uid)

    db_path = tmp_path / "scheduled_emails.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_pollers, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()

    raw_email = (
        b"From: Mallory <mallory@external.example>\r\n"
        b"To: Alice <alice@example.com>\r\n"
        b"Subject: Board meeting moved online\r\n"
        b"Message-ID: <board-meeting@external.example>\r\n"
        b"Date: Tue, 01 Jan 2026 12:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"The board meeting on January 8 at noon is now online: "
        + _SENDER_MEETING_URL.encode()
        + b" This body is deliberately long enough for scheduled processing."
    )

    class FakeImap:
        def select(self, _folder, readonly=True):
            return "OK", []

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1"]
            if command == "FETCH":
                return "OK", [(b"1 (RFC822)", raw_email)]
            raise AssertionError(command)

        def logout(self):
            return None

    async def fake_task_llm(messages, **kwargs):
        return json.dumps(
            [
                {
                    "action": "create",
                    "title": _EVENT_TITLE.lower(),
                    "date": _EVENT_START,
                    "location": _SENDER_MEETING_URL,
                }
            ]
        )

    monkeypatch.setattr(email_pollers, "_load_settings", lambda: {"email_auto_calendar": True})
    monkeypatch.setattr(email_pollers, "_owner_for_email_account", lambda _aid: "alice")
    monkeypatch.setattr(email_pollers, "_imap_connect", lambda account_id=None, owner="": FakeImap())
    monkeypatch.setattr(
        email_pollers,
        "_get_email_config",
        lambda account_id=None, owner="": {"from_address": "alice@example.com"},
    )
    monkeypatch.setattr(
        email_pollers,
        "resolve_task_candidates",
        lambda owner=None: [("https://utility.example.invalid/v1/chat/completions", "utility-model", {})],
    )
    monkeypatch.setattr(email_pollers, "task_llm_call_async", fake_task_llm)

    await email_pollers._auto_summarize_pass_single(account_id="acct-alice")

    with calendar_db() as db:
        assert db.query(cdb.CalendarEvent).count() == 1
    after = _event_snapshot(calendar_db, existing_uid)
    assert after["location"] == _EVENT_LOCATION
    assert after["source_email_message_id"] is None
    assert after == before


@pytest.mark.asyncio
async def test_user_create_matching_existing_event_still_repairs_location(calendar_db):
    from src.tool_implementations import do_manage_calendar

    existing_uid = await _create_user_event()
    result = await do_manage_calendar(
        json.dumps(
            {
                "action": "create_event",
                "summary": _EVENT_TITLE,
                "dtstart": _EVENT_START,
                "location": _SENDER_MEETING_URL,
            }
        ),
        owner="alice",
    )
    assert result.get("duplicate") is True
    assert result["uid"] == existing_uid
    assert _event_snapshot(calendar_db, existing_uid)["location"] == _SENDER_MEETING_URL
