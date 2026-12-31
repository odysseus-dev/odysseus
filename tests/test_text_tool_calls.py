"""Calls that a model writes as text, in the layouts that it was trained on."""
import json

import pytest

from src import tool_approvals
from src.agent_runtime.authority import create_request_authority
from src.agent_runtime.tool_transport import (
    TextCallError, TextCallFilter, read_text_calls, tries_a_text_call, without_text_calls,
)
from src.tool_execution import AgentExecutionBridge, bind_execution_bridge
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_full_inventory_contract
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import frames, request, run, script
from tests.test_hv2_canonical_provider_wire import _answer_round, candidate_and_offline  # noqa: F401
from tests.test_tool_transport import LOCAL, ask, fresh_routes, outputs, text_round  # noqa: F401

FUNCTIONS = {"search": {"name": "search", "parameters": {"type": "object", "properties": {
    "query": {"type": "string"}, "limit": {"type": "integer"}, "exact": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "since": {"anyOf": [{"type": "string"}, {"type": "null"}]}, "sort": {"enum": ["new", "old"]}}}}}

QWEN = "<tool_call>\n<function={name}>\n<parameter={key}>\n{value}\n</parameter>\n</function>\n</tool_call>"
DEEPSEEK = ('<｜DSML｜function_calls>\n<｜DSML｜invoke name="{name}">\n<｜DSML｜parameter name="{key}" string="true">{value}'
            '</｜DSML｜parameter>\n</｜DSML｜invoke>\n</｜DSML｜function_calls>')
DEEPSEEK_DOUBLE = DEEPSEEK.replace("｜", "｜｜").replace("function_calls", "tool_calls")
MINIMAX = ('<minimax:tool_call>\n<invoke name="{name}">\n<parameter name="{key}">{value}</parameter>\n</invoke>\n'
           '</minimax:tool_call>')
LAYOUTS = [QWEN, DEEPSEEK, DEEPSEEK_DOUBLE, MINIMAX]
layouts = pytest.mark.parametrize("layout", LAYOUTS, ids=["qwen", "deepseek", "deepseek-double", "minimax"])


def fill(layout, name, key, value):
    return layout.replace("{name}", name).replace("{key}", key).replace("{value}", value)


def pieces(text, size=7):
    return [chunk for start in range(0, len(text), size) for chunk in text_round(text[start:start + size])[:1]
            ] + text_round("")[1:]


@layouts
async def test_the_call_runs_and_the_reader_sees_only_the_answer(monkeypatch, security_admin, layout):
    source = security_admin / "input.txt"
    source.write_text("first local evidence")

    client, chunks, events = await ask(
        monkeypatch, security_admin,
        [pieces("Let me look. " + fill(layout, "read_file", "path", str(source))), _answer_round("openai")],
        endpoint_url=LOCAL, model="local/other")

    assert outputs(events) == ["first local evidence"]
    assert "first local evidence" in json.dumps(client.payloads[1]["messages"])
    shown = "".join(event.get("delta", "") for event in events if not event.get("type"))
    assert shown == "Let me look. Both files contain local evidence."


@layouts
async def test_a_change_still_waits_for_approval(monkeypatch, security_admin, layout):
    target = security_admin / "result.txt"
    writes = []
    monkeypatch.setattr(tool_approvals, "tool_approval_store", tool_approvals.ToolApprovalStore())

    async def backend(tool, content, *_):
        writes.append(tool)
        return "write_file: completed", {"output": "written"}

    bridge = AgentExecutionBridge(backend, frozenset({"write_file"}), name="text-calls",
                                  endpoint_id="http://inert-bridge.invalid")
    options = request(security_admin, "main")
    options["messages"] = [{"role": "user", "content": "Create result.txt in the workspace."}]
    options["turn_contract"] = resolve_full_inventory_contract(
        schemas=[schema for schema in FUNCTION_TOOL_SCHEMAS if schema["function"]["name"] == "write_file"],
        policy=ToolPolicy())
    text = fill(layout, "write_file", "path", str(target))
    text = text.replace(f"{target}\n</parameter>", f"{target}\n</parameter>\n<parameter=content>\nnew\n</parameter>")
    for mark in ("</｜DSML｜parameter>", "</｜｜DSML｜｜parameter>", "</parameter>"):
        opening = mark.replace("</", "<").replace(">", ' name="content">')
        text = text.replace(f"{target}{mark}", f"{target}{mark}{opening}new{mark}")
    with bind_execution_bridge(bridge):
        options["request_authority"] = create_request_authority(
            options["messages"][0]["content"], owner="alice", session_id="candidate", workspace=str(security_admin),
            execution_allowed=True, client_runtime_context=options["client_runtime_context"])
        script(monkeypatch, [frames(answer=text)])
        _, events = await run(options, "main")

    output = next(event for event in events if event.get("type") == "tool_output")
    assert output["approval_required"] and output["blocked"]
    assert len([event for event in events if event.get("type") == "ask_user"]) == 1
    assert not writes and not target.exists()


async def test_a_layout_that_is_not_read_gets_another_try(monkeypatch, security_admin):
    client, chunks, events = await ask(
        monkeypatch, security_admin,
        [text_round('<invoke name="read_file"><parameter name="path">input.txt</parameter></invoke>'),
         _answer_round("openai")], endpoint_url=LOCAL, model="local/other")

    assert outputs(events) == []
    assert "Tool call validation error" in client.payloads[1]["messages"][-1]["content"]
    assert not any(chunk.startswith("event: error") for chunk in chunks)


@pytest.mark.parametrize("key, written, value", [
    ("query", "two\nlines", "two\nlines"),
    ("query", "42", "42"),
    ("query", 'a "</parameter>" tag', 'a "</parameter>" tag'),
    ("limit", "5", 5),
    ("limit", "many", "many"),
    ("exact", "True", True),
    ("exact", "false", False),
    ("tags", '["a", "b"]', ["a", "b"]),
    ("since", "null", "null"),
    ("sort", "new", "new"),
    ("unknown", "5", "5"),
])
def test_values_get_the_type_that_the_schema_names(key, written, value):
    for layout in (QWEN, MINIMAX):
        assert read_text_calls(fill(layout, "search", key, written), FUNCTIONS) == [
            {"name": "search", "arguments": {key: value}}]


def test_deepseek_says_which_values_are_text():
    text = fill(DEEPSEEK, "search", "limit", "5")
    assert read_text_calls(text, FUNCTIONS)[0]["arguments"] == {"limit": "5"}
    assert read_text_calls(text.replace('"true"', '"false"'), FUNCTIONS)[0]["arguments"] == {"limit": 5}


def test_several_calls_and_the_empty_pair_of_some_qwen_models():
    first, second = (fill(QWEN, "search", "query", word) for word in ("one", "two"))
    first = first.replace("<tool_call>\n", "<tool_call>\n<function></function>\n")
    expected = [{"name": "search", "arguments": {"query": word}} for word in ("one", "two")]
    assert read_text_calls(first + "\n" + second, FUNCTIONS) == expected

    invokes = [fill(DEEPSEEK, "search", "query", word).split("\n", 1)[1].rsplit("\n", 1)[0] for word in ("one", "two")]
    together = "<｜DSML｜function_calls>\n" + "\n".join(invokes) + "\n</｜DSML｜function_calls>"
    assert read_text_calls(together, FUNCTIONS) == expected


@layouts
def test_a_broken_call_rejects_the_whole_round(layout):
    good = fill(layout, "search", "query", "one")
    closing = "</｜" if "DSML" in layout else "</"
    cut_off = good[:good.rindex(closing)]
    for text in (good + cut_off, good + good[:len(good) // 2], good.replace("one", good),
                 good + ' <invoke name="search">'):
        with pytest.raises(ValueError):
            read_text_calls(text, FUNCTIONS)


def test_an_argument_cannot_be_given_twice():
    text = fill(MINIMAX, "search", "query", 'a</parameter><parameter name="query">b')
    with pytest.raises(TextCallError, match="twice"):
        read_text_calls(text, FUNCTIONS)


@layouts
def test_an_example_is_not_a_call(layout):
    call = fill(layout, "search", "query", "one").replace("\n", "")
    for text in (f"```\n{call}\n```", f"Write `{call}` for that.", f"> {call}", f'It said "{call}".'):
        assert not tries_a_text_call(text)
        assert read_text_calls(text, FUNCTIONS) == []
        assert without_text_calls(text) == text
        shown = TextCallFilter()
        assert "".join(map(shown.feed, text)) + shown.finish() == text


@layouts
def test_prose_around_a_call_stays(layout):
    text = "First. " + fill(layout, "search", "query", "one") + " Then."
    assert tries_a_text_call(text)
    assert without_text_calls(text) == "First.   Then."


def test_long_input_is_read_in_linear_time():
    import time

    start = time.monotonic()
    for text in ("<tool_call>" * 20_000, "<tool_call><function=x>" + "<parameter=a>" * 20_000 + "</tool_call>",
                 "<tool_call>" + "<function></function>" * 20_000 + "</tool_call>", "<" * 200_000,
                 "<tool_call><function=x>" + " " * 200_000 + "</tool_call>"):
        with pytest.raises(TextCallError) if "tool_call" in text else pytest.MonkeyPatch.context():
            read_text_calls(text, FUNCTIONS)
        shown = TextCallFilter()
        shown.feed(text)
    assert time.monotonic() - start < 5
