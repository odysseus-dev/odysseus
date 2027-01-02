"""An email that proposes times comes with what the calendar says about them."""
import json
from datetime import date, datetime

import pytest

from src.email_times import calendar_note, proposed_times
from tests.test_calendar_reminder_minutes_parsing import _bind_temp_db  # noqa: F401

SENT, NOW = date(2030, 1, 2), datetime(2030, 1, 2, 12)  # a Wednesday


@pytest.mark.parametrize("text, times", [
    ("- Monday 7 January at 10:00\n- Wednesday 9 January at 14:00", ["2030-01-07T10:00", "2030-01-09T14:00"]),
    ("How about Friday at 3pm, or January 8, 2030 from 9?", ["2030-01-04T15:00", "2030-01-08T09:00"]),
    ("See you Wednesday at 11:30", ["2030-01-09T11:30"]),
    ("Monday 7 January at 10:00 CET", []),
    ("next Friday at 3pm", []),
    ("We met on 5 December 2029 at 10:00. Invoice of 7 January 250 euros.", []),
])
def test_times_in_an_email(text, times):
    assert [f"{moment:%Y-%m-%dT%H:%M}" for moment in proposed_times(text, SENT, NOW)] == times


async def test_note_says_free_or_taken_and_no_more():
    from src.tool_implementations import do_manage_calendar
    await do_manage_calendar(json.dumps({
        "action": "create_event", "summary": "Secret plan", "dtstart": "2030-03-04T09:30:00", "dtend": "2030-03-04T10:30:00",
    }), owner="tester-times")
    email = "**Subject:** Meeting\n**Date:** Fri, 01 Mar 2030 09:00:00 +0000\n\n---\n\nMonday 4 March at 10:00 or Tuesday 5 March at 10:00?"
    note = await calendar_note(email, "tester-times")
    assert "2030-03-04 10:00 = TAKEN" in note and "2030-03-05 10:00 = free" in note
    assert "Secret plan" not in note
    assert await calendar_note("**Subject:** Hi\n\n---\n\nThanks for the cake!", "tester-times") == ""
