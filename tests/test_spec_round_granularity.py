"""Per-step tool routing and the lifted search caps are opt-in and fail open."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from src import ajax_loop, spec_router
from src import clean_agent_preview as preview
from src.ajax_model import round_granularity
from src.turn_contract import bind_turn_contract


def _menu(*names):
    return [{"type": "function", "function": {"name": n, "parameters": {}}} for n in names]


MENU = _menu("web_search", "manage_notes", "manage_tasks", "read_email", "send_email")
HISTORY = [
    {"role": "user", "content": "find the release date"},
    {"role": "tool", "content": "page text"},
]


def _run(monkeypatch, *, contract=None, artifacts=(), route=None, menu=MENU, surface="spec"):
    seen = []

    async def default_route(query, schemas, disabled, messages, return_decision):
        seen.append(query)
        spec_router._LAST_DECISION.set({"ranked": [("manage_notes", 0.6), ("manage_tasks", 0.2), ("read_email", 0.1)]})
        return {"manage_notes"}, True

    monkeypatch.setattr(spec_router, "spec_route_tools_async", route or default_route)
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *a, **k: surface)
    out = asyncio.run(preview.spec_router_narrow_round(menu, HISTORY, contract, artifacts, "u", "m", None, {}))
    return [s["function"]["name"] for s in out], seen


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_SPEC_GRANULARITY", raising=False)
    names, seen = _run(monkeypatch)
    assert len(names) == len(MENU) and not seen
    assert not round_granularity()


def test_keeps_top_picks_core_and_required_tools(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setenv("ODYSSEUS_SPEC_TOPK", "2")
    names, seen = _run(monkeypatch, contract=SimpleNamespace(required={"send_email"}, required_read_operation=None))
    assert names == ["web_search", "manage_notes", "manage_tasks", "read_email", "send_email"]
    assert "find the release date" in seen[0] and "Latest tool result:\npage text" in seen[0]


def test_a_chat_keeps_its_menu_until_a_new_tool_is_wanted(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setenv("ODYSSEUS_SPEC_TOPK", "1")
    monkeypatch.setattr(preview, "_STEADY_MENUS", preview.OrderedDict())
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *a, **k: "spec")

    def step(ranked, chat="chat", menu=MENU, decided=True):
        async def route(*args, **kwargs):
            spec_router._LAST_DECISION.set({"ranked": ranked})
            return ({ranked[0][0]} if decided else set()), decided

        monkeypatch.setattr(spec_router, "spec_route_tools_async", route)
        out = asyncio.run(preview.spec_router_narrow_round(menu, HISTORY, None, (), "u", "m", "me", {}, session_id=chat))
        return [s["function"]["name"] for s in out]

    first = step([("manage_notes", 0.9)])
    assert first == ["web_search", "manage_notes"]
    assert step([("web_search", 0.9)]) == first
    assert step([("web_search", 0.1)], decided=False) == first
    grown = step([("send_email", 0.9)])
    assert grown == ["web_search", "manage_notes", "read_email", "send_email"]
    assert step([("manage_notes", 0.9)]) == grown
    # New tools go to the end, so the prompt before it stays reusable.
    assert step([("read_email", 0.9)]) == grown
    # A tool switched off for this turn is never brought back from the kept menu.
    assert "send_email" not in step([("manage_notes", 0.9)], menu=MENU[:-1])
    assert step([("manage_tasks", 0.9)], chat="other") == ["web_search", "manage_tasks"]


@pytest.mark.parametrize("chat", ["mail", None])
@pytest.mark.parametrize("finder", ["mcp__email__list_emails", "mcp__email__search_emails"])
def test_finding_emails_comes_with_reading_them(monkeypatch, chat, finder):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setenv("ODYSSEUS_SPEC_TOPK", "1")
    monkeypatch.setattr(preview, "_STEADY_MENUS", preview.OrderedDict())
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *a, **k: "spec")
    readers = ["mcp__email__read_email", "mcp__email__download_attachment"]
    menu = _menu("web_search", "manage_notes", finder, *readers, "send_email")

    def step(pick):
        async def route(*args, **kwargs):
            spec_router._LAST_DECISION.set({"ranked": [(pick, 0.9)]})
            return {pick}, True

        monkeypatch.setattr(spec_router, "spec_route_tools_async", route)
        out = asyncio.run(preview.spec_router_narrow_round(menu, HISTORY, None, (), "u", "m", "me", {}, session_id=chat))
        return [s["function"]["name"] for s in out]

    assert step("manage_notes") == ["web_search", "manage_notes"]
    assert set(readers) <= set(step(finder))


def test_the_tool_picked_when_the_message_arrived_stays_on_the_menu(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setattr(preview, "_STEADY_MENUS", preview.OrderedDict({("me", "chat"): ("web_search",)}))
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *a, **k: "spec")

    async def other_pick(*args, **kwargs):
        spec_router._LAST_DECISION.set({"ranked": [("manage_tasks", 0.8)]})
        return {"manage_tasks"}, True

    monkeypatch.setattr(spec_router, "spec_route_tools_async", other_pick)

    def menu_after(message):
        async def turn():
            spec_router._LAST_DECISION.set({"message": message, "tools": ["manage_notes"]})
            return await preview.spec_router_narrow_round(
                MENU, HISTORY, None, (), "u", "m", "me", {}, session_id="chat")
        return [s["function"]["name"] for s in asyncio.run(turn())]

    assert "manage_notes" not in menu_after("an earlier message")
    assert "manage_notes" in menu_after("find the release date")


def test_a_new_message_is_routed_without_the_previous_tool_result(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setitem(globals(), "HISTORY", [
        *HISTORY, {"role": "assistant", "content": "It is out."}, {"role": "user", "content": "list my documents"}])
    _names, seen = _run(monkeypatch)
    assert seen == ["list my documents"]
    # A message the app adds during a turn keeps the result it is about.
    monkeypatch.setitem(globals(), "HISTORY", [HISTORY[0], {"role": "tool", "content": "page text"},
                                               {"role": "user", "_harness_control": True, "content": "go on"}])
    _names, seen = _run(monkeypatch)
    assert "page text" in seen[0]


def test_an_open_document_does_not_hide_the_request_from_the_router(monkeypatch):
    from src.prompt_security import untrusted_context_message
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setitem(globals(), "HISTORY", [
        {"role": "user", "content": "list my documents"}, untrusted_context_message("open document", "beach list")])
    _names, seen = _run(monkeypatch)
    assert seen == ["list my documents"]


def test_other_models_and_router_errors_keep_the_full_menu(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")

    async def broken(*args, **kwargs):
        raise RuntimeError("router down")

    async def undecided(*args, **kwargs):
        return set(), False

    assert len(_run(monkeypatch, surface="compact")[0]) == len(MENU)
    assert len(_run(monkeypatch, route=broken)[0]) == len(MENU)
    assert len(_run(monkeypatch, route=undecided)[0]) == len(MENU)


@pytest.mark.parametrize("value, enabled", [(None, False), ("0", False), ("1", True)])
def test_full_research_switch(monkeypatch, value, enabled):
    if value is None:
        monkeypatch.delenv("ODYSSEUS_FULL_RESEARCH", raising=False)
    else:
        monkeypatch.setenv("ODYSSEUS_FULL_RESEARCH", value)
    assert preview.full_research_enabled() is enabled
    prior = [preview.normalized_search_intent("alpha beta gamma delta epsilon")]
    assert preview.repeated_search_refinement("alpha beta gamma delta epsilon", prior, enabled)
    # A near-duplicate query is a new search only in full research.
    assert preview.repeated_search_refinement("alpha beta gamma delta epsilon zeta", prior, enabled) is not enabled


@pytest.mark.parametrize("model, ajax", [
    ("Ajax", True), ("org/Ajax-GGUF", True), ("/models/ajax-base-4bit/", True), ("Ajax:latest", True),
    ("majax", False), ("org/ajax/other", False), ("other", False), (None, False),
])
def test_ajax_gets_both_by_default_and_settings_win(monkeypatch, model, ajax):
    monkeypatch.delenv("ODYSSEUS_SPEC_GRANULARITY", raising=False)
    monkeypatch.delenv("ODYSSEUS_FULL_RESEARCH", raising=False)
    assert round_granularity(model) is ajax
    assert preview.full_research_enabled(model) is ajax
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "episode")
    monkeypatch.setenv("ODYSSEUS_FULL_RESEARCH", "0")
    assert not round_granularity(model) and not preview.full_research_enabled(model)


@pytest.mark.parametrize("routed_as, keeps_full_menu", [("spec-router", True), ("spec-policy-denied", False)])
def test_blocked_picks_still_end_the_turn(monkeypatch, routed_as, keeps_full_menu):
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    full, routed = SimpleNamespace(), SimpleNamespace(routing_experiment=routed_as)
    with bind_turn_contract(None):
        assert ajax_loop._spec_round_contract(full, routed, "Ajax") is (full if keeps_full_menu else routed)
        monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "episode")
        assert ajax_loop._spec_round_contract(full, routed, "Ajax") is routed


@pytest.mark.parametrize("question, p_known, outcome", [
    ("Who wrote Hamlet?", 0.9, "spec-web-off"),
    ("Did the Lakers win yesterday?", 0.1, "spec-policy-denied"),
    ("Who is the pope?", 0.9, "spec-policy-denied"),  # sure, but the model's answer may be years old
    ("Who wrote Hamlet?", None, "spec-policy-denied"),  # the router does not answer the second question
    ("What is the weather in Berlin tomorrow?", 0.9, "spec-policy-denied"),  # a recognized web request
])
def test_web_search_off_still_answers_plain_questions(monkeypatch, question, p_known, outcome):
    from src.tool_policy import ToolPolicy
    from src.turn_contract import requested_capabilities, resolve_turn_contract

    async def post(client, url, json=None, headers=None, timeout=None):
        if "memory" in json["questions"]:
            if p_known is None:
                raise httpx.ConnectError("down")
            assert json["state"]["conversation"] == []  # the skill list is not part of the chat
            answers = {"memory": {"probabilities": {"person": 0.0, "news": 1 - p_known, "known": p_known}}}
        else:
            menu = json["questions"]["tool"]["criteria"]
            web = next(key for key, line in menu.items() if line.startswith("web_search("))
            answers = {"tool": {"choice": web, "probabilities": {web: 0.9}}}
        return httpx.Response(200, json={"answers": answers}, request=httpx.Request("POST", url))

    monkeypatch.setenv("ODYSSEUS_SPEC_MODE", "strict")
    monkeypatch.setenv("ODYSSEUS_SPEC_GRANULARITY", "round")
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router.invalid")
    monkeypatch.setattr(spec_router, "_slow_answers", 0)
    monkeypatch.setattr(spec_router, "_paused_until", 0.0)
    monkeypatch.setattr(spec_router.httpx.AsyncClient, "post", post)
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw", lambda *args, **kwargs: "spec")
    policy = ToolPolicy(disabled_tools=frozenset({"web_search", "web_fetch"}))
    contract = resolve_turn_contract(
        capabilities=requested_capabilities(question, []) or {"unknown"}, schemas=MENU, policy=policy,
        selected_tools={"manage_notes"})
    with bind_turn_contract(None):
        routed = asyncio.run(ajax_loop._spec_router_contract_async(
            contract, [{"role": "user", "content": "Available skills: ...", "metadata": {"trusted": False}},
                       {"role": "user", "content": question}], set(policy.disabled_tools),
            "http://model.invalid", "Ajax", "owner", None, tool_policy=policy))
    assert routed.routing_experiment == outcome
    assert not routed.offered  # no other tool stands in for the search
    assert bool(routed.unavailable) is (outcome == "spec-policy-denied")


@pytest.mark.parametrize("given, expected", [
    ("2027-01-14T15:00", {"date": "2027-01-14", "time": "15:00"}),
    ("2027-01-14 9:05", {"date": "2027-01-14", "time": "09:05"}),
    ("2027-01-14", {"date": "2027-01-14"}),
    ("next week", "next week"),
    ({"date": "2027-01-14"}, {"date": "2027-01-14"}),
])
def test_a_calendar_time_written_as_one_text_is_split(given, expected):
    args = {"action": "create_event", "local_start": given}
    preview.split_local_times("manage_calendar", args)
    assert args["local_start"] == expected


@pytest.mark.parametrize("message, asks", [
    ("Run: echo hello | rev", True),
    ("Please run this command: `ls -la`", True),
    ("can you execute the following python code: print(1)", True),
    ("Run 'sleep 5; echo done' as a background job", True),
    ("Run me through the plan", False),
    ("How do I run a script?", False),
    ("Write a poem about a long run: make it short", False),
])
def test_which_messages_ask_to_run_something(message, asks):
    assert bool(preview._RUN_REQUEST.search(message)) is asks


def test_an_open_document_is_not_read_as_the_users_request():
    from src.prompt_security import untrusted_context_message
    document = untrusted_context_message("active document", "Packing list: sunscreen, towel. Set out early.")
    assert preview.requests_mutation(document["content"])
    assert preview.latest_user_request([{"role": "user", "content": "List my documents"}, document]) == "List my documents"
    assert preview.latest_user_request([document]) == ""


def test_ajax_is_told_the_date_where_the_user_is(monkeypatch):
    import time
    from datetime import datetime, timezone

    from src.user_time import clear_user_time_context, set_user_timezone
    late_evening_utc = datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc)
    clear_user_time_context()
    try:
        if hasattr(time, "tzset"):
            for zone, today in (("UTC", "Thursday 2026-12-31"), ("Asia/Tokyo", "Friday 2027-01-01")):
                monkeypatch.setenv("TZ", zone)
                time.tzset()
                assert preview.today_line(late_evening_utc).startswith(f"Today is {today} ")
        set_user_timezone("Asia/Tokyo", 540)
        line = preview.today_line(late_evening_utc)
        assert line.startswith("Today is Friday 2027-01-01 for the user (time zone Asia/Tokyo). ")
        # Ajax took a day that only stood in the list for the wrong one.
        assert "Tomorrow is Saturday 2027-01-02. The day after tomorrow is Sunday 2027-01-03. After that: Monday 2027-01-04, " in line
        assert line.endswith("Friday 2027-01-08.")
    finally:
        clear_user_time_context()
        monkeypatch.undo()
        if hasattr(time, "tzset"):
            time.tzset()
