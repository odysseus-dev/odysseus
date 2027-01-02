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


def menu(text, error=httpx.ReadTimeout("slow"), model="Ajax"):
    for _ in range(spec_router._SLOW_ANSWERS_BEFORE_PAUSE):
        spec_router._note_answer(error)
    contract = resolve_turn_contract(
        capabilities=set(FAMILY_TOOLS), schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
    routed = asyncio.run(ajax_loop._spec_router_contract_async(
        contract, [{"role": "user", "content": text}], set(), URL, model, "tester", {}))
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
