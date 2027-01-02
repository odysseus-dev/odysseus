"""A reminder before something in the calendar goes on that event."""
import asyncio
from datetime import datetime, timedelta

import pytest

from src import event_facts


def _ask(monkeypatch, text, titles, all_day=False):
    from src.tools import calendar
    start = (datetime.now() + timedelta(days=100)).replace(hour=9, minute=30, second=0, microsecond=0)
    asked = []

    async def listed(content, owner=None):
        import json
        query = json.loads(content)["query"]
        asked.append(query)
        return {"events": [
            {"summary": title, "uid": f"uid-{n}", "all_day": all_day, "dtstart": (start + timedelta(days=n)).isoformat()}
            for n, title in enumerate(titles) if query.lower() in title.lower()]}

    monkeypatch.setattr(calendar, "do_manage_calendar", listed)
    return asyncio.run(event_facts.event_fact(text, "alice")), start, asked


@pytest.mark.parametrize("text, reminder", [
    ("Remind me the evening before the car service.", "reminder='the day before at 19:00'"),
    ("Remind me an hour before the car service please", "reminder_minutes=60"),
    ("Set a reminder half an hour before my car service", "reminder_minutes=30"),
    ("Set a reminder 2 days before the car service", "reminder_minutes=2880"),
])
def test_the_event_and_its_reminder_are_named(monkeypatch, text, reminder):
    line, start, _ = _ask(monkeypatch, text, ["Car service"])
    assert start.date().isoformat() in line and "uid=uid-0" in line and reminder in line


def test_a_reminder_of_the_event_is_not_the_event(monkeypatch):
    line, _, _ = _ask(monkeypatch, "Remind me an hour before the car service", ["Car service reminder", "Car service"])
    assert "uid-1" in line and "uid-0" not in line


@pytest.mark.parametrize("text", ["When is the car service?", "Remind me to call Ann at 5pm", "Remind me before I leave"])
def test_other_requests_do_not_look_in_the_calendar(monkeypatch, text):
    line, _, asked = _ask(monkeypatch, text, ["Car service"])
    assert line == "" and asked == []


def test_an_event_that_is_not_there_adds_nothing(monkeypatch):
    assert _ask(monkeypatch, "Remind me before the boat trip", ["Car service"])[0] == ""
