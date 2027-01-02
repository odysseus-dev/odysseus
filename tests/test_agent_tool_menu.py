"""The tool list stays the same between turns, and listing a tool never permits it."""

import copy
import json

import pytest

from src.agent_runtime.tool_menu import ToolMenus, asked_tools, fitting, used_tools
from src.generation_budget import estimate_tool_schema_tokens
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


# --- A model with a small context -------------------------------------------------


def long_tool(name, words=40):
    return tool(name, text={"type": "string", "description": "word " * words})


def cost(*schemas):
    return sum(estimate_tool_schema_tokens([schema]) for schema in schemas)


def test_a_list_that_fits_is_left_alone():
    menu = [tool("a"), tool("b")]

    assert fitting(menu, cost(*menu)) is menu


def test_a_small_context_gets_the_wanted_tools_first():
    menu = [long_tool("list_emails"), long_tool("wanted"), long_tool("used"), long_tool("manage_calendar", 80),
            tool("a"), long_tool("b")]
    email, wanted, used, calendar, short, _ = menu

    def listed(*room):
        return names(fitting(menu, cost(*room), {"wanted": 1}, {"used": 1}))

    assert listed(wanted) == ["wanted"]
    assert listed(wanted, used) == ["wanted", "used"]
    assert listed(wanted, used, calendar) == ["wanted", "used", "manage_calendar"]
    assert listed(wanted, used, calendar, email) == ["list_emails", "wanted", "used", "manage_calendar"]
    assert listed(wanted, used, calendar, email, short) == ["list_emails", "wanted", "used", "manage_calendar", "a"]
    # A tool that is too long leaves its room to the others.
    assert listed(short) == ["a"]
    assert names(fitting(menu, cost(wanted), {"wanted": 1, "used": 2})) == ["used"]


@pytest.mark.parametrize("text, first", [
    ("Block this sender", "block_sender"),
    ("Draft an email to my landlord", "draft_email"),
    ("Reply to Anna's email that I am coming", "reply_to_email"),
    ("Which models are downloaded?", "list_downloads"),
    ("Delete that note again", "manage_notes"),
])
def test_the_message_points_to_its_tools(text, first):
    menu = [tool(name) for name in ("list_emails", "read_email", "send_email", "reply_to_email", "draft_email",
                                    "block_sender", "list_downloads", "list_sessions", "manage_notes", "grep")]
    asked = asked_tools(menu, text)

    assert max(asked, key=asked.get) == first
    assert asked["grep"] == 0


def test_every_email_tool_belongs_to_a_message_about_email():
    asked = asked_tools([tool(name) for name in ("send_email", "draft_email", "archive_email", "manage_notes")],
                        "Do I have unread emails?")

    assert not asked.pop("manage_notes")
    assert min(asked.values()) >= 1


def test_earlier_turns_say_which_tools_were_used():
    call = {"id": "1", "type": "function", "function": {"name": "manage_notes", "arguments": "{}"}}
    saved = {"tool_events": [{"tool": "manage_calendar"}, {"tool": "mcp__email__list_emails"}]}

    assert used_tools([
        {"role": "user", "content": "What is new?"},
        {"role": "assistant", "content": "One event and two emails.", "metadata": saved},
        {"role": "assistant", "content": None, "tool_calls": [call], "metadata": None},
    ]).keys() == {"manage_calendar", "list_emails", "manage_notes"}


def test_a_short_list_only_changes_when_another_tool_is_needed(menus):
    offered = [long_tool(name) for name in "abcdefgh"]
    room = cost(*offered[:3])

    first = show(menus, offered, room=room, wanted=[{"e": 1}])
    followed_up = show(menus, offered, room=room, wanted=[{}])
    other = show(menus, offered, room=room, wanted=[{"h": 1}])

    assert names(first) == ["a", "b", "e"]
    assert followed_up == first
    assert names(other) == ["a", "b", "h"]
    assert names(show(menus, offered)) == list("abcdefgh")


@pytest.mark.parametrize("context, max_tokens, shortened", [
    (2048, 0, True),
    (8192, 8192, False),  # An answer limit as large as the context must not cost the whole history.
    (131072, 0, False),
])
async def test_the_request_fits_into_the_context(monkeypatch, security_admin, context, max_tokens, shortened):
    """Tool definitions count too, so a long chat used to end in "exceeds the available context size"."""
    from src.agent_runtime import canonical_engine
    from src.model_context import estimate_tokens
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import TurnContract
    from tests.test_canonical_execution_candidate import call, frames, request, run, script

    monkeypatch.setattr(canonical_engine, "tool_menus", ToolMenus())
    (security_admin / "input.txt").write_text("evidence")
    offered = frozenset(names(FUNCTION_TOOL_SCHEMAS))
    options = request(security_admin, "main", context_length=context, max_tokens=max_tokens, turn_contract=TurnContract(
        frozenset(), frozenset(), offered, offered, frozenset(), tuple(map(json.dumps, FUNCTION_TOOL_SCHEMAS)),
        selection_mode="canonical"))
    question = options["messages"][-1]
    earlier = [
        {"role": role, "content": f"turn-{index} " + "blah " * 400}
        for index in range(200)
        for role in ("user", "assistant")
    ]
    options["messages"] = [*earlier, question]
    sent = script(monkeypatch, [frames(call("r1", "read_file", {"path": "input.txt"})), frames(answer="Evidence.")])

    await run(options)

    first, second = (kwargs for kwargs, *_ in sent)
    for request_sent in (first, second):
        size = estimate_tokens(request_sent["messages"]) + estimate_tool_schema_tokens(request_sent["tools"])
        assert size < context
        contents = [message["content"] for message in request_sent["messages"]]
        assert question["content"] in contents
        assert (earlier[-1]["content"] in contents) is not shortened
    assert any("evidence" in str(message.get("content") or "") for message in second["messages"])
    assert first["tools"] == second["tools"]
    assert "read_file" in names(first["tools"])
    assert ("extract_text" not in names(first["tools"])) is shortened


async def test_a_tool_that_is_not_listed_may_still_run(monkeypatch, security_admin):
    """Leaving a tool out saves room. It is no decision about what the request may do."""
    from tests.test_canonical_execution_candidate import call, frames, request
    from tests import test_canonical_execution_candidate as candidate

    (security_admin / "input.txt").write_text("evidence")
    monkeypatch.setattr(candidate, "request", lambda *a, **k: {**request(*a, **k), "context_length": 100})

    (listed, sent, events), = await _turns(monkeypatch, security_admin, (
        {"read_file", "manage_calendar"},
        [frames(call("r1", "read_file", {"path": "input.txt"})), frames(answer="Evidence.")]))

    assert "read_file" not in listed[0]
    assert "manage_calendar" not in listed[0]
    output = next(e for e in events if e.get("type") == "tool_output")
    assert output["tool"] == "read_file"
    assert output["execution_attempted"] is True


def test_prefixed_email_tools_match_asked_used_required_and_fitting():
    prefixed = [
        long_tool("mcp__email__list_emails"),
        long_tool("mcp__email__read_email"),
        long_tool("mcp__email__draft_email"),
        long_tool("mcp__email__send_email"),
        long_tool("create_document"),
        long_tool("edit_document"),
        long_tool("manage_notes"),
    ]
    inbox_asked = asked_tools(prefixed, "Check my inbox")
    assert inbox_asked["mcp__email__list_emails"] >= 1
    assert inbox_asked["mcp__email__read_email"] >= 1
    assert inbox_asked["manage_notes"] == 0

    unread_asked = asked_tools(prefixed, "Do I have unread emails?")
    assert unread_asked["mcp__email__list_emails"] >= 1
    assert unread_asked["mcp__email__draft_email"] >= 1
    assert unread_asked["manage_notes"] == 0

    draft_asked = asked_tools(prefixed, "Draft an email to my landlord")
    assert max(draft_asked, key=draft_asked.get) == "mcp__email__draft_email"
    assert draft_asked["mcp__email__draft_email"] > draft_asked["create_document"]

    kept = names(fitting(
        prefixed,
        cost(prefixed[0], prefixed[1]),
        {"read_email": 1},
        {"list_emails": 1},
    ))
    assert kept == ["mcp__email__list_emails", "mcp__email__read_email"]


def test_asked_tools_handles_camelcase_stems_and_avoids_broad_prefix_false_positives():
    menu = [
        tool("GetUserProfile"),
        tool("manage_process"),
        tool("grant_access"),
        tool("get_status"),
        tool("chat_with_model"),
        tool("mark_email_read"),
        tool("app_api"),
        tool("mcp__custom__widget"),
        tool("set_alias"),
    ]
    profile_asked = asked_tools(menu, "Show my user profile")
    assert profile_asked["GetUserProfile"] > 0

    noise = asked_tools(menu, "Proceed with markdown apply and accept the statue via mcp")
    assert noise["manage_process"] == 0
    assert noise["grant_access"] == 0
    assert noise["get_status"] == 0
    assert noise["chat_with_model"] == 0
    assert noise["mark_email_read"] == 0
    assert noise["app_api"] == 0
    assert noise["mcp__custom__widget"] == 0

    alias_asked = asked_tools(menu, "Add an alias")
    assert alias_asked["set_alias"] > 0


def test_active_used_tools_survive_incidental_keyword_followup(menus):
    from src.agent_runtime.tool_menu import split_asked_tools
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    offered = list(FUNCTION_TOOL_SCHEMAS)
    room = 13312 // 2
    recent_history = [
        {"role": "user", "content": "Inspect src/app.py"},
        {"role": "assistant", "content": "Checked.", "metadata": {"tool_events": [
            {"tool": "bash"}, {"tool": "read_file"}, {"tool": "edit_file"},
        ]}},
        {"role": "user", "content": "Fix the error message in the reply handler"},
    ]

    d1, h1 = split_asked_tools(offered, "Inspect src/app.py")
    show(menus, offered, room=room, wanted=({}, d1, {}, h1, {}))

    d2, h2 = split_asked_tools(offered, "Fix the error message in the reply handler")
    turn2 = show(
        menus,
        offered,
        room=room,
        wanted=({}, d2, used_tools(recent_history, recent_turns=2), h2, used_tools(recent_history)),
    )
    d3, h3 = split_asked_tools(offered, "Yes, continue")
    turn3 = show(
        menus,
        offered,
        room=room,
        wanted=({}, d3, used_tools(recent_history, recent_turns=2), h3, used_tools(recent_history)),
    )

    assert {"bash", "read_file", "edit_file"} <= set(names(turn2))
    assert names(turn3) == names(turn2)


def test_topic_switch_not_starved_when_earlier_used_tools_fill_small_menu(menus):
    from src.agent_runtime.tool_menu import split_asked_tools
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    offered = list(FUNCTION_TOOL_SCHEMAS)
    room = 4096 // 2
    # Fill the chat history with several large tools from earlier turns.
    long_history = [
        {"role": "user", "content": "Check my calendar"},
        {"role": "assistant", "content": "Done.", "metadata": {"tool_events": [{"tool": "manage_calendar"}]}},
        {"role": "user", "content": "Check my notes and tasks"},
        {"role": "assistant", "content": "Done.", "metadata": {"tool_events": [
            {"tool": "manage_notes"}, {"tool": "manage_tasks"}, {"tool": "manage_documents"},
        ]}},
        {"role": "user", "content": "Run a shell check"},
        {"role": "assistant", "content": "Done.", "metadata": {"tool_events": [{"tool": "bash"}]}},
        {"role": "user", "content": "Block this sender"},
    ]

    direct, hinted = split_asked_tools(offered, "Block this sender")
    switched = show(
        menus,
        offered,
        room=room,
        wanted=({}, direct, used_tools(long_history, recent_turns=2), hinted, used_tools(long_history)),
    )
    assert "block_sender" in names(switched)

    # Also verify explicit email topic switches immediately after tool-heavy turns (no filler turn).
    direct_inbox_history = [*long_history[:-1], {"role": "user", "content": "Do I have unread emails?"}]
    d_email, h_email = split_asked_tools(offered, "Do I have unread emails?")
    email_menu = show(
        menus,
        offered,
        room=room,
        wanted=({}, d_email, used_tools(direct_inbox_history, recent_turns=2), h_email, used_tools(direct_inbox_history)),
    )
    assert any(name in {"list_emails", "read_email", "search_emails"} for name in names(email_menu))

    d_inbox, h_inbox = split_asked_tools(offered, "Check my inbox")
    inbox_menu = show(
        menus,
        [s for s in offered if s["function"]["name"] in {"list_emails", "read_email", "search_emails"}],
        room=room,
        wanted=({}, d_inbox, {}, h_inbox, used_tools(direct_inbox_history)),
    )
    assert {"list_emails", "read_email"} <= set(names(inbox_menu))


def test_used_tools_recent_turns_ignores_synthetic_user_carriers():
    history = [
        {"role": "user", "content": "Inspect app.py"},
        {"role": "assistant", "content": "Checked.", "metadata": {"tool_events": [{"tool": "bash"}, {"tool": "edit_file"}]}},
        {"role": "user", "content": "Now explain the bug"},
        {"role": "user", "content": "[prior tool results]", "metadata": {"trusted": False, "source": "prior tool results"}},
        {"role": "user", "content": "[context note]", "_agent_injected": "context"},
        {"role": "assistant", "content": "Here is the explanation."},
        {"role": "user", "content": "Fix the error message in the reply handler"},
    ]

    assert used_tools(history, recent_turns=2).keys() == {"bash", "edit_file"}

    with_trailing_carrier = [
        *history,
        {"role": "user", "content": "[retrieved memory]", "metadata": {"trusted": False, "source": "saved memory: retrieved context"}},
    ]
    assert used_tools(with_trailing_carrier, recent_turns=2).keys() == {"bash", "edit_file"}


def test_used_tools_canonicalizes_prior_calls_and_ignores_malformed_events():
    call = {"id": "1", "type": "function", "function": {"name": "mcp__email__list_emails", "arguments": "{}"}}
    history = [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "assistant", "content": "ok", "metadata": {"tool_events": [None, "bad", {"tool": ""}, {"tool": "bash"}]}},
        {"role": "assistant", "content": "ok", "metadata": "not-a-dict"},
    ]

    assert used_tools(history).keys() == {"list_emails", "bash"}


def test_answer_reserve_clamps_negative_values_and_projection_does_not_double_reserve():
    from src.agent_runtime.canonical_history import nondestructive_context_projection
    from src.generation_budget import answer_reserve
    from src.model_context import estimate_tokens

    assert answer_reserve(8192, -1) == 1024
    assert answer_reserve(8192, -10000) == 1024
    assert answer_reserve(0, 4096) == 0
    assert answer_reserve(-2048, 4096) == 0

    # At context=2048, answer_reserve is 256 (budget=1792). A ~1400-token conversation
    # must survive intact rather than being trimmed by a stacked 512-token default reserve.
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "first " + "word " * 450},
        {"role": "assistant", "content": "reply " + "word " * 450},
        {"role": "user", "content": "follow up question"},
    ]
    total_tokens = estimate_tokens(messages)
    assert 1280 < total_tokens < 1792
    projected = nondestructive_context_projection(messages, context_budget=2048, max_tokens=4096)
    assert len(projected) == len(messages)


async def test_trim_messages_does_not_double_reserve_on_small_context(monkeypatch, security_admin):
    from src.agent_runtime import canonical_engine
    from src.turn_contract import TurnContract
    from tests.test_canonical_execution_candidate import frames, request, run, script

    monkeypatch.setattr(canonical_engine, "tool_menus", ToolMenus())
    tools = [tool("read_file")]
    offered = frozenset({"read_file"})
    options = request(
        security_admin,
        "main",
        context_length=2048,
        max_tokens=4096,
        turn_contract=TurnContract(
            frozenset(), frozenset(), offered, offered, frozenset(),
            tuple(map(json.dumps, tools)), selection_mode="canonical",
        ),
    )
    prior_user = {"role": "user", "content": "keep-marker " + "alpha " * 180}
    prior_assistant = {"role": "assistant", "content": "prior-reply " + "beta " * 180}
    options["messages"] = [prior_user, prior_assistant, options["messages"][-1]]
    sent = script(monkeypatch, [frames(answer="Done.")])

    await run(options)

    from src.model_context import estimate_tokens
    sent_messages = sent[0][0]["messages"]
    sent_contents = [m["content"] for m in sent_messages]
    assert prior_user["content"] in sent_contents
    assert prior_assistant["content"] in sent_contents
    # Confirm the surviving payload sits above the old double-reserved threshold (2048 - 256 - 512 - tools).
    tool_tokens = estimate_tool_schema_tokens(tools)
    assert estimate_tokens(sent_messages) > 2048 - 256 - 512 - tool_tokens
    assert estimate_tokens(sent_messages) + tool_tokens < 2048
