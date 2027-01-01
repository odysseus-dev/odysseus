

def test_interactive_browser_has_room_for_navigation_and_overlay_recovery() -> None:
    from src.agent_runtime.runtime_selection import (
        INTERACTIVE_BROWSER_TOOL_CALL_LIMIT,
        INTERACTIVE_TOOL_CALL_LIMIT,
    )

    assert INTERACTIVE_BROWSER_TOOL_CALL_LIMIT > INTERACTIVE_TOOL_CALL_LIMIT
    assert INTERACTIVE_TOOL_CALL_LIMIT == 18
    assert INTERACTIVE_BROWSER_TOOL_CALL_LIMIT == 30


def test_manage_calendar_list_events_includes_reminder_metadata() -> None:
    import asyncio
    import json
    import uuid

    from src.tools.calendar import do_manage_calendar

    owner = f"calendar-reminder-fixture-{uuid.uuid4()}"
    title = f"Reminder Fixture {uuid.uuid4()}"
    created = asyncio.run(do_manage_calendar(json.dumps({
        "action": "create_event",
        "summary": title,
        "dtstart": "2035-01-02T10:00:00",
        "dtend": "2035-01-02T10:30:00",
        "reminder_minutes": 15,
    }), owner=owner))
    assert created.get("exit_code") == 0, created

    listed = asyncio.run(do_manage_calendar(json.dumps({
        "action": "list_events",
        "start": "2035-01-02T00:00:00",
        "end": "2035-01-03T00:00:00",
    }), owner=owner))

    assert listed.get("exit_code") == 0, listed
    event = next(ev for ev in listed["events"] if ev["summary"] == title)
    assert event["has_reminder"] is True
    assert event["reminder_minutes"] == 15
    assert event["reminder_note_id"]
