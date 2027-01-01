"""What a reply says about calendar events, tasks, chats and so on is checked, not cut out."""
import json

import pytest

from src.agent_evidence import EvidenceLedger
from src.agent_runtime.completion import completion_answer

EVENT = ("manage_calendar", {"action": "create_event", "summary": "Dentist", "dtstart": "2027-01-08T10:00:00"}, 0)
TASK = ("manage_tasks", {"action": "create", "name": "Stretch"}, 0)


def answer(claim, *calls):
    ledger = EvidenceLedger.from_tool_events([
        {"tool": tool, "command": arguments if isinstance(arguments, str) else json.dumps(arguments),
         "exit_code": code, "error": code != 0, "action_id": f"a{n}", "reported": "".join(reported)}
        for n, (tool, arguments, code, *reported) in enumerate(calls)])
    return completion_answer(claim, ledger, ledger.evaluate())


@pytest.mark.parametrize("claim, calls", [
    ('I\'ve added "Dentist" to your calendar for Friday, January 8 at 10:00.', [EVENT]),
    ("Done! I've added the appointment to your calendar.", [EVENT]),
    ("Added to your calendar: Dentist, Friday at 10:00.", [EVENT]),
    ("I've added **Dentist** to your calendar for **Friday, January 8**.", [EVENT]),
    ("I've added it.", [EVENT]),
    ("I've updated the event to start at 11:00.",
     [("manage_calendar", {"action": "update_event", "uid": "u1"}, 0)]),
    # The tool's own result names what the arguments only identify.
    ('I\'ve deleted the event "Dentist".',
     [("manage_calendar", {"action": "delete_event", "uid": "u1"}, 0, "Deleted event 'Dentist'")]),
    ('I\'ve created a daily task called "Stretch" at 09:00.', [TASK]),
    ("I've deleted the task.", [("manage_tasks", {"action": "delete", "task_id": "t1"}, 0)]),
    ("I've created both events.", [EVENT, EVENT]),
    ("I've created 2 events.", [("manage_calendar", {"action": "create_event", "events": [{}, {}]}, 0)]),
    # A corrected attempt is a success.
    ("I've added the event.", [(EVENT[0], EVENT[1], 1), EVENT]),
    ("I've updated the chat title to Trip.", [("manage_session", "rename\ncurrent\nTrip", 0)]),
    ("I've deleted that memory.", [("manage_memory", "delete\nabc", 0)]),
    ("I've deleted the note.", [("manage_notes", {"action": "delete", "id": "n1"}, 0)]),
    ("I've created the Ocean theme and applied it.",
     [("ui_control", {"action": "create_theme", "name": "Ocean"}, 0)]),
    ("I've created an image of a lighthouse at dusk.", [("generate_image", {"prompt": "lighthouse"}, 0)]),
    ("I've saved the reply as a draft.", [("draft_email_reply", {"uid": "7"}, 0)]),
    ("I ran the add action on manage_memory and it succeeded.", [("manage_memory", "add\nLikes tea", 0)]),
])
def test_a_claim_that_the_operations_show_is_kept(claim, calls):
    assert answer(claim, *calls) == (claim, "")


@pytest.mark.parametrize("claim, calls", [
    ("I've added the event to your calendar.", []),
    ("I've added the event to your calendar.", [("manage_calendar", {"action": "list_events"}, 0)]),
    ("I've added the event to your calendar.", [(EVENT[0], EVENT[1], 1)]),
    ("I've added the event to your calendar.", [TASK]),
    ('I\'ve added "Lunch" to your calendar.', [EVENT]),
    ("I've created 3 events.", [EVENT, EVENT]),
    ("I've added the events.", [EVENT, (EVENT[0], EVENT[1], 1)]),
    ("I've deleted the event.", [EVENT]),
    # Something the app's tools do not change, or that may mean another operation.
    ("I've updated the config file.", [EVENT]),
    ("I've updated settings.py.", [EVENT]),
    ("I've sent the email.", [EVENT]),
    ("I've sent the reply.", [("draft_email_reply", {"uid": "7"}, 0)]),
    ("I've updated it.", [EVENT, ("bash", {"command": "make"}, 0)]),
    # These need a receipt with a revision.
    ('I\'ve created the note "Trip".', [("manage_notes", {"action": "add", "title": "Trip"}, 0)]),
    ("I've updated the memory.", [("manage_memory", "edit\nabc\nLikes tea", 0)]),
])
def test_a_claim_that_no_operation_shows_is_still_removed(claim, calls):
    text, reason = answer(claim, *calls)
    assert reason and claim not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("content, code", [("add\nLikes tea", 0), ("delete\nmissing", 1), ("list", 0)])
async def test_memory_results_carry_an_exit_code(monkeypatch, tmp_path, content, code):
    from src import ai_interaction
    from src.memory import MemoryManager

    monkeypatch.setattr(ai_interaction, "_memory_manager", MemoryManager(str(tmp_path)))
    _, result = await ai_interaction.dispatch_ai_tool("manage_memory", content, owner="alice")
    assert result["exit_code"] == code
