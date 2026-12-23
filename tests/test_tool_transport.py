"""Every model route gets its tools in a form that it can read."""
import json
from types import SimpleNamespace

import pytest

from src import llm_core
from src.agent_runtime import model_tool_surface, tool_transport
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import request, run
from tests.test_hv2_canonical_provider_wire import (  # noqa: F401
    ScriptedClient, WireResponse, _answer_round, _openai_round, _sse, _tool_calls, candidate_and_offline,
)

OPENAI = "https://api.openai.com/v1"
CHATGPT = "https://chatgpt.com/backend-api/codex"
LOCAL = "http://127.0.0.1:18403/v1"
NO_PARSER = json.dumps({"error": {"message": '"auto" tool choice requires --enable-auto-tool-choice '
                                             'and --tool-call-parser to be set'}}).encode()


@pytest.fixture(autouse=True)
def fresh_routes(monkeypatch):
    monkeypatch.setattr(tool_transport, "_rejected_until", {})


def read_call(workspace):
    source = workspace / "input.txt"
    source.write_text("first local evidence")
    return '<tool_call>' + json.dumps({"name": "read_file", "arguments": {"path": str(source)}}) + '</tool_call>'


def text_round(text):
    return [_sse({"choices": [{"delta": {"content": text}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}), "data: [DONE]"]


async def ask(monkeypatch, workspace, responses, **options):
    client = ScriptedClient(responses)
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    settings = request(workspace, "main")
    settings.update({"max_rounds": 3, "messages": [{"role": "user", "content": "Read input.txt in the workspace."}],
                     **options})
    chunks, events = await run(settings, "main")
    return client, chunks, events


def outputs(events):
    return [event["output"] for event in events if event.get("type") == "tool_output"]


def system_prompt(payload):
    return payload["messages"][0]["content"]


async def test_chatgpt_subscription_can_use_tools(monkeypatch, security_admin):
    def reply(text):
        return [_sse({"type": "response.output_text.delta", "delta": text}),
                _sse({"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}})]

    client, chunks, events = await ask(
        monkeypatch, security_admin, [reply(read_call(security_admin)), reply("It holds local evidence.")],
        endpoint_url=CHATGPT, model="gpt-5.6-sol")

    first, second = client.payloads
    assert "tools" not in first and '"name":"read_file"' in first["instructions"]
    assert outputs(events) == ["first local evidence"]
    assert "first local evidence" in json.dumps(second["input"])
    assert not any(chunk.startswith("event: error") for chunk in chunks)
    # The reader sees the answer, not the call.
    assert "<tool_call" not in "".join(chunks)


async def test_gpt6_on_the_openai_api_gets_tools_as_text(monkeypatch, security_admin):
    client, _, events = await ask(
        monkeypatch, security_admin, [text_round(read_call(security_admin)), _answer_round("openai")],
        endpoint_url=OPENAI, model="gpt-6.1-sol", temperature=0.3)

    for payload in client.payloads:
        assert not {"tools", "temperature", "max_tokens", "reasoning_effort"} & payload.keys()
        assert payload["max_completion_tokens"] > 0
    assert outputs(events) == ["first local evidence"]


async def test_a_switched_off_endpoint_gets_tools_as_text(monkeypatch, security_admin):
    monkeypatch.setattr(model_tool_surface, "endpoint_supports_tools", lambda *args, **kwargs: False)
    client, _, events = await ask(
        monkeypatch, security_admin, [text_round(read_call(security_admin)), _answer_round("openai")],
        endpoint_url=LOCAL, model="local/display")

    assert not any(payload.get("tools") for payload in client.payloads)
    assert "native tool schemas" not in system_prompt(client.payloads[0])
    assert outputs(events) == ["first local evidence"]


async def test_a_refused_request_is_sent_again_as_text(monkeypatch, security_admin):
    refused = WireResponse([], status_code=400, body=NO_PARSER)
    client, chunks, events = await ask(
        monkeypatch, security_admin,
        [refused, text_round(read_call(security_admin)), _answer_round("openai")],
        endpoint_url=LOCAL, model="local/display")

    assert [bool(payload.get("tools")) for payload in client.payloads] == [True, False, False]
    assert outputs(events) == ["first local evidence"]
    assert not any(chunk.startswith("event: error") for chunk in chunks)
    # The refused request is not a step of its own.
    assert [event["round"] for event in events if event.get("type") == "agent_step"] == [1, 2]

    # The next message does not have to be refused first.
    again, _, _ = await ask(monkeypatch, security_admin, [_answer_round("openai")],
                            endpoint_url=LOCAL, model="local/display")
    assert not again.payloads[0].get("tools")


async def test_a_refusal_works_with_a_single_round_and_does_not_repeat(monkeypatch, security_admin):
    refused = [WireResponse([], status_code=400, body=NO_PARSER) for _ in range(2)]
    client, chunks, _ = await ask(monkeypatch, security_admin, refused,
                                  endpoint_url=LOCAL, model="local/display", max_rounds=1)
    assert len(client.payloads) == 2
    assert any(chunk.startswith("event: error") for chunk in chunks)


async def test_another_bad_request_is_not_repeated(monkeypatch, security_admin):
    other = WireResponse([], status_code=400, body=b'{"error": {"message": "Unknown model"}}')
    client, chunks, _ = await ask(monkeypatch, security_admin, [other],
                                  endpoint_url=LOCAL, model="local/display")
    assert len(client.payloads) == 1
    assert any(chunk.startswith("event: error") for chunk in chunks)


@pytest.mark.parametrize("deferred", [False, True])
async def test_a_fallback_model_gets_its_own_form(monkeypatch, security_admin, deferred):
    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", lambda *args: None)
    client, _, events = await ask(
        monkeypatch, security_admin,
        [WireResponse([], status_code=503), _openai_round(_tool_calls(security_admin)[:1]), _answer_round("openai")],
        endpoint_url=OPENAI, model="gpt-6.3-astra", fallbacks=[(LOCAL, "local/display", {})],
        fallback_statuses={503}, fallback_on_empty=False, defer_context_shaping=deferred)

    first, second, third = client.payloads
    assert not first.get("tools") and "<tool_call>" in system_prompt(first)
    assert second["tools"] and third["tools"] and "<tool_call>" not in system_prompt(second)
    assert outputs(events) == ["first local evidence"]


async def test_a_model_with_tools_off_gets_none(monkeypatch, security_admin):
    monkeypatch.setattr(model_tool_surface, "_configured_model_tool_surface_raw", lambda *args, **kwargs: "none")
    client, chunks, events = await ask(
        monkeypatch, security_admin, [_answer_round("openai")], endpoint_url=LOCAL, model="local/display")

    [payload] = client.payloads
    assert not payload.get("tools") and "<tools>" not in system_prompt(payload)
    assert not outputs(events) and not any(chunk.startswith("event: error") for chunk in chunks)


async def test_a_fallback_model_with_tools_off_gets_none(monkeypatch, security_admin):
    monkeypatch.setattr(llm_core.StrictProviderRetry, "next_delay", lambda *args: None)
    monkeypatch.setattr(model_tool_surface, "_configured_model_tool_surface_raw",
                        lambda url, model, *args, **kwargs: "none" if model == "local/spare" else "")
    client, _, _ = await ask(
        monkeypatch, security_admin,
        [WireResponse([], status_code=503), _answer_round("openai")],
        endpoint_url=LOCAL, model="local/display", fallbacks=[(LOCAL, "local/spare", {})],
        fallback_statuses={503}, fallback_on_empty=False)

    first, second = client.payloads
    assert first["tools"] and second["model"] == "local/spare"
    assert not second.get("tools") and "<tools>" not in system_prompt(second)


@pytest.mark.parametrize("url, model, native", [
    (LOCAL, "local/display", True),
    ("https://api.deepseek.com/v1", "deepseek-v4", False),
    (OPENAI, "gpt-6.3-astra", False),
])
async def test_earlier_tool_calls_are_replayed_only_where_they_are_accepted(
        monkeypatch, security_admin, url, model, native):
    from src.tool_history import NATIVE_CALL_KEY, project_tool_history

    earlier = [
        {"role": "user", "content": "What is on my list?"},
        {"role": "assistant", "content": "Milk.", "metadata": {"tool_events": [
            {"tool": "manage_notes", "command": '{"action": "list"}', "output": "Shopping: milk", "exit_code": 0,
             "round": 1, NATIVE_CALL_KEY: {"id": "list-1", "name": "manage_notes",
                                           "arguments": '{"action": "list"}'}}]}},
        {"role": "user", "content": "Read input.txt in the workspace."},
    ]
    projected = project_tool_history(earlier)
    assert any(message.get("tool_calls") for message in projected)
    client, _, _ = await ask(monkeypatch, security_admin, [_answer_round("openai")],
                             endpoint_url=url, model=model, messages=projected)

    sent = client.payloads[0]["messages"]
    assert any(message.get("tool_calls") for message in sent) is native
    assert "Shopping: milk" in json.dumps(sent)


@pytest.mark.parametrize("message, refused", [
    ('"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set', True),
    ("registry.ollama.ai/library/gemma2:2b does not support tools", True),
    ("tools param requires --jinja flag", True),
    ("`tool calling` is not supported with this model", True),
    ("No endpoints found that support tool use.", True),
    ("Function tools with reasoning_effort are not supported for gpt-5.6-sol in /v1/chat/completions.", True),
    ("Function calling is not enabled for models/gemma-3-27b-it", True),
    ("Invalid schema for function 'read_file'", False),
    ("The model does not support images", False),
    ("Maximum context length is 8192 tokens", False),
])
def test_refusals_are_recognized(message, refused):
    chunk = "event: error\ndata: " + json.dumps({"status": 400, "text": message}) + "\n\n"
    assert llm_core.native_tools_rejected(chunk) is refused


@pytest.mark.parametrize("url, model, refuses", [
    (CHATGPT, "gpt-5.6-sol", True),
    (OPENAI, "gpt-6-astra", True), (OPENAI + "/chat/completions", "gpt-6-luna", True),
    (OPENAI, "gpt-5.6-sol", False), (OPENAI, "gpt-4o", False), (OPENAI, "o3", False),
    ("https://openrouter.ai/api/v1", "openai/gpt-6-astra", False),
])
def test_providers_that_never_take_native_tools(url, model, refuses):
    assert llm_core.refuses_native_tools(url, model) is refuses


def test_a_refusal_is_forgotten(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tool_transport, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(model_tool_surface, "endpoint_supports_tools", lambda *args, **kwargs: None)
    tool_transport.remember_native_tools_rejected(LOCAL + "/", "m")
    assert tool_transport.takes_tools_as_text(LOCAL, "m")
    assert not tool_transport.takes_tools_as_text(LOCAL, "other")
    now[0] += tool_transport.REJECTION_SECONDS + 1
    assert not tool_transport.takes_tools_as_text(LOCAL, "m")


@pytest.mark.parametrize("settings, expected", [
    ([None], None), ([True], True), ([False], False), ([False, False], False), ([False, None], None), ([], None),
])
def test_the_endpoint_setting_is_read(monkeypatch, settings, expected):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import core.database as database

    engine = create_engine("sqlite://", poolclass=StaticPool)
    database.ModelEndpoint.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    with sessions() as db:
        for number, value in enumerate(settings):
            db.add(database.ModelEndpoint(id=f"e{number}", name=f"E{number}", base_url=LOCAL, supports_tools=value))
        db.commit()
    assert model_tool_surface.endpoint_supports_tools(LOCAL + "/") is expected


@pytest.mark.parametrize("size", [1, 2, 5, 11, 1000])
@pytest.mark.parametrize("text, visible", [
    ('Let me look.\n<tool_call>{"name": "x"}</tool_call>', "Let me look.\n"),
    ('<tool_call>{"a": "</tool"}</tool_call> and <tool_call>{}</tool_call>.', " and ."),
    ("2 < 3 and <tool", "2 < 3 and <tool"),
    ("A <tool_calls> tag is something else.", "A <tool_calls> tag is something else."),
    ('<tool_call>{"name": "never closed"', ""),
    ("Write `<tool_call>{}</tool_call>` like this:\n```\n<tool_call>{}</tool_call>\n```\n<tool_call>{}</tool_call>",
     "Write `<tool_call>{}</tool_call>` like this:\n```\n<tool_call>{}</tool_call>\n```\n"),
])
def test_the_reader_does_not_see_a_call(size, text, visible):
    call_filter = tool_transport.TextCallFilter()
    pieces = [text[start:start + size] for start in range(0, len(text), size)]
    assert "".join(map(call_filter.feed, pieces)) + call_filter.finish() == visible
