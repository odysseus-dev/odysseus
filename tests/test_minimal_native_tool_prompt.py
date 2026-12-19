import json


def test_interactive_browser_has_room_for_navigation_and_overlay_recovery() -> None:
    from src.agent_runtime.runtime_selection import (
        INTERACTIVE_BROWSER_TOOL_CALL_LIMIT,
        INTERACTIVE_TOOL_CALL_LIMIT,
    )

    assert INTERACTIVE_BROWSER_TOOL_CALL_LIMIT > INTERACTIVE_TOOL_CALL_LIMIT
    assert INTERACTIVE_TOOL_CALL_LIMIT == 18
    assert INTERACTIVE_BROWSER_TOOL_CALL_LIMIT == 30


def test_calendar_summary_is_readable_linked_and_expandable(monkeypatch) -> None:
    from src.tool_result_summaries import _calendar_list_summary_from_tool_output
    from datetime import timezone
    import src.user_time

    monkeypatch.setattr(src.user_time, "user_timezone", lambda: timezone.utc)

    raw = "\n".join(
        [
            "AI: Found 3 event(s) between 2026-09-04 and 2026-09-06:",
            "- 2026-09-04T10:00:00Z -> 2026-09-04T11:00:00Z: "
            "[Dance Party](#event-dance) #social (Creator Ops)",
            "- 2026-09-05 (all day): [Travel day](#event-travel) #travel (Creator Ops)",
            "- 2026-09-06T09:30:00 -> 2026-09-06T10:30:00: "
            "[Breakfast](#event-breakfast) #meal (Creator Ops)",
        ]
    )
    summary = _calendar_list_summary_from_tool_output(raw, max_items=1)

    assert "[Dance Party](#event-dance) — Sep 4, 10:00 AM–11:00 AM" in summary
    assert "2026-09-04T10:00:00Z" not in summary
    assert "<!-- ody-more-events:" in summary
    assert "[...and 2 more events](#events-more-" in summary
    assert "[Travel day](#event-travel) — Sep 5 · All day" in summary


def test_note_list_truncation_stays_plain_text() -> None:
    from src.tool_result_summaries import _note_list_summary_from_tool_output

    raw = "\n".join(f"- [note-{i}] **Note {i}**" for i in range(4))
    summary = _note_list_summary_from_tool_output(raw, max_items=2)

    assert "[...and 2 more notes](#notes-more-" in summary
    assert "<!-- ody-more-notes:" in summary
    assert "[Note 2](#note-note-2)" in summary
    assert "<details" not in summary
    assert "<summary" not in summary


def test_note_list_summary_unwraps_clean_executor_result_envelope() -> None:
    from src.tool_result_summaries import _note_list_summary_from_tool_output

    raw = json.dumps({
        "results": "- [note-123] **Fixture note**",
        "exit_code": 0,
    })
    assert _note_list_summary_from_tool_output(raw) == (
        "Here are your notes (1):\n📝 [Fixture note](#note-note-123)"
    )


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
