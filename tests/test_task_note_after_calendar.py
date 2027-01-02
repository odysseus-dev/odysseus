"""A scheduled task that asks for a note can write it after it read its owner's calendar."""
import json

import pytest

from src.agent_runtime.authority import (
    bind_request_authority, create_request_authority, restore_task_authority, seal_task_authority,
)
from src.tool_capabilities import SHARED_NOTES_SOURCE, ToolRunSecurityContext

PROMPT = "Each night, look at my calendar and add a note with a plan for tomorrow."


def restored(prompt=PROMPT):
    return restore_task_authority(
        seal_task_authority(prompt, "llm", None, owner="alice"), prompt, "llm", None, owner="alice", session_id="chat")


def decide(authority, tool="manage_notes", args=None, sources=("manage_calendar",), **state):
    run = ToolRunSecurityContext(unattended=True)
    run.external_untrusted_context_seen = True
    run.external_sources = list(sources)
    for name, value in state.items():
        setattr(run, name, value)
    with bind_request_authority(authority):
        return run.decision_for(tool, json.dumps(args or {"action": "add", "title": "Plan"})).allowed


@pytest.mark.parametrize("action", ["add", "update", "toggle_item"])
@pytest.mark.parametrize("sources", [("manage_calendar",), ("manage_calendar", "manage_notes")])
def test_the_note_it_asks_for_is_written(action, sources):
    assert decide(restored(), args={"action": action}, sources=sources)


@pytest.mark.parametrize("prompt", [
    "Each night, add a note with one thing I should do tomorrow based on my calendar.",
    "Every evening, look at my calendar for tomorrow and write a short note with a plan.",
    "Every morning, save a summary of my calendar to my notes",
    "Every evening, update my Plan note with tomorrow's events",
    "Don't send anything. Every evening, add a note about tomorrow.",
])
def test_ways_to_ask_for_a_note(prompt):
    assert restored(prompt).task_writes_notes


@pytest.mark.parametrize("prompt", [
    "Every morning, summarize my calendar.",
    "Every morning, read my notes and my calendar.",
    "Every morning, summarize my notes and calendar.",
    "Every morning, make a summary of my notes and my calendar.",
    "Every morning, write down what is in my notes and my calendar.",
    "Every morning, check my calendar and tell me what to note.",
    "Every morning, read my calendar and my notes. Do not add a note.",
    "Every morning, read my calendar but don't update my notes.",
])
def test_a_task_that_does_not_ask_for_a_note_stays_guarded(prompt):
    assert not decide(restored(prompt))


@pytest.mark.parametrize("sources", [
    ("manage_calendar", "web_fetch"), ("read_email",), ("manage_calendar", SHARED_NOTES_SOURCE), ()])
def test_other_outside_text_keeps_the_guard(sources):
    assert not decide(restored(), sources=sources)


@pytest.mark.parametrize("state", [
    {"prompt_external_untrusted_seen": True}, {"explicit_untrusted_seen": True}, {"delegated_credential": True},
    {"inherited_sources": ("web_fetch",)}])
def test_outside_text_from_before_the_run_keeps_the_guard(state):
    assert not decide(restored(), **state)


@pytest.mark.parametrize("tool, args", [
    ("manage_notes", {"action": "delete", "id": "n"}),
    ("manage_calendar", {"action": "create_event", "summary": "x"}),
    ("manage_tasks", {"action": "create", "prompt": "x"}),
    ("manage_memory", {"action": "add", "text": "x"}),
    ("send_email", {"to": "bob@example.invalid", "subject": "x", "body": "x"}),
    ("bash", {"command": "id"}),
])
def test_everything_else_keeps_the_guard(tool, args):
    assert not decide(restored(), tool=tool, args=args)


def test_the_permission_is_not_saved_or_passed_on():
    task = restored()
    assert task.task_writes_notes and "task_writes_notes" not in task.to_dict()
    assert not task.continuation(owner="alice", session_id="chat").task_writes_notes
    assert not task.intersect(task).task_writes_notes
    assert not create_request_authority(PROMPT, owner="alice").task_writes_notes
