"""A sealed Notes list read and the default filter a model may spell out.

"List my notes" seals the grant to the exact `{"action": "list"}` input. The
manage_notes schema also offers `archived` for a list, false by default, and
some models send that default explicitly. That call is the same read and must
reach the tool; a call that asks for a different read must still be refused.
"""

import json

import pytest

from src.agent_runtime.authority import ExactOperation, create_request_authority
from src.agent_runtime.canonical_engine import validate_batch
from src.agent_runtime.canonical_provider import CandidateRound
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS, function_call_to_tool_block
from src.turn_contract import required_read_operation_for_request


REQUEST = "List my notes"
NOTES_SCHEMA = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes"]


def proposed(args, *, native=True):
    """The operation the canonical engine would dispatch for one model call."""
    arguments = json.dumps(args)
    if native:
        proposal = CandidateRound(
            calls=[{"id": "c1", "name": "manage_notes", "arguments": arguments}], native_seen=True)
    else:
        call = json.dumps({"name": "manage_notes", "arguments": args})
        proposal = CandidateRound(text=f"<tool_call>{call}</tool_call>")
    [(_, block)] = validate_batch(
        proposal, NOTES_SCHEMA, set(), required_read=required_read_operation_for_request(REQUEST))
    return ExactOperation.normalize(block.tool_type, block.content)


def sealed_authority():
    return create_request_authority(REQUEST, owner="alice", session_id="chat-1", canonical_catalog=True)


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("args", [
    {"action": "list"},
    {"action": "list", "archived": False},
    {"action": "list", "archived": "false"},
    {"action": "list", "pinned": False},
    {"action": "list", "archived": False, "pinned": False},
])
def test_a_spelled_out_default_filter_is_the_sealed_list(args, native):
    operation = proposed(args, native=native)
    assert json.loads(operation.input) == {"action": "list"}
    assert sealed_authority().permits(operation)


@pytest.mark.parametrize("args", [
    {"action": "list", "archived": True},
    {"action": "list", "pinned": True},
    {"action": "list", "label": "work"},
])
def test_a_different_list_is_still_outside_the_sealed_read(args):
    with pytest.raises(ValueError, match="changed the required read operation"):
        proposed(args)
    block = function_call_to_tool_block("manage_notes", json.dumps(args))
    assert json.loads(block.content) == args
    assert not sealed_authority().permits(ExactOperation.normalize(block.tool_type, block.content))


@pytest.mark.parametrize("args", [
    {"action": "update", "id": "note-1", "archived": False},
    {"action": "update", "id": "note-1", "pinned": False},
    {"action": "add", "title": "Trip", "content": "Paris", "pinned": False},
])
def test_false_stays_a_change_on_a_write(args):
    """On update, archived=false unarchives and pinned=false unpins."""
    block = function_call_to_tool_block("manage_notes", json.dumps(args))
    assert json.loads(block.content) == args
