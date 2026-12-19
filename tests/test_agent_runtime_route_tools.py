"""Truth table for filter_route_tool_schemas, the offered-schema policy filter."""
from types import SimpleNamespace

import pytest

from src.agent_runtime.route_tools import filter_route_tool_schemas
from src.tool_capabilities import delegated_tool_is_blocked


def fn(name):
    return {"type": "function", "function": {"name": name}}


def flat(name):
    return {"name": name}


SCHEMAS = [fn("bash"), fn("read_file"), fn("web_search"), flat("manage_notes"), fn("mcp__email__list_emails")]


def names(result):
    return [s.get("function", {}).get("name", s.get("name")) for s in result]


def run(schemas=SCHEMAS, *, denials=(), policy=None, delegated=False, blocked=delegated_tool_is_blocked):
    return filter_route_tool_schemas(
        schemas, hard_denials=frozenset(denials), tool_policy=policy,
        delegated_credential=delegated, delegated_tool_is_blocked=blocked)


def test_nothing_is_dropped_without_a_reason_and_order_is_kept():
    assert names(run()) == ["bash", "read_file", "web_search", "manage_notes", "mcp__email__list_emails"]


def test_caller_hard_denials_remove_nested_and_flat_schemas():
    assert names(run(denials={"web_search", "manage_notes"})) == [
        "bash", "read_file", "mcp__email__list_emails"]


def test_block_all_policy_removes_everything():
    assert run(policy=SimpleNamespace(block_all_tool_calls=True)) == []


def test_policy_that_does_not_block_all_removes_nothing_by_itself():
    assert len(run(policy=SimpleNamespace(block_all_tool_calls=False))) == len(SCHEMAS)


def test_delegated_credential_removes_the_tools_it_may_not_use():
    # Real predicate: workspace and bridge tools and every MCP tool are blocked.
    assert names(run(delegated=True)) == ["web_search", "manage_notes"]


def test_delegated_predicate_is_not_consulted_for_a_non_delegated_turn():
    def explode(name):
        raise AssertionError("must not be called")

    assert len(run(delegated=False, blocked=explode)) == len(SCHEMAS)


def test_exclusions_compose():
    assert names(run(denials={"web_search"}, delegated=True)) == ["manage_notes"]


@pytest.mark.parametrize("schemas", [None, [], ()])
def test_empty_input_gives_an_empty_list(schemas):
    assert run(schemas) == []


def test_schemas_are_returned_by_identity_not_copied():
    result = run()
    assert all(a is b for a, b in zip(result, SCHEMAS))
