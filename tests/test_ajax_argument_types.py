"""A tool call with a clear value in the wrong type runs instead of failing."""
import pytest

from src.clean_agent_preview import fit_argument_types

STRINGS = {"type": "array", "items": {"type": "string"}}


@pytest.mark.parametrize("rule, given, used", [
    (STRINGS, "1. Collect the news.\n2. Write it down.\n", ["Collect the news.", "Write it down."]),
    (STRINGS, "- a\n* b\n3) c", ["a", "b", "c"]),
    (STRINGS, '["a", "b"]', ["a", "b"]),
    (STRINGS, "2.5 litres of water, warm", ["2.5 litres of water, warm"]),
    (STRINGS, ["a"], ["a"]),
    ({"type": "array", "items": {"type": "object"}}, '[{"text": "eggs"}]', [{"text": "eggs"}]),
    ({"type": "array", "items": {"type": "object"}}, "eggs", "eggs"),  # unclear, still refused
    ({"type": "array", "items": {"type": "string", "enum": ["monday"]}}, "weekly", "weekly"),
    ({"type": "integer"}, "5", 5),
    ({"type": "integer"}, "five", "five"),
    ({"type": "number"}, "0.5", 0.5),
    ({"type": "boolean"}, "False", False),
    ({"type": "boolean"}, "maybe", "maybe"),
    ({"type": "string"}, 47, "47"),
    ({"type": "string"}, True, True),
    ({"type": "string"}, "5", "5"),
    ({}, "5", "5"),
])
def test_value_is_read_in_the_type_the_tool_takes(rule, given, used):
    args = {"value": given}
    fit_argument_types(args, {"function": {"parameters": {"properties": {"value": rule, "other": STRINGS}}}})
    assert args == {"value": used} and type(args["value"]) is type(used)


@pytest.mark.parametrize("action, read_as", [("key", "press"), ("press_key", "press"), ("press", "press"), ("fly", "fly")])
def test_pressing_a_key_under_another_name(action, read_as):
    schema = {"function": {"parameters": {"properties": {"action": {"type": "string", "enum": ["open", "press"]}}}}}
    args = {"action": action, "key": "Enter"}
    fit_argument_types(args, schema)
    assert args == {"action": read_as, "key": "Enter"}


def test_key_stays_as_it_is_for_tools_that_press_nothing():
    schema = {"function": {"parameters": {"properties": {"action": {"type": "string", "enum": ["list", "set"]}}}}}
    args = {"action": "key"}
    fit_argument_types(args, schema)
    assert args == {"action": "key"}
