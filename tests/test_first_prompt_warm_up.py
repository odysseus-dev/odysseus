import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.first_prompt_warm_up import wait_for_warm_up, warm_up_request, warm_up_running, warming_up

ROOT = Path(__file__).resolve().parents[1]
TOOLS = [{"type": "function", "function": {"name": "web_search"}}]
INCOGNITO_DENIED_TOOLS = {
    "manage_memory",
    "search_chats",
    "manage_skills",
    "create_session",
    "list_sessions",
    "manage_session",
    "send_to_session",
    "chat_with_model",
}


def test_warm_up_keeps_only_what_every_chat_starts_with():
    request = {"model": "Ajax", "tools": TOOLS, "tool_choice": "none", "max_tokens": 8192, "messages": [
        {"role": "system", "content": "You are Ajax.\nCurrent request focus: web. Use the offered tools."},
        {"role": "user", "content": "private question"},
    ]}
    warm = warm_up_request(request)
    assert warm["messages"][0]["content"] == "You are Ajax."
    assert warm["tools"] == TOOLS and warm["max_tokens"] == 1 and "tool_choice" not in warm
    assert "private question" not in json.dumps(warm)
    assert request["max_tokens"] == 8192


@pytest.mark.parametrize("tools, waits", [(TOOLS, True), ([], False)])
def test_a_message_waits_only_for_a_warm_up_of_the_same_tools(tools, waits):
    async def run():
        async with warm_up_running("http://model", "Ajax", {"tools": TOOLS}):
            message = asyncio.create_task(wait_for_warm_up("http://model", "Ajax", {"tools": tools}))
            await asyncio.sleep(0.01)
            assert message.done() is not waits
        await asyncio.wait_for(message, 1)
        await asyncio.wait_for(wait_for_warm_up("http://model", "Ajax", {"tools": TOOLS}), 1)

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_hidden_chat_is_removed_even_when_the_model_fails():
    script = """
      const calls = [];
      globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
      globalThis.window = globalThis;
      globalThis.document = { getElementById: () => null };
      globalThis.fetch = async (url, options) => {
        calls.push([options.method, url, Object.fromEntries(options.body || [])]);
        if (url === '/api/chat_stream') throw new Error('model stopped');
        return { ok: true, json: async () => ({ id: 's1' }) };
      };
      const { warmFirstPrompt } = await import('./static/js/firstPromptWarmUp.js');
      await warmFirstPrompt('ep1', 'Ajax');
      console.log(JSON.stringify(calls));
      process.exit(0);
    """
    done = subprocess.run(["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    created, sent, removed = json.loads(done.stdout)
    assert created[2]["incognito"] == "true" and created[2]["endpoint_id"] == "ep1"
    assert sent[2]["warm_up"] == "true" and sent[2]["mode"] == "chat"
    assert removed[:2] == ["DELETE", "/api/session/s1"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_hidden_answer_stops_at_its_first_token():
    script = """
      const calls = [];
      let read = 0;
      globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
      globalThis.window = globalThis;
      globalThis.document = { getElementById: () => null };
      const answer = () => new ReadableStream({ pull(stream) {
        read += 1;
        stream.enqueue(new TextEncoder().encode(read % 2 ? 'data: {"type": "progress"}\\n\\n' : 'data: {"delta": "I"}\\n\\n'));
      } }, { highWaterMark: 0 });
      globalThis.fetch = async (url, options) => {
        calls.push(`${options.method} ${url}`);
        return { ok: true, json: async () => ({ id: 's1' }), body: url === '/api/chat_stream' ? answer() : null };
      };
      const { warmFirstPrompt } = await import('./static/js/firstPromptWarmUp.js');
      await warmFirstPrompt('ep1', 'Ajax');
      console.log(JSON.stringify([calls, read]));
      process.exit(0);
    """
    done = subprocess.run(["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    calls, read = json.loads(done.stdout)
    turn = ["POST /api/chat_stream", "POST /api/chat/stop/s1"]
    assert calls == ["POST /api/session", *turn, *turn, "DELETE /api/session/s1"]
    assert read == 4


async def _warmup_route_disabled_tools(
    monkeypatch,
    *,
    session_model="Ajax",
    mode="agent",
    form=None,
    tool_surface=None,
    exact_approval=False,
):
    import routes.chat_routes as chat_routes
    import src.agent_runtime.context_resolution as context_resolution
    from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
    from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

    captured = {}
    research_stub = SimpleNamespace(_get_session_json=lambda *args, **kwargs: None)
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        mode,
        captured,
        session_model=session_model,
        research_handler=research_stub,
    )
    monkeypatch.setattr(
        chat_routes,
        "coerce_message_and_session",
        lambda *args, **kwargs: ("What can you do?", "session-1"),
    )

    async def fake_resolve_context(endpoint_url, model, **kwargs):
        return ContextResolution(
            32768,
            ContextEvidence.OPERATOR_DECLARED,
            "test",
            endpoint_url=endpoint_url,
            model=model,
        )

    monkeypatch.setattr(context_resolution, "resolve_effective_context", fake_resolve_context)
    if tool_surface is not None:
        monkeypatch.setattr(chat_routes, "_configured_model_tool_surface", lambda *args, **kwargs: tool_surface)

    if exact_approval:
        pending = SimpleNamespace(
            owner="alice",
            session_id="session-1",
            continuation_query="What can you do?",
            workspace="",
            document_id=None,
            tool_name="manage_memory",
            exact_only=True,
            request_authority=None,
            external_untrusted_context_seen=False,
        )
        exact_obj = SimpleNamespace(pending=pending)
        monkeypatch.setattr(chat_routes.tool_approval_store, "peek", lambda *args, **kwargs: pending)
        monkeypatch.setattr(chat_routes.tool_approval_store, "consume", lambda *args, **kwargs: exact_obj)
        monkeypatch.setattr(chat_routes, "_mark_tool_approval_resolved", lambda *args, **kwargs: True)

    real_policy = chat_routes.build_effective_tool_policy

    def capture_policy(*args, **kwargs):
        if "disabled_tools" in kwargs:
            captured.setdefault("policy_inputs", []).append(set(kwargs["disabled_tools"] or ()))
        return real_policy(*args, **kwargs)

    async def capture_agent_stream(endpoint_url, model, messages, **kwargs):
        captured["agent"] = set(kwargs.get("disabled_tools") or ())
        captured["contract"] = kwargs.get("turn_contract")
        captured["active_document"] = kwargs.get("active_document")
        captured["active_email"] = kwargs.get("active_email")
        captured["warming_up_in_stream"] = warming_up.get()
        yield f'data: {json.dumps({"delta": "done"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_routes, "build_effective_tool_policy", capture_policy)
    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", capture_agent_stream)

    request = _RouteRequest(mode)
    request._form.update({"message": "What can you do?", "compare_mode": "false", **(form or {})})
    if exact_approval:
        request._form.update({"tool_approval_id": "appr-1", "tool_approval_decision": "approve"})
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    return captured["policy_inputs"][0], captured.get("agent"), captured


@pytest.mark.asyncio
@pytest.mark.parametrize("session_model, mode, ajax", [
    ("Ajax", "chat", True),
    ("Ajax", "agent", True),
    ("selected-model", "agent", False),
])
async def test_only_an_ajax_compact_warm_up_reads_the_tools_a_normal_chat_is_sent(
    monkeypatch, session_model, mode, ajax,
):
    from src.agent_runtime.runtime_selection import is_compact_preview_contract

    normal, _, _ = await _warmup_route_disabled_tools(
        monkeypatch, session_model=session_model, mode=mode,
    )
    hidden, _, _ = await _warmup_route_disabled_tools(
        monkeypatch, session_model=session_model, mode=mode, form={"incognito": "true"},
    )
    warm, _, warm_meta = await _warmup_route_disabled_tools(
        monkeypatch,
        session_model=session_model,
        mode=mode,
        form={"incognito": "true", "warm_up": "true"},
    )
    assert INCOGNITO_DENIED_TOOLS <= hidden - normal
    assert warm == (normal if ajax else hidden)
    assert is_compact_preview_contract(warm_meta["contract"]) is ajax
    assert warm_meta["warming_up_in_stream"] is True
    assert warming_up.get() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("case, kwargs", [
    ("tui_surface", {"form": {"incognito": "true", "warm_up": "true", "client_runtime_context": json.dumps({"surface": "odysseus-tui"})}}),
    ("full_schema_mode", {"tool_surface": "full", "form": {"incognito": "true", "warm_up": "true"}}),
    ("exact_tool_approval", {"exact_approval": True, "form": {"incognito": "true", "warm_up": "true"}}),
    ("research_turn", {"form": {"incognito": "true", "warm_up": "true", "use_research": "true"}}),
])
async def test_non_compact_ajax_warm_up_keeps_all_incognito_tool_denials(monkeypatch, case, kwargs):
    policy_disabled, agent_disabled, meta = await _warmup_route_disabled_tools(
        monkeypatch, session_model="Ajax", **kwargs,
    )
    assert INCOGNITO_DENIED_TOOLS <= policy_disabled, f"{case} dropped incognito denials from policy"
    if case != "research_turn":
        assert agent_disabled is not None
        assert INCOGNITO_DENIED_TOOLS <= agent_disabled, f"{case} dropped incognito denials from agent"
    if case == "exact_tool_approval":
        assert meta["warming_up_in_stream"] is False
    assert warming_up.get() is False


@pytest.mark.asyncio
async def test_warm_up_does_not_leak_contextvar_on_http_exception(monkeypatch):
    with pytest.raises(HTTPException):
        await _warmup_route_disabled_tools(
            monkeypatch,
            session_model="Ajax",
            form={"warm_up": "true", "temperature": "not-a-number"},
        )
    assert warming_up.get() is False


@pytest.mark.asyncio
async def test_warm_up_skips_active_email_lookup_and_active_doc_rebinding(monkeypatch):
    import routes.email_routes as email_routes

    def fail_email_lookup(*args, **kwargs):
        raise AssertionError("warm-up must not read cached email context")

    monkeypatch.setattr(email_routes, "lookup_cached_email_for_context", fail_email_lookup)
    _, _, meta = await _warmup_route_disabled_tools(
        monkeypatch,
        session_model="Ajax",
        form={
            "incognito": "true",
            "warm_up": "true",
            "active_email_uid": "42",
            "active_doc_id": "doc-from-other-session",
        },
    )
    assert meta["active_email"] is None
    assert meta["active_document"] is None


@pytest.mark.asyncio
async def test_canonical_engine_exits_early_when_warming_up(monkeypatch):
    from src.agent_runtime.authority import RequestAuthority
    from src.agent_runtime.canonical_adapter import stream_application_turn
    from src.agent_runtime import canonical_engine

    def fail_if_called(*args, **kwargs):
        raise AssertionError("canonical engine must not probe surfaces or run tools during warm-up")

    monkeypatch.setattr(canonical_engine, "validate_raw_history", fail_if_called)
    monkeypatch.setattr("src.agent_runtime.model_tool_surface._configured_model_tool_surface_raw", fail_if_called)

    authority = RequestAuthority.admitted_empty(owner="alice", session_id="session-1")
    token = warming_up.set(True)
    try:
        chunks = [
            chunk async for chunk in stream_application_turn(
                "http://model.invalid/v1/chat/completions",
                "Ajax",
                [{"role": "user", "content": "What can you do?"}],
                max_tokens=128,
                max_rounds=2,
                max_tool_calls=2,
                context_length=4096,
                owner="alice",
                session_id="session-1",
                request_authority=authority,
            )
        ]
    finally:
        warming_up.reset(token)
    assert chunks == ["data: [DONE]\n\n"]


@pytest.mark.asyncio
async def test_ajax_loop_non_compact_exits_before_spec_router_when_warming_up(monkeypatch):
    import src.ajax_loop as ajax_loop

    async def fail_spec_router(*args, **kwargs):
        raise AssertionError("non-compact warm-up must exit before spec router")

    monkeypatch.setattr(ajax_loop, "_spec_router_contract_async", fail_spec_router)
    token = warming_up.set(True)
    try:
        chunks = [
            chunk async for chunk in ajax_loop.stream_ajax_turn(
                endpoint_url="http://model.invalid/v1/chat/completions",
                model="Ajax",
                messages=[{"role": "user", "content": "What can you do?"}],
                turn_contract=None,
            )
        ]
    finally:
        warming_up.reset(token)
    assert chunks == ["data: [DONE]\n\n"]
