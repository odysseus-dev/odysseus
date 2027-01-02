"""The tool list stays the same between turns, and listing a tool never permits it."""

import copy
import json

import pytest

from src.agent_runtime.tool_menu import ToolMenus
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)

CHAT = ("alice", "chat-1")


def tool(name, actions=None, **properties):
    parameters = {"type": "object", "properties": dict(properties)}
    if actions:
        parameters["properties"]["action"] = {"type": "string", "enum": list(actions)}
        parameters["required"] = ["action"]
    return {"type": "function", "function": {"name": name, "description": name, "parameters": parameters}}


def names(schemas):
    return [s["function"]["name"] for s in schemas]


def actions(schemas, name):
    schema = next(s for s in schemas if s["function"]["name"] == name)
    return schema["function"]["parameters"]["properties"]["action"]["enum"]


@pytest.fixture
def menus():
    return ToolMenus()


def show(menus, offered, chat=CHAT, removed=(), **kwargs):
    return menus.present(chat, offered, still_available=lambda earlier: [
        s for s in earlier if s["function"]["name"] not in removed], **kwargs)


def test_a_narrower_request_shows_the_same_list(menus):
    first = show(menus, [tool("create_document"), tool("manage_notes", ["list", "add"])])

    assert show(menus, [tool("manage_notes", ["list"])]) == first


def test_actions_are_added_without_reordering_the_earlier_ones(menus):
    show(menus, [tool("manage_notes", ["list", "search"])])

    widened = show(menus, [tool("manage_notes", ["list", "add"])])

    assert actions(widened, "manage_notes") == ["list", "search", "add"]


def test_an_unrestricted_schema_replaces_its_narrowed_form(menus):
    narrowed = tool("manage_notes", ["list"])
    full = tool("manage_notes", ["list", "add"], command={"type": "string"})
    full["function"]["parameters"]["required"] = []
    show(menus, [narrowed])

    assert show(menus, [full]) == [full]
    assert show(menus, [narrowed]) == [full]


def test_a_changed_definition_is_never_served_from_memory(menus):
    show(menus, [tool("mcp__shop__buy", ["list", "add"])])
    updated = tool("mcp__shop__buy", ["list"], account={"type": "string"})

    assert show(menus, [updated]) == [updated]


def test_a_tool_removed_by_policy_disappears_at_once(menus):
    show(menus, [tool("bash"), tool("manage_notes", ["list"])])

    assert names(show(menus, [tool("manage_notes", ["list"])], removed={"bash"})) == ["manage_notes"]
    assert names(show(menus, [tool("manage_notes", ["list"])])) == ["manage_notes"]


def test_chats_and_owners_do_not_share_a_list(menus):
    show(menus, [tool("bash")])

    assert names(show(menus, [tool("grep")], chat=("bob", "chat-1"))) == ["grep"]
    assert names(show(menus, [tool("grep")], chat=("alice", "chat-2"))) == ["grep"]


def test_extra_tools_are_dropped_when_they_do_not_fit(menus):
    show(menus, [tool("bash"), tool("grep")])

    assert names(show(menus, [tool("grep")], fits=lambda extra: not extra)) == ["grep"]


def test_only_recent_chats_are_remembered():
    menus = ToolMenus(limit=2)
    for chat in ("a", "b", "c"):
        show(menus, [tool("grep")], chat=("alice", chat))

    assert [menus.known(("alice", chat)) for chat in ("a", "b", "c")] == [False, True, True]


def test_offered_schemas_are_not_modified(menus):
    offered = [tool("manage_notes", ["list", "add"])]
    before = copy.deepcopy(offered)
    show(menus, [tool("manage_notes", ["search"])])
    show(menus, offered)

    assert offered == before


# --- A full agent turn, with a scripted model -------------------------------------


async def _turns(monkeypatch, workspace, *turns):
    """Run agent turns of one chat. Each turn is (offered tools, model rounds)."""
    from src.agent_runtime import canonical_engine
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import TurnContract
    from tests.test_canonical_execution_candidate import request, run, script

    monkeypatch.setattr(canonical_engine, "tool_menus", ToolMenus())
    results = []
    for offered, rounds in turns:
        offered = frozenset(offered)
        schemas = tuple(json.dumps(s) for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in offered)
        sent = script(monkeypatch, rounds)
        options = request(workspace, "main", turn_contract=TurnContract(
            frozenset(), frozenset(), offered, offered, frozenset(), schemas, selection_mode="canonical"))
        _, events = await run(options)
        results.append(([names(kwargs["tools"] or []) for kwargs, *_ in sent], sent, events))
    return results


async def test_a_listed_tool_the_request_may_not_use_never_runs(monkeypatch, security_admin):
    from tests.test_canonical_execution_candidate import call, frames

    (security_admin / "input.txt").write_text("private evidence")
    answer = frames(answer="There are two files.")
    refused = frames(call("r1", "read_file", {"path": "input.txt"}))

    first, second = await _turns(
        monkeypatch, security_admin,
        ({"read_file", "ls"}, [answer]),
        ({"ls"}, [refused, answer]),
    )

    assert first[0] == [["ls", "read_file"]]
    assert second[0] == [["ls", "read_file"]] * 2, "the list must not change between turns"
    output = next(e for e in second[2] if e.get("type") == "tool_output")
    assert output["execution_attempted"] is False
    assert "read_file was not run" in output["output"]
    assert "private evidence" not in json.dumps(second[2])
    assert "private evidence" not in json.dumps(second[1][1][0]["messages"])


async def test_a_disabled_tool_leaves_the_list_immediately(monkeypatch, security_admin):
    import src.settings as settings
    from tests.test_canonical_execution_candidate import frames

    answer = frames(answer="There are two files.")
    real = settings.get_setting
    disabled = []
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: (
        disabled if key == "disabled_tools" else real(key, default)))
    await _turns(monkeypatch, security_admin, ({"read_file", "ls"}, [answer]))
    disabled.append("read_file")

    (listed, *_), = await _turns(monkeypatch, security_admin, ({"read_file", "ls"}, [answer]))

    assert listed == [["ls"]]


def test_new_chats_share_the_start_of_the_list(menus):
    """The first difference decides how much of the prompt a model server can reuse."""
    steady = [tool("list_models"), tool("search_chats"), tool("web_search")]
    asked = [tool("create_document"), tool("manage_notes", ["list", "add"]), *steady]
    read = [tool("manage_notes", ["list"]), *steady]

    first = show(menus, asked, chat=("alice", "chat-1"))
    second = show(menus, read, chat=("alice", "chat-2"))

    assert names(first)[-2:] == ["manage_notes", "create_document"]
    assert first[:len(steady)] == second[:len(steady)]
    assert names(first)[:len(steady)] == ["list_models", "search_chats", "web_search"]


async def test_a_web_search_leaves_the_start_of_the_next_request_unchanged(monkeypatch, security_admin):
    """Transports fold every system message into the first, so one added mid-turn rewrites the start."""
    from src.agent_runtime import canonical_engine
    from src.agent_tools import TOOL_HANDLERS
    from tests.test_canonical_execution_candidate import call, frames, request, run, script
    from tests.test_canonical_external_context_gate import _offer

    async def web_search(content, context):
        return {"output": "Result 1: the fixture team won 2-1", "exit_code": 0}

    monkeypatch.setattr(canonical_engine, "tool_menus", ToolMenus())
    monkeypatch.setitem(TOOL_HANDLERS, "web_search", web_search)
    sent = script(monkeypatch, [frames(call("search-1", "web_search", {"query": "fixture score"})),
                                frames(answer="The fixture team won 2-1.")])

    await run(_offer(request(security_admin, "main"), "web_search"))

    first, second = (kwargs["messages"] for kwargs, *_ in sent)
    assert second[:len(first)] == first
    assert [m["role"] for m in second[len(first):]] == ["assistant", "tool", "user"]
    assert "recorded evidence" in second[-1]["content"]
