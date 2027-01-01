"""Ajax opens a window at once when a message asks for nothing else."""

import pytest

from src.clean_agent_preview import open_panel_request_args


@pytest.mark.parametrize("text, name, view", [
    ("Open email", "email", None),
    ("open calendar", "calendar", None),
    ("Can you open my inbox please?", "inbox", None),
    ("Open the email window", "email", None),
    ("ok, now go to notes", "notes", None),
    ("show my calendar", "calendar", None),
    ("open calendar week view", "calendar", "week"),
    ("open my tasks", "tasks", None),
    ("Show the notes panel", "notes", None),
])
def test_opens_the_window(text, name, view):
    expected = {"action": "open_panel", "name": name, **({"view": view} if view else {})}
    assert open_panel_request_args(text) == expected


@pytest.mark.parametrize("text", [
    "Open the email from Mika", "open emails about the invoice", "Show my notes", "show my latest emails",
    "Open my calendar and add a dentist visit", "open tasks", "Open notes.txt", "What is in my calendar?",
    "open email week view", "Open google.com", "", None,
])
def test_leaves_other_requests_to_the_model(text):
    assert open_panel_request_args(text) is None
