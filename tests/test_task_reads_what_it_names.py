"""A scheduled task reads the collections its text names, and gets nothing else from that."""
import json

import pytest

from src.agent_runtime.authority import (
    ExactOperation, RequestAuthority, create_request_authority, restore_task_authority, seal_task_authority)
from tests.approval_security_helpers import security_admin  # noqa: F401

pytestmark = pytest.mark.usefixtures("security_admin")


def _task(prompt, **sealing):
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice", **sealing)
    return restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="task-chat")


def _may(authority, tool, **arguments):
    return authority.permits(ExactOperation.normalize(tool, json.dumps(arguments)))


@pytest.mark.parametrize("prompt, tool, arguments", [
    ("Summarize my notes", "manage_notes", {"action": "list"}),
    ("Every morning, list my open todos", "manage_notes", {"action": "list"}),
    ("Plan my week from my calendar", "manage_calendar", {"action": "list_events"}),
    ("Summarize the chats I had yesterday", "list_sessions", {}),
    ("Write a daily summary of my notes and save it as a document", "manage_notes", {"action": "list"}),
    ("List birthdays of my contacts this month", "manage_contact", {"action": "list"}),
])
def test_a_task_reads_what_its_text_names(prompt, tool, arguments):
    assert _may(_task(prompt), tool, **arguments)


@pytest.mark.parametrize("tool, arguments", [
    ("manage_notes", {"action": "add", "title": "x"}),
    ("manage_notes", {"action": "delete", "id": "1"}),
    ("manage_calendar", {"action": "list_events"}),
    ("manage_memory", {"action": "list"}),
    ("manage_documents", {"action": "list"}),
    ("bash", {"command": "ls"}),
])
def test_naming_a_collection_opens_no_change_and_no_other_collection(tool, arguments):
    authority = _task("Summarize my notes")
    operation = ExactOperation.normalize(tool, json.dumps(arguments))

    assert not authority.permits(operation) and not authority.permits_approval(operation)


@pytest.mark.parametrize("prompt", [
    "Tell me a joke", "Tell me a joke, but do not read my notes", 'Explain the phrase "my notes"'])
def test_a_collection_that_is_not_asked_for_stays_closed(prompt):
    assert not _may(_task(prompt), "manage_notes", action="list")


def test_a_task_made_in_a_chat_stays_inside_that_chats_permissions():
    chat = create_request_authority("Every morning send me a summary of my notes", owner="alice",
                                    session_id="chat", canonical_catalog=True)
    assert _may(_task("Summarize my notes", parent_authority=chat), "manage_notes", action="list")

    nothing = RequestAuthority.empty(owner="alice", session_id="chat")
    assert not _may(_task("Summarize my notes", parent_authority=nothing), "manage_notes", action="list")
