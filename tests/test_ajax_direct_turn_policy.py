"""Ordinary Ajax conversation should not dispatch the full tool inventory."""

import pytest

import routes.chat_helpers as chat_helpers
import routes.chat_routes as chat_routes
from tests.helpers.authority_fixtures import route_ingress  # noqa: F401
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

pytestmark = pytest.mark.usefixtures("route_ingress")


@pytest.fixture(autouse=True)
def no_configured_router(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "")


async def run_turn(monkeypatch, message, *, model="Ajax", history=(), incognito=False, attachments=()):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, session_model=model,
        session_history=list(history), capture_context=True, attachment_meta=attachments,
    )
    request = _RouteRequest("agent")
    request._form.update(message=message, compare_mode="false", incognito=str(incognito).lower())
    monkeypatch.setattr(chat_routes, "coerce_message_and_session", lambda *a, **kw: (message, "session-1"))
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    return captured


@pytest.mark.parametrize("message", [
    "What is 2 + 3 + 4?",
    "Calculate -2.5 multiplied by 3--4.25.",
    "Explain how photosynthesis works.",
    "Explain why the Moon has phases.",
    "Explain how rainbows form in eight sentences.",
    "The ticket is CYAN-18. Reply only OK.",
    "Explain why the Moon has phases in four short sentences.",
    "What is 18 plus 7? Reply with just the number.",
])
async def test_ajax_direct_turn_blocks_tool_dispatch(monkeypatch, message):
    captured = await run_turn(monkeypatch, message)
    assert captured["tool_policy"].block_all_tool_calls
    assert not captured["contract"].offered


async def test_ajax_recall_keeps_incognito_history_without_tools(monkeypatch):
    monkeypatch.setattr(chat_helpers, "_INCOGNITO_CONTEXTS", {})
    chat_helpers._append_incognito_message("session-1", "user", "The ticket is CYAN-18. Reply only OK.")
    chat_helpers._append_incognito_message("session-1", "assistant", "OK")
    captured = await run_turn(monkeypatch, "Repeat the ticket.", incognito=True)
    assert [m["content"] for m in captured["agent_history"]] == [
        "The ticket is CYAN-18. Reply only OK.", "OK",
    ]
    assert captured["tool_policy"].block_all_tool_calls
    assert not captured["contract"].offered
    assert not captured.get("added_messages")


@pytest.mark.parametrize("message", [
    "Read the file report.txt and summarize it.",
    "Search the web for the latest lunar mission news.",
    "Open https://example.org and summarize the page.",
    "Find my private notes about the project and summarize them.",
    "Explain why inflation is high.",
    "Explain why the Moon has phases citing NASA.",
    "Explain why production went down in two sentences.",
    "Explain how my notes are organized in two sentences.",
    "Explain why the stock market fell today.",
    "Explain why the build fails.",
    "Explain why the app crashes.",
    "Explain why inflation rises.",
    "Repeat the ticket.",
    "0" * 198 + "+?",
    "0+" * 99 + "0x",
    "What is 25?",
])
async def test_ajax_tool_or_ambiguous_requests_keep_tool_policy(monkeypatch, message):
    captured = await run_turn(monkeypatch, message)
    assert not captured["tool_policy"].block_all_tool_calls


async def test_non_ajax_direct_turn_keeps_tool_policy(monkeypatch):
    captured = await run_turn(monkeypatch, "What is 18 plus 7? Reply with just the number.", model="other-model")
    assert not captured["tool_policy"].block_all_tool_calls


async def test_configured_ajax_router_keeps_the_tool_decision(monkeypatch):
    from src import spec_router

    monkeypatch.setattr(spec_router, "enabled", lambda: True)
    captured = await run_turn(monkeypatch, "What is 18 plus 7?")
    assert not captured["tool_policy"].block_all_tool_calls


async def test_recall_requires_a_matching_prior_user_fact(monkeypatch):
    history = [
        {"role": "user", "content": "The color is orange."},
        {"role": "assistant", "content": "The ticket is CYAN-18."},
    ]
    captured = await run_turn(monkeypatch, "Repeat the ticket.", history=history)
    assert not captured["tool_policy"].block_all_tool_calls


async def test_full_schema_mode_keeps_tools(monkeypatch):
    monkeypatch.setattr(chat_routes, "_configured_model_tool_surface", lambda *args: "full")
    captured = await run_turn(monkeypatch, "Explain how rainbows form.")
    assert not captured["tool_policy"].block_all_tool_calls


async def test_explanation_with_attachment_keeps_tools(monkeypatch):
    captured = await run_turn(
        monkeypatch, "Explain how rainbows form.", attachments=[{"name": "article.pdf", "mime": "application/pdf"}],
    )
    assert not captured["tool_policy"].block_all_tool_calls


async def test_repeat_operation_after_status_update_keeps_tools(monkeypatch):
    history = [
        {"role": "user", "content": "The backup is complete."},
        {"role": "assistant", "content": "OK"},
    ]
    captured = await run_turn(monkeypatch, "Repeat the backup.", history=history)
    assert not captured["tool_policy"].block_all_tool_calls


async def test_recall_of_ticket_in_text_block_without_acknowledgment_instruction(monkeypatch):
    history = [
        {"role": "user", "content": [{"type": "text", "text": "The ticket is BLUE-73."}]},
        {"role": "assistant", "content": "Got it."},
    ]
    captured = await run_turn(monkeypatch, "Repeat the ticket.", history=history)
    assert captured["tool_policy"].block_all_tool_calls


@pytest.mark.parametrize(("prompt", "expected"), [
    ("Calculate -2.5 multiplied by 3--4.25.", "Calculate -2.5 * 3 + 4.25."),
    ("8 DIVIDED BY 2--1", "8 / 2 + 1"),
    ("5--2--1", "5 + 2 + 1"),
    ("5--2 minus -3", "5 + 2 + 3"),
    ("3 - -4", "3 + 4"),
    ("3 --4", "3 + 4"),
    ("5-2", "5-2"),
    ("git log --oneline", "git log --oneline"),
    ("Explain 3--4", "Explain 3--4"),
    ("3---4", "3---4"),
])
def test_clarify_arithmetic_signs(prompt, expected):
    from src.turn_contract import clarify_arithmetic_signs

    assert clarify_arithmetic_signs(prompt) == expected


@pytest.mark.parametrize(("model", "prompt", "expected"), [
    ("Ajax", "Calculate 3--4.", "Calculate 3 + 4."),
    ("Ajax", "Repeat the ticket.", "Repeat the ticket."),
    ("other-model", "Calculate 3--4.", "Calculate 3--4."),
])
async def test_direct_prompt_clarification_is_provider_only(monkeypatch, model, prompt, expected):
    from contextlib import asynccontextmanager

    from src import clean_agent_preview
    from src.tool_policy import ToolPolicy
    from src.turn_contract import resolve_full_inventory_contract

    sent = {}

    class Captured(Exception):
        pass

    @asynccontextmanager
    async def capture(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        sent.update(request)
        raise Captured()
        yield  # pragma: no cover

    monkeypatch.setattr(clean_agent_preview, "preview_model_response", capture)
    policy = ToolPolicy(block_all_tool_calls=True)
    messages = [{"role": "user", "content": prompt}]
    stream = clean_agent_preview.stream_preview(
        endpoint_url="http://test", model=model, messages=messages, headers={},
        turn_contract=resolve_full_inventory_contract(schemas=[], policy=policy),
        session_id="direct-test", owner="alice", disabled_tools=set(), tool_policy=policy,
    )
    try:
        async for _ in stream:
            pass
    except Captured:
        pass
    assert sent["messages"][-1]["content"] == expected
    assert messages[-1]["content"] == prompt


@pytest.mark.parametrize("include_request", [False, True])
async def test_ajax_repeats_identifier_verbatim_without_sampling(monkeypatch, include_request):
    import json
    from types import SimpleNamespace

    from src import clean_agent_preview
    from src.tool_policy import ToolPolicy
    from src.turn_contract import recalled_fact_value, resolve_full_inventory_contract

    def unexpected_provider(*args, **kwargs):
        pytest.fail("literal recall must not regenerate the identifier")

    monkeypatch.setattr(clean_agent_preview, "preview_model_response", unexpected_provider)
    prior = {"role": "user", "content": "The ticket is NaVy-052. Reply only OK."}
    request = {"role": "user", "content": "Repeat the ticket."}
    history = [prior, {"role": "assistant", "content": "OK"}]
    if include_request:
        history.append(request)
    policy = ToolPolicy(block_all_tool_calls=True)
    stream = clean_agent_preview.stream_preview(
        endpoint_url="http://test", model="Ajax", messages=[request], headers={},
        turn_contract=resolve_full_inventory_contract(schemas=[], policy=policy),
        session_id="direct-test", owner="alice", disabled_tools=set(), tool_policy=policy,
        history_session=SimpleNamespace(history=history),
    )
    events = [json.loads(chunk[6:]) async for chunk in stream if chunk.startswith("data: {")]
    assert [event["delta"] for event in events if "delta" in event] == ["NaVy-052"]
    assert [event["data"]["agent_rounds"] for event in events if event.get("type") == "metrics"] == [0]
    prior["metadata"] = {"trusted": False}
    assert recalled_fact_value(request["content"], history) is None


def test_arithmetic_request_stays_linear_on_long_zero_runs():
    from src.turn_contract import _is_arithmetic_request, clarify_arithmetic_signs

    long_zeros = "0" * 5000
    assert _is_arithmetic_request(long_zeros + "+?") is False
    assert _is_arithmetic_request("0+" * 2500 + "0x") is False
    assert clarify_arithmetic_signs(long_zeros + "--1") == long_zeros + "--1"


def test_recalled_fact_value_rejects_non_dict_metadata_and_agent_injected():
    from src.turn_contract import recalled_fact_value

    assistant = {"role": "assistant", "content": "OK"}
    assert recalled_fact_value(
        "Repeat the ticket.",
        [{"role": "user", "content": "The ticket is NaVy-052. Reply only OK.", "metadata": "non-dict"}, assistant],
    ) is None
    assert recalled_fact_value(
        "Repeat the ticket.",
        [{"role": "user", "content": "The ticket is NaVy-052. Reply only OK.", "_agent_injected": True}, assistant],
    ) is None


@pytest.mark.parametrize("bad_metadata", [
    {"trusted": False},
    {"tool_gate_untrusted": True},
])
async def test_ajax_untrusted_prior_turn_never_triggers_verbatim_recall(monkeypatch, bad_metadata):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from src import clean_agent_preview
    from src.tool_policy import ToolPolicy
    from src.turn_contract import resolve_full_inventory_contract

    called = []

    class Captured(Exception):
        pass

    @asynccontextmanager
    async def capture(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        called.append(request)
        raise Captured()
        yield  # pragma: no cover

    monkeypatch.setattr(clean_agent_preview, "preview_model_response", capture)
    prior = {"role": "user", "content": "The ticket is NaVy-052. Reply only OK.", "metadata": bad_metadata}
    request = {"role": "user", "content": "Repeat the ticket."}
    history = [prior, {"role": "assistant", "content": "OK"}]
    policy = ToolPolicy(block_all_tool_calls=True)
    stream = clean_agent_preview.stream_preview(
        endpoint_url="http://test", model="Ajax", messages=[request], headers={},
        turn_contract=resolve_full_inventory_contract(schemas=[], policy=policy),
        session_id="direct-test", owner="alice", disabled_tools=set(), tool_policy=policy,
        history_session=SimpleNamespace(history=history),
    )
    try:
        async for _ in stream:
            pass
    except Captured:
        pass
    assert len(called) == 1
