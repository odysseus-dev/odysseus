"""A lookup changed nothing, so the answer does not warn about an unverified change."""
import pytest

from src.agent_runtime import user_mcp


class Manager:
    _tools = {"s1": [{"name": "list_berths"}, {"name": "get_or_create_ticket"}, {"name": "searchAndReplace"},
                     {"name": "book_berth"}, {"name": "berths", "annotations": {"readOnlyHint": True}},
                     {"name": "list_reset", "annotations": {"readOnlyHint": False}}]}

    def get_server_status(self, _server):
        return {"name": "Harbor"}


@pytest.mark.parametrize("name, lookup", [
    ("list_berths", True), ("berths", True), ("get_or_create_ticket", False), ("searchAndReplace", False),
    ("book_berth", False), ("list_reset", False), ("list_unknown", False)])
def test_only_lookups_go_without_the_warning(monkeypatch, name, lookup):
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: Manager())
    assert user_mcp.only_looks_up(f"mcp__s1__{name}") is lookup
    assert user_mcp.only_looks_up(name) is False
