"""A web search and a new document or note in one message keep both halves."""
import json

import pytest

from src.agent_runtime.authority import create_request_authority
from src.tool_policy import ToolPolicy, WEB_ACCESS_TOOL_NAMES
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import (
    FAMILY_TOOLS, requested_capabilities, resolve_turn_contract, selected_tools_for_request,
)
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

SEARCH_AND_DOCUMENT = (
    "Search the web for the latest stable Python version, then create a short document "
    "titled 'Python today' summarizing it."
)
SEARCH_AND_NOTE = (
    "Search the web for the latest stable Python version, then create a note titled 'Python today'."
)


def _contract(message, disabled=()):
    """Resolve the turn the way the chat route does, with a real request authority."""
    policy = ToolPolicy(disabled_tools=frozenset(disabled))
    selected = selected_tools_for_request(message)
    return resolve_turn_contract(
        capabilities=requested_capabilities(message), schemas=FUNCTION_TOOL_SCHEMAS,
        policy=policy, selected_tools=selected, required_tools=selected or (), message=message,
        request_authority=create_request_authority(message, owner="u", policy=policy),
    )


@pytest.mark.parametrize("message, creator, families", [
    (SEARCH_AND_DOCUMENT, "create_document", {"search_browser", "documents"}),
    ("Hey, " + SEARCH_AND_DOCUMENT, "create_document", {"search_browser", "documents"}),
    ("Look up the latest stable Python version online and write a document about it.",
     "create_document", {"search_browser", "documents"}),
    ("Search the web for lunch recipes. Create a document with the best three.",
     "create_document", {"search_browser", "documents"}),
    (SEARCH_AND_NOTE, "manage_notes", {"search_browser", "notes"}),
])
def test_search_then_create_offers_both_halves_and_no_other_family(message, creator, families):
    contract = _contract(message)

    assert {"web_search", creator} <= contract.offered
    assert not contract.unavailable
    allowed = set().union(*(FAMILY_TOOLS[f] for f in families)) | {"ask_user", "update_plan"}
    assert contract.offered <= allowed


def test_disabled_web_search_keeps_the_document_half():
    contract = _contract(SEARCH_AND_DOCUMENT, WEB_ACCESS_TOOL_NAMES)

    assert "create_document" in contract.offered
    assert not contract.offered & WEB_ACCESS_TOOL_NAMES


def test_disabled_document_creation_is_not_restored():
    contract = _contract(SEARCH_AND_DOCUMENT, {"create_document"})

    assert "web_search" in contract.offered
    assert "create_document" not in contract.offered


def test_search_only_stays_narrow():
    contract = _contract("Search the web for the latest stable Python version.")

    assert contract.offered == {"web_search", "private_browser", "ask_user", "update_plan"}


@pytest.mark.parametrize("message", [
    "Create a short document titled 'Python today'.",
    "Search my documents for the latest Python notes",
    "Search my documents for Python, then create a document summarizing it.",
    "Search my documents for the web server setup, then create a document summarizing it.",
])
def test_document_only_requests_get_no_web_tools(message):
    contract = _contract(message)

    assert {"create_document", "manage_documents"} <= contract.offered
    assert contract.offered <= FAMILY_TOOLS["documents"] | {"ask_user", "update_plan"}


@pytest.mark.parametrize("message", [
    "Search the web for the latest Python version, but do not create a document.",
    "Search the web for the latest Python version, then don't create a document.",
    "Search the web server logs and write a document about the errors.",
])
def test_negated_creation_and_local_web_nouns_are_not_a_search_and_create_turn(message):
    contract = _contract(message)

    assert not {"web_search", "create_document"} <= contract.offered


async def _chat_contract(monkeypatch, message, *, full_access):
    from routes import chat_routes

    # Cookbook saves Ajax with the "spec" surface.
    monkeypatch.setattr(chat_routes, "_configured_model_tool_surface_raw",
                        lambda *args, **kwargs: "spec", raising=False)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr("src.agent_runtime.authority.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr("src.tool_security.signed_in_admin", lambda owner: True)
    monkeypatch.setattr("src.tool_security._full_access_setting_enabled", lambda: full_access)
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {}, session_model="Ajax-9B-GGUF")
    monkeypatch.setattr(chat_routes, "coerce_message_and_session",
                        lambda *args, **kwargs: (message, "session-1"))
    contracts = []

    async def capture_agent(*args, **kwargs):
        contracts.append(kwargs["turn_contract"])
        yield f'data: {json.dumps({"delta": "done"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", capture_agent)
    request = _RouteRequest("agent")
    request._form.update({"message": message, "compare_mode": "false"})
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    return contracts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("message, creator", [
    (SEARCH_AND_DOCUMENT, "create_document"),
    (SEARCH_AND_NOTE, "manage_notes"),
])
async def test_chat_route_offers_both_halves_to_ajax(monkeypatch, message, creator):
    # Full Access would add every family and hide that decision.
    contract = await _chat_contract(monkeypatch, message, full_access=False)
    assert {"web_search", creator} <= contract.offered


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [True, False])
@pytest.mark.parametrize("message", ["Add to todo passport", "put milk on my shopping list", "Huh"])
async def test_wording_does_not_withhold_personal_tools_from_the_router(monkeypatch, message, full_access):
    contract = await _chat_contract(monkeypatch, message, full_access=full_access)
    assert {"manage_notes", "manage_calendar", "manage_memory"} <= contract.offered
