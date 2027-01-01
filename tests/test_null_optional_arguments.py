"""A model may send null for the optional fields that it does not need."""
import json

import jsonschema
import pytest

from src.agent_runtime.canonical_engine import RunValidationError, validate_batch
from src.agent_runtime.canonical_provider import CandidateRound
from src.clean_agent_preview import normalize_preview_call_args
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

SCHEMAS = {schema["function"]["name"]: schema for schema in FUNCTION_TOOL_SCHEMAS}
# The name of the email tools when the built-in email server runs.
SCHEMAS["mcp__email__list_emails"] = {"function": {
    **SCHEMAS["list_emails"]["function"], "name": "mcp__email__list_emails"}}
# A tool of someone else, which may give null a meaning of its own.
SCHEMAS["mcp__files__list_changes"] = {"function": {
    "name": "mcp__files__list_changes", "parameters": {"type": "object", "properties": {
        "after": {"type": ["string", "null"]}, "folder": {"type": "string"}, "limit": {"type": "integer"},
        "deep": {"type": "boolean"}}, "additionalProperties": {"type": "string"}}}}
WEEK = {"action": "list_events", "start": "2027-01-04", "end": "2027-01-11"}


def sent(*calls):
    """The arguments that reach the tools."""
    batch = validate_batch(CandidateRound(native_seen=True, calls=[
        {"id": f"call_{number}", "name": name, "arguments": json.dumps(args)} for number, (name, args) in enumerate(calls)
    ]), list(SCHEMAS.values()), set())
    return [block.content for _, block in batch]


def filled(name, args):
    """Every other field of the tool is null."""
    return {**dict.fromkeys(SCHEMAS[name]["function"]["parameters"]["properties"]), **args}


@pytest.mark.parametrize("name, args", [
    ("manage_calendar", WEEK),
    ("manage_notes", {"action": "view", "id": "note"}),
    ("manage_tasks", {"action": "list"}),
    ("manage_memory", {"action": "list"}),
    ("web_search", {"query": "weather in Lisbon"}),
    ("list_emails", {}),
    ("mcp__email__list_emails", {}),
])
def test_null_counts_as_not_given_when_a_call_looks_something_up(name, args):
    assert sent((name, filled(name, args))) == sent((name, args))

    _, cleaned = normalize_preview_call_args(name, filled(name, args))
    jsonschema.validate(cleaned, SCHEMAS[name]["function"]["parameters"])


@pytest.mark.parametrize("name, args", [
    ("manage_calendar", {"action": "update_event", "uid": "lunch", "location": None}),
    ("manage_calendar", {"action": "delete_event", "uid": "lunch", "summary": None}),
    ("manage_notes", {"action": "update", "id": "note", "content": None}),
    ("bulk_email", {"action": "mark_read", "folder": None}),
    # The defaults: a run every day, and a reminder half an hour before the event.
    ("manage_tasks", {"action": "create", "name": "Report", "cron_expression": "0 14 * * 1", "schedule": None}),
    ("manage_calendar", {"action": "create_event", "summary": "Fire alarm test", "dtstart": "2027-01-06T12:00",
                         "description": "Reminder: it lasts 30 minutes", "reminder_minutes": None}),
    # Without the name this search returns every contact.
    ("manage_contact", {"action": "search", "phones": ["202-555-0104"], "name": None}),
    ("search_chats", {"query": None}),
])
def test_null_is_refused_when_it_could_mean_more_or_is_required(name, args):
    with pytest.raises(RunValidationError, match="expected type|provide required fields query"):
        sent((name, args))


def test_a_refusal_names_every_null_at_once():
    event = {"action": "create_event", "summary": "Lunch", "dtstart": "2027-01-06T12:00"}
    with pytest.raises(RunValidationError) as refusal:
        sent(("manage_calendar", {**filled("manage_calendar", event), "private-name": None}))
    named = str(refusal.value).split("These fields cannot be null: ")[1].split(". ")[0].split(", ")
    assert set(named) == set(filled("manage_calendar", {})) - set(event)

    with pytest.raises(RunValidationError) as refusal:
        sent(("manage_calendar", {**event, "location": None}))
    assert str(refusal.value) == "location: expected type string"


def test_null_for_a_tool_of_someone_else_is_kept():
    [content] = sent(("mcp__files__list_changes", {"after": None}))
    assert json.loads(content) == {"after": None}

    with pytest.raises(RunValidationError) as refusal:
        sent(("mcp__files__list_changes", {
            "after": None, "deep": "very", "folder": None, "limit": None, "private-name": None}))
    assert "These fields cannot be null: folder, limit." in str(refusal.value)


def test_the_same_call_with_and_without_null_is_a_duplicate():
    with pytest.raises(RunValidationError, match="Duplicate"):
        sent(("manage_calendar", WEEK), ("manage_calendar", {**WEEK, "query": None}))
