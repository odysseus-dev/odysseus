"""A request like "List my chats" seals one read. The same read in another spelling has to pass."""
import json

import pytest

from src.agent_runtime.authority import ExactOperation, create_request_authority
from src.agent_runtime.canonical_engine import validate_batch
from src.agent_runtime.canonical_provider import CandidateRound
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS, function_call_to_tool_block
from src.turn_contract import required_read_operation_for_request
from tests.approval_security_helpers import security_admin  # noqa: F401

pytestmark = pytest.mark.usefixtures("security_admin")


@pytest.fixture(autouse=True)
def _strict_authority_safeguard_enabled(monkeypatch):
    """Keep dev's strict per-request authority assertions under safeguard-on mode."""
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)

CASES = {
    "List my chats.": ("list_sessions", {}),
    "List my models.": ("list_models", {}),
    "What do you remember about me?": ("manage_memory", {"action": "list"}),
    "List my notes.": ("manage_notes", {"action": "list"}),
    "List my documents.": ("manage_documents", {"action": "list"}),
}


def _permits(request, args):
    tool = CASES[request][0]
    block = function_call_to_tool_block(tool, json.dumps(args))
    authority = create_request_authority(request, owner="alice", session_id="chat", canonical_catalog=True)
    assert {grant.tool: grant.inputs for grant in authority.grants}[tool] is not None, "the read is sealed"
    return authority.permits(ExactOperation.normalize(block.tool_type, block.content))


def _engine_accepts(request, args):
    tool = CASES[request][0]
    schemas = [schema for schema in FUNCTION_TOOL_SCHEMAS if schema["function"]["name"] == tool]
    call = CandidateRound(calls=[{"id": "1", "name": tool, "arguments": json.dumps(args)}], native_seen=True)
    try:
        return bool(validate_batch(call, schemas, set(), required_read=required_read_operation_for_request(request)))
    except ValueError as error:
        assert "changed the required read operation" in str(error)
        return False


@pytest.mark.parametrize("request_text, extra", [
    *((request, {}) for request in CASES),
    # Spelled-out defaults and empty filters.
    ("List my chats.", {"filter": ""}),
    ("List my models.", {"filter": ""}),
    ("List my notes.", {"archived": False, "pinned": False, "label": ""}),
    # The request named no number, so a page of the list is the same list.
    ("List my documents.", {"limit": 20}),
])
def test_the_same_read_in_another_spelling_passes(request_text, extra):
    args = {**CASES[request_text][1], **extra}
    assert _permits(request_text, args) and _engine_accepts(request_text, args)


@pytest.mark.parametrize("request_text, args", [
    ("List my chats.", {"filter": "salary"}),
    ("List my models.", {"filter": "recommended"}),
    ("List my notes.", {"action": "list", "archived": True}),
    ("List my notes.", {"action": "list", "label": "work"}),
    ("List my notes.", {"action": "add", "title": "x"}),
    ("List my documents.", {"action": "list", "search": "tax"}),
    ("List my documents.", {"action": "delete", "document_id": "1"}),
    ("What do you remember about me?", {"action": "add", "text": "x"}),
    ("What do you remember about me?", {"action": "delete", "memory_id": "1"}),
    ("What do you remember about me?", {"action": "search", "text": "bank"}),
])
def test_another_read_or_a_change_is_still_refused(request_text, args):
    assert not _permits(request_text, args) and not _engine_accepts(request_text, args)


def test_a_number_in_the_request_stays_exact():
    authority = create_request_authority("List 5 documents", owner="alice", session_id="chat", canonical_catalog=True)
    sealed = {grant.tool: grant.inputs for grant in authority.grants}.get("manage_documents")
    if sealed is not None and any("limit" in json.loads(text) for text in sealed):
        assert not authority.permits(ExactOperation.normalize("manage_documents", '{"action":"list","limit":500}'))
