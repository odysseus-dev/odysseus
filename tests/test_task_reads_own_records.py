"""A scheduled task may read its owner's calendar and notes the way a chat does."""
import json

import pytest

from src.agent_runtime.authority import ExactOperation, restore_task_authority, seal_task_authority
from tests.test_gate08_email_semantics import inert_email_backend  # noqa: F401
from tests.test_gate08_scheduled_task_status import scheduled  # noqa: F401

CALENDAR = "List my calendar events for today, with the date."
NOTES = "Show my open todo list and tell me what is due."
TODAY = {"start": "2027-01-02T00:00:00+09:00", "end": "2027-01-02T23:59:59+09:00", "timezone": "Asia/Tokyo"}


def permits(prompt, tool, **args):
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice")
    authority = restore_task_authority(snapshot, prompt, "llm", None, owner="alice")
    return authority.permits(ExactOperation.normalize(tool, json.dumps(args)))


@pytest.mark.parametrize("extra", [{}, TODAY, {"query": "dentist"}, {"calendar": "Work"}])
def test_listing_the_calendar_may_name_the_days(extra):
    assert permits(CALENDAR, "manage_calendar", action="list_events", **extra)


def test_reading_the_calendar_does_not_allow_changing_it():
    assert not permits(CALENDAR, "manage_calendar", action="delete_event", uid="x")
    assert not permits(NOTES, "manage_calendar", action="list_events", **TODAY)


async def test_a_mistyped_note_id_does_not_fail_the_task(scheduled):  # noqa: F811
    snapshot = seal_task_authority(NOTES, "llm", None, owner="alice")
    persisted, _, delivery, _, _ = await scheduled(
        NOTES, snapshot, [[("manage_notes", {"action": "view", "id": "no-such-note"})]])
    assert persisted["status"] == "success", persisted
    assert delivery.await_count == 1
