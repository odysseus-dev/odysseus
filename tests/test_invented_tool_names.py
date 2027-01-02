"""A model that invents a tool name is led to the real tool."""
import pytest

from src import clean_agent_preview as preview

TOOLS = ["manage_calendar", "manage_notes", "manage_tasks", "web_search", "web_fetch", "read_file",
         "mcp__email__read_email", "mcp__email__list_emails", "private_browser", "generate_image", "edit_image"]


@pytest.mark.parametrize("name, tool", [
    ("calendar_list_events", "manage_calendar"),
    ("list_calendar_events", "manage_calendar"),
    ("create_note", "manage_notes"),
    ("add_task", "manage_tasks"),
    ("browser_open", "private_browser"),
])
def test_an_invented_name_leads_to_the_tool_it_is_about(name, tool):
    assert preview.meant_tool(name, TOOLS) == tool


@pytest.mark.parametrize("name", ["send_email", "make_image", "frobnicate", "list", "search_files", ""])
def test_a_name_that_fits_several_tools_or_none_is_not_guessed(name):
    assert preview.meant_tool(name, TOOLS) is None


def test_the_tool_stays_on_the_menu_of_that_chat(monkeypatch):
    menus = type(preview._STEADY_MENUS)({("ana", "1"): ("bash",), ("ana", "2"): ("bash",)})
    monkeypatch.setattr(preview, "_STEADY_MENUS", menus)
    for _ in range(2):
        preview.put_on_menu("ana", "1", "manage_calendar")
    preview.put_on_menu("ana", "3", "manage_calendar")
    assert dict(menus) == {("ana", "1"): ("bash", "manage_calendar"), ("ana", "2"): ("bash",)}


@pytest.mark.parametrize("name", ["manage_calendar", "manage_notes", "mcp__email__search_emails"])
def test_one_repeated_lookup_does_not_hide_the_tool(name):
    assert preview.evidence_tool_keeps_distinct_requests_available(name)
