"""Where a search looks is an instruction; what it looks for is data.

"Search the internet for the best calendar app" used to be routed to the
calendar, without web search, because "calendar" was read as the target.
"""
import pytest

from src.agent_runtime.authority import create_request_authority
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import (
    FAMILY_TOOLS,
    requested_capabilities,
    resolve_turn_contract,
    selected_tools_for_request,
)

PRIVATE_TOOLS = frozenset().union(*(
    FAMILY_TOOLS[family]
    for family in ("calendar", "contacts", "documents", "email", "memory", "notes", "skills", "tasks")
))

# One topic for each product noun that used to take the turn over.
TOPICS = (
    "the vLLM release notes",
    "the best calendar app",
    "the cheapest Python course",
    "the top email marketing tips",
    "the nicest free document templates",
    "a good task manager",
    "the price of contact lenses",
    "a guide to human memory",
)


def _granted(text):
    return {grant.tool for grant in create_request_authority(text).grants}


def _offered(text):
    return resolve_turn_contract(
        capabilities=requested_capabilities(text),
        schemas=FUNCTION_TOOL_SCHEMAS,
        policy=ToolPolicy(),
        selected_tools=selected_tools_for_request(text),
        message=text,
    ).offered


@pytest.mark.parametrize("topic", TOPICS)
@pytest.mark.parametrize("request_text", (
    "Search the web for {}",
    "Search the internet for {}",
    "Can you search the internet for {}?",
    "Do a web search for {}",
    "Look up {} on the internet",
    "Google {}",
))
def test_explicit_web_search_ignores_product_nouns_in_the_query(request_text, topic):
    text = request_text.format(topic)
    assert requested_capabilities(text) == {"search_browser"}
    assert "web_search" in _granted(text)
    assert "web_search" in _offered(text)
    assert not _granted(text) & PRIVATE_TOOLS


@pytest.mark.parametrize("text", (
    "上网搜一下最新的 Python 版本",
    "联网搜索 Docker 教程",
    "网上查一下 email 营销技巧",
    "帮我上网查 calendar 应用推荐",
))
def test_chinese_web_search_ignores_product_nouns_in_the_query(text):
    assert requested_capabilities(text) == {"search_browser"}
    assert "web_search" in _granted(text)
    assert not _granted(text) & PRIVATE_TOOLS


@pytest.mark.parametrize("text,family", (
    ("Search my email for the online course", "email"),
    ("Look through my inbox for the online course", "email"),
    ("Search my notes for the online course", "notes"),
    ("Check my calendar for the online course", "calendar"),
    ("Search my documents for the online course", "documents"),
))
def test_search_of_an_own_store_does_not_go_online(text, family):
    assert requested_capabilities(text) == {family}
    assert "web_search" not in _granted(text)
    assert "web_search" not in _offered(text)


@pytest.mark.parametrize("text,families", (
    ("Search the internet for flight times and add them to my calendar", {"search_browser", "calendar"}),
    ("Search the internet for the best calendar app and create a note with it", {"search_browser", "notes"}),
    ("Search the internet for pasta recipes and save one as a note", {"search_browser", "notes"}),
    ("Search the web for email tips. Then create a document with them.", {"search_browser", "documents"}),
))
def test_a_request_after_the_search_keeps_its_own_family(text, families):
    assert requested_capabilities(text) == families


@pytest.mark.parametrize("text,families", (
    ("Do not search the internet, check my notes", {"notes"}),
    ("Look online for my calendar app's manual", {"search_browser"}),
    ("Create a note: search the internet for a calendar app", {"notes"}),
    ("Google Calendar is not syncing", {"calendar"}),
    ("Show my calendar", {"calendar"}),
))
def test_other_requests_are_routed_as_before(text, families):
    assert requested_capabilities(text) == families
