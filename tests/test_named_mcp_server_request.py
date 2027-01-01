"""Naming an MCP server as the way to do something is not a question about its tools."""
import pytest

from backend.agent.capabilities import explicitly_read_only_request
from src.turn_contract import required_read_operation_for_request, selected_tools_for_request


@pytest.mark.parametrize("text", [
    "Use the Harbor MCP tools to check which berths are unavailable. Do not make any changes.",
    "use my Home Assistant MCP server to show which lights are on",
    "With the GitHub MCP tools, list my open issues",
    "check which lights are on using the home assistant mcp tools",
    "via the harbor mcp server show available berths",
])
def test_a_task_for_a_server_leaves_its_tools_available(text):
    assert selected_tools_for_request(text) is None
    assert required_read_operation_for_request(text) is None


@pytest.mark.parametrize("text", [
    "Show all available MCP tools", "which MCP tools can you use?", "what tools does the Harbor MCP server expose?",
    "Which MCP tools can I use to check email?", "which tools are available with the Harbor MCP server?",
])
def test_a_question_about_the_tools_still_lists_them(text):
    assert selected_tools_for_request(text) == {"manage_mcp"}
    operation = required_read_operation_for_request(text)
    assert (operation.tool, dict(operation.args)) == ("manage_mcp", {"action": "list_tools"})


@pytest.mark.parametrize("text, read_only", [
    ("Check the berths. Do not make any changes.", True), ("Check the berths without making changes", True),
    ("Do not make any changes to the title, but fix the typo in the text", False),
])
def test_no_changes_means_reading_only(text, read_only):
    assert explicitly_read_only_request(text) is read_only
