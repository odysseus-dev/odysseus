"""While the router is too slow, Ajax gets a shorter menu; with no router or a dead one, the menu is unchanged."""
import asyncio

import httpx
import pytest

from src import ajax_loop, spec_router
from src.tool_index import ToolIndex
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import FAMILY_TOOLS, resolve_turn_contract

URL = "http://model.invalid/v1/chat/completions"


@pytest.fixture(autouse=True)
def router(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router.invalid")
    monkeypatch.setattr(ajax_loop, "_stored_model_tool_surface", lambda *a, **k: "spec")
    spec_router.end_pause()
    yield
    spec_router.end_pause()


def menu(text, error=httpx.ReadTimeout("slow"), model="Ajax", messages=None):
    for _ in range(spec_router._SLOW_ANSWERS_BEFORE_PAUSE):
        spec_router._note_answer(error)
    contract = resolve_turn_contract(
        capabilities=set(FAMILY_TOOLS), schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
    turn_messages = list(messages) if messages is not None else [{"role": "user", "content": text}]
    routed = asyncio.run(ajax_loop._spec_router_contract_async(
        contract, turn_messages, set(), URL, model, "tester", {}))
    assert {schema["function"]["name"] for schema in routed.schemas()} == set(routed.offered)
    return set(routed.offered), set(contract.offered)


def test_a_slow_router_gives_the_everyday_tools():
    short, full = menu("who are you")
    assert len(short) < len(full) / 2
    assert {"manage_notes", "manage_calendar", "manage_tasks", "web_search"} & full <= short


@pytest.mark.parametrize("text, tool", [
    ("delete the newsletter emails", "delete_email"),
    ("which model endpoints do I have?", "manage_endpoints"),
])
def test_the_wording_adds_its_tools(text, tool):
    short, full = menu(text)
    assert tool in full and tool in short


@pytest.mark.parametrize("error, model", [
    (httpx.ConnectError("nothing listens"), "Ajax"),
    (httpx.ReadTimeout("slow"), "another-model"),
])
def test_the_full_menu_stays(error, model):
    kept, full = menu("who are you", error, model)
    assert kept == full


def test_hints_need_no_embedding_model():
    assert "manage_calendar" in ToolIndex.hinted_tools("what is on my calendar")


@pytest.mark.parametrize("followup", [
    "Delete the first one",
    "Archive it",
    "Mark it as read",
    "Yes, go ahead",
])
def test_prior_email_tool_keeps_email_mutations_on_followup(followup):
    messages = [
        {"role": "user", "content": "Check my inbox"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "list_emails", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "1. Promo newsletter"},
        {"role": "assistant", "content": "You have 1 email: Promo newsletter."},
        {"role": "user", "content": followup},
    ]
    short, full = menu(followup, messages=messages)
    expected = {"delete_email", "archive_email", "bulk_email", "mark_email_read", "send_email"} & full
    assert expected
    assert expected <= short


def test_unrelated_turn_still_omits_email_mutations_when_no_prior_email_tool():
    short, full = menu("who are you")
    assert "delete_email" in full
    assert "delete_email" not in short
    assert "archive_email" not in short


def test_prior_contact_tool_does_not_expand_email_mutations():
    messages = [
        {"role": "user", "content": "Look up Alice"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "resolve_contact", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "alice@example.com"},
        {"role": "assistant", "content": "Alice is alice@example.com."},
        {"role": "user", "content": "Thanks"},
    ]
    short, full = menu("Thanks", messages=messages)
    assert "delete_email" in full
    assert "delete_email" not in short
    assert "archive_email" not in short


def test_disabled_prior_email_tool_does_not_expand_remaining_email_tools():
    for _ in range(spec_router._SLOW_ANSWERS_BEFORE_PAUSE):
        spec_router._note_answer(httpx.ReadTimeout("slow"))
    policy = ToolPolicy(disabled_tools=frozenset({"list_emails"}))
    contract = resolve_turn_contract(
        capabilities=set(FAMILY_TOOLS), schemas=FUNCTION_TOOL_SCHEMAS, policy=policy)
    assert "list_emails" not in contract.offered
    assert "delete_email" in contract.offered
    messages = [
        {"role": "user", "content": "Check my inbox"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "list_emails", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "Denied"},
        {"role": "assistant", "content": "I cannot list emails."},
        {"role": "user", "content": "Okay thanks"},
    ]
    routed = asyncio.run(ajax_loop._spec_router_contract_async(
        contract, messages, set(), URL, "Ajax", "tester", {}))
    assert "delete_email" not in routed.offered
    assert "archive_email" not in routed.offered


def test_prior_mcp_email_tool_expands_mcp_email_mutations():
    for _ in range(spec_router._SLOW_ANSWERS_BEFORE_PAUSE):
        spec_router._note_answer(httpx.ReadTimeout("slow"))
    mcp_schemas = [
        {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}}
        for name in (
            "mcp__email__list_emails",
            "mcp__email__delete_email",
            "mcp__email__archive_email",
            "mcp__email__send_email",
        )
    ]
    contract = resolve_turn_contract(
        capabilities=set(FAMILY_TOOLS),
        schemas=list(FUNCTION_TOOL_SCHEMAS) + mcp_schemas,
        policy=ToolPolicy(),
    )
    messages = [
        {"role": "user", "content": "Check my inbox"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "mcp__email__list_emails", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "1. Newsletter"},
        {"role": "assistant", "content": "You have 1 email."},
        {"role": "user", "content": "Delete the first one"},
    ]
    routed = asyncio.run(ajax_loop._spec_router_contract_async(
        contract, messages, set(), URL, "Ajax", "tester", {}))
    assert {"mcp__email__delete_email", "mcp__email__archive_email", "mcp__email__send_email"} <= set(routed.offered)
