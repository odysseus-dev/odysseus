"""Changing something found in a list, with the id the list's link shows."""

import json

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.owned_resources import _which_note
from types import SimpleNamespace

NOTE = "d400db8f-fca8-4ec3-8a82-f4e37ffce2f6"


@pytest.mark.parametrize("args", [
    {"id": f"note-{NOTE}"}, {"id": f"#note-{NOTE}"}, {"path": f"note-{NOTE}"},
    {"id": f"[Today](#note-{NOTE})"}, {"id": NOTE},
])
def test_an_id_copied_from_a_link_is_understood(args):
    fixed = preview.normalize_preview_entity_anchor_args("manage_notes", {"action": "remove", **args})
    assert fixed == {"action": "delete", "id": NOTE}


def test_other_links_and_partial_ids():
    normal = preview.normalize_preview_entity_anchor_args
    assert normal("manage_calendar", {"uid": f"event-{NOTE}"})["uid"] == NOTE
    assert normal("manage_tasks", {"task_id": f"task-{NOTE}"})["task_id"] == NOTE
    assert normal("manage_notes", {"id": "note-one"})["id"] == "note-one"


def test_several_matches_are_named_so_the_next_call_can_choose():
    rows = [SimpleNamespace(id="a1", title="", content="milk and  eggs"), SimpleNamespace(id="b2", title=None, content=None)]
    text = _which_note(rows)
    assert "2 notes match" in text and "id=a1" in text and "milk and eggs" in text and "id=b2" in text
    assert "action=list" in _which_note([])


@pytest.mark.parametrize("text, change", [
    ("remove untitled", True), ("please delete the gym event", True), ("can you move my dentist appointment", True),
    ("whats my notes", False), ("show my notes", False), ("which notes did I delete", False),
])
def test_a_list_does_not_finish_a_change(text, change):
    assert preview.listing_leaves_change_open("manage_notes", text) is change
    assert not preview.listing_leaves_change_open("bash", text)


@pytest.mark.parametrize("text, fields, zone", [
    ("2027-01-02T15:00", {"date": "2027-01-02", "time": "15:00"}, None),
    ("2027-01-02 1:00", {"date": "2027-01-02", "time": "01:00"}, None),
    ("2027-01-02T15:00:00+09:00", {"date": "2027-01-02", "time": "15:00:00"}, "+09:00"),
    ("2027-01-02T15:00:00.000Z", {"date": "2027-01-02", "time": "15:00:00"}, "UTC"),
    ("2027-01-02", {"date": "2027-01-02"}, None),
])
def test_an_event_time_written_as_one_text(text, fields, zone):
    args = {"action": "create_event", "local_start": text}
    preview.split_local_times("manage_calendar", args)
    assert args["local_start"] == fields and args.get("timezone") == zone


def test_a_stated_zone_and_other_text_are_left_alone():
    args = {"local_start": "2027-01-02T15:00+09:00", "local_end": "tomorrow", "timezone": "Asia/Tokyo"}
    preview.split_local_times("manage_calendar", args)
    assert args["timezone"] == "Asia/Tokyo" and args["local_end"] == "tomorrow"


@pytest.mark.parametrize("text, action, still_open", [
    ("add dentist monday 9:30", "open_panel", True), ("please schedule lunch with sam", "open_panel", True),
    ("open my calendar", "open_panel", False), ("show the calendar", "open_panel", False),
    ("change to dark mode", "set_theme", False),
])
def test_opening_a_panel_does_not_finish_a_request(text, action, still_open):
    assert preview.panel_leaves_request_open("ui_control", {"action": action}, text) is still_open


@pytest.mark.parametrize("asked, used", [(1536, 1024), (100, 256), (768, 768)])
def test_a_preview_size_out_of_range_is_fitted(asked, used):
    schema = {"function": {"parameters": {"properties": {"max_dimension": {"minimum": 256, "maximum": 1024}}}}}
    args = {"path": "/workspace/clip.mp4", "max_dimension": asked}
    preview.fit_preview_size("inspect_media", args, schema)
    assert args["max_dimension"] == used


def test_one_email_tool_brings_the_whole_email_family():
    names = [f"mcp__email__{n}" for n in ("search_emails", "bulk_email", "delete_email", "send_email")] + ["manage_notes"]
    assert preview.whole_email_family({"mcp__email__search_emails"}, names) == set(names) - {"manage_notes"}
    assert preview.whole_email_family({"manage_notes"}, names) == set()
    assert preview.FAMILY_TOOLS["email"] <= preview.PREVIEW_TOOLS


def test_bulk_email_only_takes_messages_that_were_found():
    history = [{"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "mcp__email__search_emails", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "1", "content": json.dumps({"stdout": "UID: 15\nUID: 17", "exit_code": 0})}]
    check = lambda uids: preview.email_identifier_error(
        "mcp__email__bulk_email", {"action": "delete", "uids": uids}, user_text="delete them", history=history)
    assert check(["15", "17"]) is None
    assert "99" in check(["15", "99"])
