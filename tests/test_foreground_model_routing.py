"""Regression coverage for strict foreground model selection."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
import core.database as database
import src.endpoint_resolver as endpoint_resolver
import src.foreground_model_routing as foreground_model_routing
import src.llm_core as llm_core
import routes.chat_routes as chat_routes
import routes.chat_helpers as chat_helpers
import routes.prefs_routes as prefs_routes
from src.request_models import ChatRequest
from src.tool_approvals import document_content_digest
from src.foreground_model_routing import (
    FOREGROUND_AVAILABILITY_STATUSES,
    MAX_FOREGROUND_FALLBACKS,
    ForegroundModelPolicy,
    build_foreground_model_candidates,
    resolve_foreground_model_policy,
)
from tests.approval_security_helpers import security_admin
from tests.helpers.authority_fixtures import route_ingress  # noqa: F401  (route-equivalent authority, see helper)

pytestmark = pytest.mark.usefixtures('route_ingress')


def test_visible_response_text_for_save_collapses_duplicate_done():
    assert chat_routes._visible_response_text_for_save("\u2063Done.Done.") == "Done."
    assert chat_routes._visible_response_text_for_save("Done. Done.") == "Done."
    assert chat_routes._visible_response_text_for_save("Updated fact `abc123`.Done.") == "Updated fact `abc123`."
    assert (
        chat_routes._visible_response_text_for_save("Deleted the memory `abc123` about marker xyz.Done.")
        == "Deleted the memory `abc123` about marker xyz."
    )


def test_agent_render_state_replaces_untagged_thinking_with_final_decision():
    state = chat_routes._AgentRenderState()
    event = state.consume({
        "type": "final_response",
        "content": "Thinking Process:\n\nAnalyze.\n\nFinal decision:\nClean answer.",
    })
    assert event["content"] == "Clean answer."
    assert state.content == "Clean answer."
    assert event["replacement_scope"] == "turn"


class _EmptyQuery:
    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def all(self):
        return []

    def first(self):
        return None

    def all(self):
        return []


class _EmptyDb:
    def __init__(self):
        self._conn = None

    def query(self, *args, **kwargs):
        return _EmptyQuery()

    def connection(self):
        import sqlite3
        if self._conn is None:
            self._conn = sqlite3.connect(":memory:")
        return SimpleNamespace(connection=self._conn)

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        return None


class _RouteRequest:
    def __init__(self, mode, privileges=None):
        self.headers = {}
        auth_manager = None
        if privileges is not None:
            auth_manager = SimpleNamespace(get_privileges=lambda user: privileges)
        self.app = SimpleNamespace(state=SimpleNamespace(auth_manager=auth_manager))
        self.state = SimpleNamespace(current_user="alice")
        self._form = {
            "message": "hello",
            "session": "session-1",
            "mode": mode,
            "compare_mode": "true",
            "no_documents": "true",
            "no_memory": "true",
        }
        if mode == "agent":
            self._form.update(
                {
                    "allow_web_search": "true",
                    "allow_bash": "true",
                }
            )
        else:
            self._form["use_rag"] = "false"

    async def form(self):
        return self._form


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, 429),
        ("503", 503),
        (429.9, None),
        (True, None),
        ("429.9", None),
    ],
)
def test_stream_failure_status_uses_exact_http_statuses(status, expected):
    chunk = f'event: error\ndata: {json.dumps({"status": status})}\n\n'
    assert chat_routes.parse_provider_failure(chunk).status == expected


def _chat_stream_endpoint(
    monkeypatch,
    mode,
    captured,
    *,
    agent_chunks=None,
    chat_chunks=None,
    capture_completion=False,
    capture_context=False,
    endpoint_url="https://selected.example/v1",
    session_model="selected-model",
    session_history=(),
    session_incognito=False,
    attachment_meta=(),
    research_handler=None,
):
    def add_message(message):
        captured.setdefault("added_messages", []).append(message)

    session = SimpleNamespace(
        id="session-1", owner="alice",
        endpoint_url=endpoint_url,
        model=session_model,
        headers={"Authorization": "Bearer selected"},
        name="test",
        history=list(session_history),
        is_incognito=session_incognito,
        add_message=add_message,
    )
    def append_stream_message(session, message, _identity):
        session.add_message(message)
        return True

    session_manager = SimpleNamespace(
        get_session=lambda session_id: session,
        save_sessions=lambda: None,
        add_stream_message=append_stream_message,
    )
    context = SimpleNamespace(
        user="alice",
        messages=[{"role": "user", "content": "hello"}],
        route_messages=[
            {"role": "user", "content": "old one"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "hello"},
        ],
        preprocessed=SimpleNamespace(attachment_meta=list(attachment_meta)),
        auto_opened_docs=[],
        rag_sources=[],
        web_sources=[],
        used_memories=[],
        uploaded_files=[],
        uprefs={},
        was_compacted=False,
        context_trimmed=False,
        context_length=4096,
        context_messages_before_trim=1,
        context_messages_after_trim=1,
        context_tokens_before_trim=10,
        context_tokens_after_trim=10,
        preset=SimpleNamespace(temperature=0.2, max_tokens=128, character_name=None),
    )

    async def fake_build_context(*args, **kwargs):
        if capture_context:
            captured["build_context"] = kwargs
        return context

    async def fake_chat_stream(candidates, messages, **kwargs):
        captured["chat"] = candidates
        if chat_chunks is not None:
            for chunk in chat_chunks:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk
            return
        yield f'data: {json.dumps({"delta": "done"})}\n\n'
        yield "data: [DONE]\n\n"

    async def fake_agent_stream(endpoint_url, model, messages, **kwargs):
        if capture_context:
            captured["agent_history"] = kwargs["history_session"].history
            captured["tool_policy"] = kwargs["tool_policy"]
            captured["contract"] = kwargs.get("turn_contract")
        captured["agent"] = {
            "primary": (endpoint_url, model, kwargs.get("headers")),
            "fallbacks": kwargs.get("fallbacks"),
            "thinking_mode": kwargs.get("thinking_mode"),
        }
        if kwargs.get("external_untrusted_context_seen"):
            captured["agent_external_untrusted_context_seen"] = True
        if kwargs.get("exact_approval") is not None:
            captured["exact_approval"] = kwargs["exact_approval"]
            captured["approval_disabled_tools"] = set(
                kwargs.get("disabled_tools") or ()
            )
        if agent_chunks is not None:
            for chunk in agent_chunks:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk
            return
        yield f'data: {json.dumps({"delta": "done"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_routes, "coerce_message_and_session", lambda *args, **kwargs: ("hello", "session-1"))
    monkeypatch.setattr(chat_routes, "_verify_session_owner", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "effective_user", lambda request: "alice")
    monkeypatch.setattr(chat_routes, "_clear_orphaned_session_endpoint", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat_routes, "_recover_empty_session_model", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat_routes, "_enforce_chat_privileges", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "resolve_session_auth", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "get_session_mode", lambda session_id: "chat")
    monkeypatch.setattr(chat_routes, "set_session_mode", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "build_chat_context", fake_build_context)
    monkeypatch.setattr(chat_routes, "SessionLocal", _EmptyDb)
    monkeypatch.setattr(chat_routes, "_is_image_generation_session", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", fake_chat_stream)
    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", fake_agent_stream)
    if capture_completion:
        monkeypatch.setattr(
            chat_routes,
            "save_assistant_response",
            lambda *args, **kwargs: captured.setdefault("saved", []).append((args, kwargs)),
        )
        monkeypatch.setattr(
            chat_routes,
            "run_post_response_tasks",
            lambda *args, **kwargs: captured.setdefault("post_processed", []).append((args, kwargs)),
        )
    else:
        monkeypatch.setattr(chat_routes, "save_assistant_response", lambda *args, **kwargs: None)
        monkeypatch.setattr(chat_routes, "run_post_response_tasks", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "estimate_tokens", lambda messages: 10)
    monkeypatch.setattr(
        chat_routes,
        "accumulate_token_usage",
        lambda *args, **kwargs: captured.setdefault("accumulated_usage", []).append((args, kwargs)),
    )
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner=None: {
        "default_model_fallbacks": [
            {"endpoint_id": "legacy", "model": "legacy-model"},
        ],
    })

    import src.settings as settings

    monkeypatch.setattr(
        settings,
        "get_setting",
        lambda key, default=None: (
            True if key == "external_untrusted_context_gate" else default
        ),
    )
    monkeypatch.setattr(
        settings,
        "get_user_setting",
        lambda key, owner="", default=None: (
            [{"endpoint_id": "legacy", "model": "legacy-model"}]
            if key == "default_model_fallbacks"
            else default
        ),
    )

    router = chat_routes.setup_chat_routes(
        session_manager,
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        research_handler or SimpleNamespace(),
        SimpleNamespace(),
    )
    return next(route.endpoint for route in router.routes if route.path == "/api/chat_stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("message, allow_bash, bash_disabled", [
    ("Run uptime in the terminal.", "false", True),
    ("Run uptime in the terminal.", "true", False),
    ("Search for terminal 2 parking.", "false", True),
    ("Run the tests in the terminal.", "false", True),
    ("Check the disk space on this computer. 请用terminal执行。", "false", True),
    # Ordinary workspace requests still follow the existing Chat promotion rule.
    ("Check the disk space on this computer.", "false", False),
    ("Show me the files on my laptop.", "false", False),
])
async def test_terminal_routing_preserves_workspace_tool_policy(monkeypatch, message, allow_bash, bash_disabled):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured, capture_context=True)
    request = _RouteRequest("chat")
    request._form.update(message=message, allow_bash=allow_bash, allow_web_search="false", compare_mode="false")
    monkeypatch.setattr(chat_routes, "coerce_message_and_session", lambda *a, **kw: (message, "session-1"))
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    assert "agent" in captured
    disabled = captured["tool_policy"].disabled_tools
    assert ("bash" in disabled) == bash_disabled
    assert {"web_search", "web_fetch"} <= disabled


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
async def test_chat_stream_route_keeps_selected_model_strict_with_legacy_data(monkeypatch, mode):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, mode, captured)

    response = await endpoint(_RouteRequest(mode))
    async for _ in response.body_iterator:
        pass

    selected = (
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
    )
    if mode == "chat":
        assert captured == {"chat": [selected]}
    else:
        assert captured == {"agent": {"primary": selected, "fallbacks": [], "thinking_mode": "off"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
async def test_chat_stream_relays_how_much_of_the_prompt_was_read(monkeypatch, mode):
    reading = 'data: {"type": "prompt_progress", "processed": 1, "total": 4}\n\n'
    chunks = [reading, 'data: {"delta": "done"}\n\n', "data: [DONE]\n\n"]
    endpoint = _chat_stream_endpoint(monkeypatch, mode, {}, chat_chunks=chunks, agent_chunks=chunks)

    response = await endpoint(_RouteRequest(mode))
    received = [chunk async for chunk in response.body_iterator]

    assert reading in received
    assert received.index(reading) < next(i for i, chunk in enumerate(received) if '"done"' in chunk)


@pytest.mark.asyncio
async def test_a_teacher_takeover_saves_both_answers_under_their_own_model(monkeypatch):
    def chunk(data):
        return f"data: {json.dumps(data)}\n\n"

    def metrics(model, **extra):
        return chunk({"type": "metrics", "data": {"model": model, "requested_model": model}, **extra})

    takeover = {"type": "teacher_takeover", "teacher_model": "big@Cloud", "model": "big",
                "student_failure": "it said that it could not do this"}
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, capture_completion=True, agent_chunks=[
        chunk({"delta": "I can't do this."}), metrics("selected-model"), chunk(takeover),
        chunk({"type": "model_actual", "model": "big", "teacher": True}),
        chunk({"delta": "You have one note: Trip.", "teacher": True}), metrics("big", teacher=True),
        "data: [DONE]\n\n"])

    response = await endpoint(_RouteRequest("agent"))
    stream = "".join([part async for part in response.body_iterator])

    assert chunk(takeover) in stream
    assert '"requested_model": "big"' in stream  # not "selected-model -> big"
    saved = [(args[3], args[4]) for args, _ in captured["saved"]]
    assert [text for text, _ in saved] == ["I can't do this.", "You have one note: Trip."]
    assert [metadata["model"] for _, metadata in saved] == ["selected-model", "big"]
    assert "takeover" not in saved[0][1]
    assert saved[1][1]["takeover"] == {key: takeover[key] for key in ("model", "student_failure")}
    assert len(captured["post_processed"]) == 1


@pytest.mark.asyncio
async def test_chat_stream_consumes_exact_tool_approval_for_own_session(monkeypatch):
    from src.tool_capabilities import capabilities_for_action

    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured)
    tool_content = '{"content":"replacement"}'
    pending = chat_routes.tool_approval_store.create(
        owner="alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="update_document",
        content=tool_content,
        workspace=None,
        document_id="document-7",
        document_version=4,
        document_digest=document_content_digest("original"),
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("update_document", tool_content),
    )
    request = _RouteRequest("agent")
    request._form.update(
        {
            "tool_approval_id": pending.approval_id,
            "tool_approval_decision": "approve",
            "active_doc_id": "document-changed-in-browser",
            "compare_mode": "false",
        }
    )

    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass

    grant = captured["exact_approval"]
    assert grant.pending == pending
    assert chat_routes.tool_approval_store.peek(pending.approval_id) is None
    assert grant.matches(
        owner="alice",
        session_id="session-1",
        tool_name="update_document",
        content=tool_content,
        workspace=None,
    )
    assert "update_document" not in captured["approval_disabled_tools"]


@pytest.mark.asyncio
async def test_chat_stream_approval_restores_exact_shell_turn_toggle(monkeypatch):
    from src.tool_capabilities import capabilities_for_action

    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured)
    pending = chat_routes.tool_approval_store.create(
        owner="alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="bash",
        content="printf exact",
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", "printf exact"),
    )
    request = _RouteRequest("chat")
    request._form.update(
        {
            "allow_bash": "false",
            "tool_approval_id": pending.approval_id,
            "tool_approval_decision": "approve",
        }
    )

    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass

    assert captured["exact_approval"].pending == pending
    assert "bash" not in captured["approval_disabled_tools"]


@pytest.mark.asyncio
async def test_chat_stream_denial_returns_control_resolution(monkeypatch):
    from src.tool_capabilities import capabilities_for_action

    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured)
    pending = chat_routes.tool_approval_store.create(
        owner="alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="bash",
        content="printf retry",
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", "printf retry"),
    )
    request = _RouteRequest("agent")
    request._form.update(
        {
            "tool_approval_id": pending.approval_id,
            "tool_approval_decision": "deny",
        }
    )

    response = await endpoint(request)
    chunks = [chunk async for chunk in response.body_iterator]

    event = json.loads(chunks[0][len("data: "):])
    assert event == {"type": "tool_approval_resolved", "decision": "deny"}
    assert chunks[-1] == "data: [DONE]\n\n"
    assert "agent" not in captured
    assert "exact_approval" not in captured
    assert chat_routes.tool_approval_store.peek(pending.approval_id) is None


@pytest.mark.asyncio
async def test_chat_stream_normal_reply_retires_pending_action_but_keeps_taint(
    monkeypatch,
):
    from src.tool_capabilities import capabilities_for_action

    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured)
    pending = chat_routes.tool_approval_store.create(
        owner="alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="bash",
        content="printf retry",
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", "printf retry"),
    )

    response = await endpoint(_RouteRequest("agent"))
    async for _ in response.body_iterator:
        pass

    assert "exact_approval" not in captured
    assert captured["agent_external_untrusted_context_seen"] is True
    assert chat_routes.tool_approval_store.peek(pending.approval_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
async def test_questions_before_research_are_asked_without_tools(monkeypatch, mode):
    captured, modes = {}, []
    endpoint = _chat_stream_endpoint(
        monkeypatch, mode, captured,
        research_handler=SimpleNamespace(_get_session_json=lambda _session_id: None),
    )
    monkeypatch.setattr(chat_routes, "set_session_mode", lambda _session_id, value, **_kwargs: modes.append(value))
    request = _RouteRequest(mode)
    request._form.update({"use_research": "true", "compare_mode": ""})

    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass

    assert "chat" in captured
    assert "agent" not in captured
    assert modes[-1] == "research_pending"


@pytest.mark.asyncio
async def test_chat_stream_approval_ignores_research_and_new_attachments(monkeypatch):
    from src.tool_capabilities import capabilities_for_action

    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "agent",
        captured,
        capture_context=True,
    )
    monkeypatch.setattr(chat_routes, "get_session_mode", lambda _session_id: "research_pending")
    pending = chat_routes.tool_approval_store.create(
        owner="alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="bash",
        content="printf exact",
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", "printf exact"),
    )
    request = _RouteRequest("agent")
    request._form.update(
        {
            "attachments": '["unrelated-upload"]',
            "use_research": "true",
            "tool_approval_id": pending.approval_id,
            "tool_approval_decision": "approve",
        }
    )

    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass

    assert captured["exact_approval"].pending == pending
    assert captured["build_context"]["att_ids"] == []
    assert "agent" in captured
    assert "chat" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
@pytest.mark.parametrize("endpoint_url", ["", None])
async def test_chat_stream_rejects_missing_selected_endpoint_before_fallback(
    monkeypatch,
    mode,
    endpoint_url,
):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        mode,
        captured,
        endpoint_url=endpoint_url,
    )

    with pytest.raises(HTTPException) as exc:
        await endpoint(_RouteRequest(mode))

    assert exc.value.status_code == 400
    assert "not configured" in str(exc.value.detail)
    assert captured == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["chat", "agent"])
async def test_chat_stream_route_uses_only_new_explicit_fallback_policy(monkeypatch, mode):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, mode, captured)
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "backup", "model": "backup-model"},
            ],
            "default_model_fallbacks": [
                {"endpoint_id": "legacy", "model": "legacy-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: [
            ("https://backup.example/v1", "backup-model", {"Authorization": "Bearer backup"}),
        ],
    )

    response = await endpoint(_RouteRequest(mode))
    async for _ in response.body_iterator:
        pass

    selected = (
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
    )
    backup = (
        "https://backup.example/v1",
        "backup-model",
        {"Authorization": "Bearer backup"},
    )
    if mode == "chat":
        assert captured == {"chat": [selected, backup]}
    else:
        assert captured == {"agent": {"primary": selected, "fallbacks": [backup], "thinking_mode": "off"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary_context", "backup_context", "expected_counts"),
    [
        (100, 1000, (1, 3)),
        (1000, 100, (3, 1)),
    ],
)
async def test_streaming_chat_shapes_each_candidate_from_route_neutral_history(
    monkeypatch,
    primary_context,
    backup_context,
    expected_counts,
):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner=None: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [("https://backup.example/v1", "backup-model", {})],
    )
    async def fake_compact(
        session, url, model, messages, headers=None, owner=None, **kwargs
    ):
        return (
            list(messages),
            backup_context if model == "backup-model" else primary_context,
            False,
        )

    monkeypatch.setattr(chat_routes, "maybe_compact", fake_compact)
    monkeypatch.setattr(
        chat_routes,
        "trim_for_context",
        lambda messages, budget: list(messages) if budget >= 1000 else list(messages[-1:]),
    )

    async def fake_stream(candidates, messages, **kwargs):
        factory = kwargs["candidate_request_factory"]
        requests = [
            await factory(index, *candidate)
            for index, candidate in enumerate(candidates)
        ]
        captured["request_counts"] = tuple(
            len(request["messages"]) for request in requests
        )
        yield 'data: {"type": "fallback", "candidate_index": 1, "selected_model": "selected-model", "answered_by": "backup-model"}\n\n'
        yield 'data: {"delta": "backup"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", fake_stream)

    response = await endpoint(_RouteRequest("chat"))
    async for _chunk in response.body_iterator:
        pass

    assert captured["request_counts"] == expected_counts


@pytest.mark.asyncio
async def test_streaming_chat_persists_only_answering_route_compaction(monkeypatch):
    captured = {}
    applied = []
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner=None: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [("https://backup.example/v1", "backup-model", {})],
    )

    async def fake_compact(
        session, url, model, messages, headers=None, owner=None,
        *, persist=True, compaction_state=None,
    ):
        assert persist is False
        compaction_state.update({"route": model, "applied": False})
        return ([{"role": "system", "content": f"summary for {model}"}, *messages], 1000, True)

    def fake_apply(session, state):
        if not state or state.get("applied"):
            return False
        state["applied"] = True
        applied.append(state["route"])
        return True

    async def fake_stream(candidates, messages, **kwargs):
        factory = kwargs["candidate_request_factory"]
        for index, candidate in enumerate(candidates):
            await factory(index, *candidate)
        yield 'data: {"type": "fallback", "candidate_index": 1, "selected_model": "selected-model", "answered_by": "backup-model"}\n\n'
        yield 'data: {"delta": "backup"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_routes, "maybe_compact", fake_compact)
    monkeypatch.setattr(chat_routes, "apply_compaction_state", fake_apply)
    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", fake_stream)

    response = await endpoint(_RouteRequest("chat"))
    chunks = [chunk async for chunk in response.body_iterator]

    assert applied == ["backup-model"]
    assert any('"type": "compacted"' in chunk for chunk in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected_url", "selected_cost_tracked", "backup_url", "expected_cost_tracked"),
    [
        ("http://localhost:11434/v1", False, "https://backup.example/v1", True),
        ("https://selected.example/v1", True, "http://localhost:11434/v1", False),
    ],
)
async def test_streaming_chat_cost_uses_answering_route_classification(
    monkeypatch,
    selected_url,
    selected_cost_tracked,
    backup_url,
    expected_cost_tracked,
):
    captured = {}
    chunks = [
        'data: {"type": "fallback", "candidate_index": 1, "selected_model": "selected-model", "answered_by": "backup-model"}\n\n',
        'data: {"type": "usage", "data": {"model": "backup-model", "input_tokens": 20, "output_tokens": 5}}\n\n',
        'data: {"delta": "backup answer"}\n\n',
        "data: [DONE]\n\n",
    ]
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "chat",
        captured,
        chat_chunks=chunks,
        capture_completion=True,
        endpoint_url=selected_url,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "backup", "model": "backup-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [
            (backup_url, "backup-model", {}),
        ],
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "selected",
            "endpoint_label": "Selected local endpoint",
            "endpoint_cost_tracked": selected_cost_tracked,
        },
    )

    response = await endpoint(_RouteRequest("chat"))
    emitted = [chunk async for chunk in response.body_iterator]

    metrics = json.loads(next(
        chunk for chunk in emitted if '"type": "metrics"' in chunk
    )[6:])["data"]
    assert metrics["endpoint_id"] == "backup"
    assert metrics["endpoint_cost_tracked"] is expected_cost_tracked
    saved_args, _saved_kwargs = captured["saved"][0]
    assert saved_args[4]["endpoint_cost_tracked"] is expected_cost_tracked


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_cost_tracked", [False, True])
async def test_streaming_chat_persists_selected_route_cost_classification(
    monkeypatch,
    selected_cost_tracked,
):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "chat",
        captured,
        chat_chunks=[
            'data: {"type": "usage", "data": {"model": "selected-model", "input_tokens": 20, "output_tokens": 5}}\n\n',
            'data: {"delta": "selected answer"}\n\n',
            "data: [DONE]\n\n",
        ],
        capture_completion=True,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "selected",
            "endpoint_label": "Selected endpoint",
            "endpoint_cost_tracked": selected_cost_tracked,
        },
    )

    response = await endpoint(_RouteRequest("chat"))
    emitted = [chunk async for chunk in response.body_iterator]

    metrics = json.loads(next(
        chunk for chunk in emitted if '"type": "metrics"' in chunk
    )[6:])["data"]
    assert metrics["endpoint_cost_tracked"] is selected_cost_tracked
    saved_args, _saved_kwargs = captured["saved"][0]
    assert saved_args[4]["endpoint_cost_tracked"] is selected_cost_tracked


@pytest.mark.asyncio
async def test_chat_stream_route_does_not_save_or_postprocess_terminal_agent_error(monkeypatch):
    captured = {}
    error_chunk = 'event: error\ndata: {"status": 401, "error": "invalid key"}\n\n'
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "agent",
        captured,
        agent_chunks=[error_chunk],
        capture_completion=True,
    )

    response = await endpoint(_RouteRequest("agent"))
    chunks = [chunk async for chunk in response.body_iterator]

    assert error_chunk in chunks
    assert "saved" not in captured
    assert "post_processed" not in captured


def _note_scoped(monkeypatch):
    # The chat was started from a note (sessions.note_scope_id is set).
    from core.note_agent_scope import NoteEditScope

    monkeypatch.setattr(
        chat_routes,
        "load_note_edit_scope",
        lambda db, session_id, owner: NoteEditScope(session_id=str(session_id), note_id="note-1"),
    )


@pytest.mark.asyncio
async def test_note_chat_saves_only_the_failure_for_terminal_agent_error(monkeypatch):
    # A run started from a note has nobody watching its stream: when the
    # model fails before any output, the reopened chat still says why.
    captured = {}
    error_chunk = 'event: error\ndata: {"status": 401, "error": "invalid key"}\n\n'
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, agent_chunks=[error_chunk], capture_completion=True,
    )
    _note_scoped(monkeypatch)

    response = await endpoint(_RouteRequest("agent"))
    chunks = [chunk async for chunk in response.body_iterator]

    assert error_chunk in chunks
    assert "data: [DONE]\n\n" not in chunks
    assert len(captured["saved"]) == 1
    saved_args, _saved_kwargs = captured["saved"][0]
    assert saved_args[3] == "[Agent stopped: Model request failed (HTTP 401)]"
    assert "invalid key" not in str(saved_args)
    assert saved_args[4]["failed"] is True
    assert saved_args[4]["failure"] == {"status": 401, "message": "Model request failed (HTTP 401)"}
    assert "post_processed" not in captured


@pytest.mark.asyncio
async def test_note_chat_saves_the_answer_the_loop_recovers_after_the_error(monkeypatch):
    # The loop sends the provider error first, then the answer it recovered
    # (src/agent_loop.py, the stream_error branch). That answer is what is
    # saved, with the failure after it, once.
    captured = {}
    error_chunk = 'event: error\ndata: {"status": 504, "error": "Read timeout"}\n\n'
    recovered = 'data: {"type": "final_response", "content": "Done. Created and verified `report.md`."}\n\n'
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, agent_chunks=[error_chunk, recovered, error_chunk], capture_completion=True,
    )
    _note_scoped(monkeypatch)

    response = await endpoint(_RouteRequest("agent"))
    chunks = [chunk async for chunk in response.body_iterator]

    assert any("Done. Created and verified" in chunk for chunk in chunks)
    assert len(captured["saved"]) == 1
    assert captured["saved"][0][0][3] == (
        "Done. Created and verified `report.md`.\n\n"
        "[Agent stopped: Model request failed (HTTP 504)]"
    )
    assert "post_processed" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize("note_chat", [False, True])
@pytest.mark.parametrize("answer, saved", [
    ("The task is incomplete: Model request failed.", ""),
    ("The task is incomplete: Model request failed.\n\nHalf an answer", "Half an answer\n\n"),
    ("The task is incomplete: Model request failed. Affected paths: a.md.",
     "The task is incomplete: Model request failed. Affected paths: a.md.\n\n"),
])
async def test_a_failed_request_is_explained_once(monkeypatch, note_chat, answer, saved):
    captured = {}
    final = 'data: ' + json.dumps({"type": "final_response", "content": answer}) + '\n\n'
    terminal = 'data: {"type": "agent_terminal", "data": {"failed": true, "failure": {"status": 502}}}\n\n'
    error_chunk = 'event: error\ndata: {"status": 502, "error": "boom"}\n\n'
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, capture_completion=True,
        agent_chunks=[final, error_chunk] if note_chat else [final, terminal, error_chunk],
    )
    if note_chat:
        _note_scoped(monkeypatch)

    response = await endpoint(_RouteRequest("agent"))
    [chunk async for chunk in response.body_iterator]

    [(saved_args, _)] = captured["saved"]
    assert saved_args[3] == saved + "[Agent stopped: Model request failed (HTTP 502)]"


@pytest.mark.asyncio
async def test_note_chat_keeps_the_agent_terminal_sent_after_the_error(monkeypatch):
    # With partial output the loop sends agent_terminal after the error; its
    # save (round texts, tool events) is the one kept, not a second one.
    captured = {}
    error_chunk = 'event: error\ndata: {"status": 500, "error": "boom"}\n\n'
    partial = 'data: {"delta": "Half an answer"}\n\n'
    terminal = (
        'data: {"type": "agent_terminal", "data": {"failed": true, '
        '"failure": {"status": 500}, "round_texts": ["Half an answer"]}}\n\n'
    )
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, agent_chunks=[partial, error_chunk, terminal], capture_completion=True,
    )
    _note_scoped(monkeypatch)

    response = await endpoint(_RouteRequest("agent"))
    [chunk async for chunk in response.body_iterator]

    assert len(captured["saved"]) == 1
    saved_args, _saved_kwargs = captured["saved"][0]
    assert saved_args[3] == "Half an answer\n\n[Agent stopped: Model request failed (HTTP 500)]"
    assert saved_args[4]["round_texts"] == ["Half an answer"]
    assert "post_processed" not in captured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_status", "expected_status", "expected_message"),
    [
        (401, 401, "Model request failed (HTTP 401)"),
        (429.9, None, "Model request failed"),
    ],
)
async def test_chat_stream_persists_completed_tools_before_later_terminal_error(
    monkeypatch,
    provider_status,
    expected_status,
    expected_message,
):
    captured = {}
    terminal_metadata = {
        "failed": True,
        "failure": {
            "status": provider_status,
            "message": "credential-shaped provider detail",
        },
        "model": "backup-model",
        "requested_model": "selected-model",
        "endpoint_id": "backup-endpoint",
        "endpoint_label": "Backup endpoint",
        "tool_events": [
            {"round": 1, "tool": "bash", "output": "created", "exit_code": 0},
        ],
        "round_texts": ["partial answer"],
        "round_models": ["backup-model"],
        "round_endpoint_ids": ["backup-endpoint"],
        "round_endpoint_labels": ["Backup endpoint"],
        "input_tokens": 75,
        "output_tokens": 15,
        "usage_source": "real",
        "endpoint_cost_tracked": True,
    }
    chunks = [
        'data: {"delta": "partial answer"}\n\n',
        f'data: {json.dumps({"type": "agent_terminal", "data": terminal_metadata})}\n\n',
        f'event: error\ndata: {json.dumps({"status": provider_status, "error": "invalid key"})}\n\n',
    ]
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "agent",
        captured,
        agent_chunks=chunks,
        capture_completion=True,
    )

    response = await endpoint(_RouteRequest("agent"))
    emitted = [chunk async for chunk in response.body_iterator]

    assert any(chunk.startswith("event: error") for chunk in emitted)
    assert not any(chunk == "data: [DONE]\n\n" for chunk in emitted)
    assert len(captured["saved"]) == 1
    saved_args, _saved_kwargs = captured["saved"][0]
    assert "partial answer" in saved_args[3]
    assert f"Agent stopped: {expected_message}" in saved_args[3]
    assert "credential-shaped provider detail" not in saved_args[3]
    assert saved_args[4]["failure"] == {
        "status": expected_status,
        "message": expected_message,
    }
    assert saved_args[4]["failed"] is True
    assert saved_args[4]["tool_events"][0]["output"] == "created"
    assert captured["accumulated_usage"][0][0][1] == saved_args[4]
    assert saved_args[4]["input_tokens"] == 75
    assert saved_args[4]["output_tokens"] == 15
    assert "post_processed" not in captured
    assert all(chunk != "data: [DONE]\n\n" for chunk in chunks)


@pytest.mark.asyncio
async def test_chat_stream_persists_partial_terminal_error_with_route_provenance(monkeypatch):
    captured = {}
    chunks = [
        'data: {"type": "fallback", "candidate_index": 1, "selected_model": "selected-model", "answered_by": "backup-model", "answered_by_endpoint_id": "backup", "answered_by_endpoint_label": "Backup endpoint"}\n\n',
        'data: {"delta": "visible partial"}\n\n',
        'event: error\ndata: {"status": 503, "error": "credential-shaped provider detail"}\n\n',
        "data: [DONE]\n\n",
    ]
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "chat",
        captured,
        chat_chunks=chunks,
        capture_completion=True,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "backup", "model": "backup-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [
            ("https://backup.example/v1", "backup-model", {"Authorization": "Bearer backup"}),
        ],
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "selected",
            "endpoint_label": "Selected endpoint",
        },
    )

    response = await endpoint(_RouteRequest("chat"))
    emitted = [chunk async for chunk in response.body_iterator]

    assert any(chunk.startswith("event: error") for chunk in emitted)
    assert not any(chunk == "data: [DONE]\n\n" for chunk in emitted)
    assert len(captured["saved"]) == 1
    saved_args, _saved_kwargs = captured["saved"][0]
    assert saved_args[3] == (
        "visible partial\n\n"
        "[Response stopped: Model request failed (HTTP 503)]"
    )
    assert "credential-shaped provider detail" not in str(saved_args)
    assert saved_args[4]["failure"] == {
        "status": 503,
        "message": "Model request failed (HTTP 503)",
    }
    assert saved_args[4]["model"] == "backup-model"
    assert saved_args[4]["requested_model"] == "selected-model"
    assert saved_args[4]["endpoint_id"] == "backup"
    assert saved_args[4]["endpoint_label"] == "backup"
    assert saved_args[4]["requested_endpoint_id"] == "selected"
    assert saved_args[4]["requested_endpoint_label"] == "Selected endpoint"
    assert saved_args[4]["endpoint_cost_tracked"] is True
    assert saved_args[4]["input_tokens"] == 10
    assert saved_args[4]["output_tokens"] == len("visible partial") // 4
    assert saved_args[4]["usage_source"] == "estimated"
    assert captured["accumulated_usage"][0][0][1] == saved_args[4]
    chat_terminal = json.loads(next(
        chunk for chunk in emitted if '"type": "chat_terminal"' in chunk
    )[6:])["data"]
    assert chat_terminal == saved_args[4]
    assert "post_processed" not in captured


@pytest.mark.asyncio
async def test_chat_terminal_preserves_real_usage_and_accumulates_once(monkeypatch):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "chat",
        captured,
        chat_chunks=[
            'data: {"type": "usage", "data": {"model": "selected-model", "input_tokens": 123, "output_tokens": 17, "usage_source": "real"}}\n\n',
            'data: {"delta": "visible partial"}\n\n',
            'event: error\ndata: {"status": 503, "error": "provider detail"}\n\n',
        ],
        capture_completion=True,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "selected",
            "endpoint_label": "Selected paid endpoint",
            "endpoint_cost_tracked": True,
        },
    )

    response = await endpoint(_RouteRequest("chat"))
    emitted = [chunk async for chunk in response.body_iterator]

    saved_metrics = captured["saved"][0][0][4]
    assert saved_metrics["input_tokens"] == 123
    assert saved_metrics["output_tokens"] == 17
    assert saved_metrics["usage_source"] == "real"
    assert saved_metrics["endpoint_cost_tracked"] is True
    assert saved_metrics["failed"] is True
    assert len(captured["accumulated_usage"]) == 1
    assert captured["accumulated_usage"][0][0][1] == saved_metrics
    assert len([
        chunk for chunk in emitted if '"type": "metrics"' in chunk
    ]) == 1
    assert len([
        chunk for chunk in emitted if '"type": "chat_terminal"' in chunk
    ]) == 1
    assert "post_processed" not in captured


@pytest.mark.asyncio
async def test_cancelled_agent_fallback_saves_endpoint_and_round_provenance(monkeypatch):
    captured = {}
    chunks = [
        'data: {"type": "model_actual", "round": 1, "model": "selected-provider-alias"}\n\n',
        'data: {"type": "agent_step", "round": 2}\n\n',
        'data: {"type": "fallback", "round": 2, "selected_model": "selected-model", "answered_by": "backup-model", "answered_by_endpoint_id": "account-two", "answered_by_endpoint_label": "Account two"}\n\n',
        'data: {"delta": "partial answer"}\n\n',
        asyncio.CancelledError(),
    ]
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "agent",
        captured,
        agent_chunks=chunks,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "account-two", "model": "selected-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [
            ("https://backup.example/v1", "selected-model", {"Authorization": "Bearer two"}),
        ],
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "account-one",
            "endpoint_label": "Account one",
        },
    )

    response = await endpoint(_RouteRequest("agent"))
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in response.body_iterator:
            pass

    saved = captured["added_messages"][-1]
    assert saved.metadata["requested_endpoint_id"] == "account-one"
    assert saved.metadata["endpoint_id"] == "account-two"
    assert saved.metadata["model"] == "backup-model"
    assert saved.metadata["round_models"] == ["selected-provider-alias", "backup-model"]
    assert saved.metadata["round_endpoint_ids"] == ["account-one", "account-two"]
    assert saved.metadata["round_endpoint_labels"] == ["Account one", "Account two"]


@pytest.mark.asyncio
async def test_cancelled_chat_fallback_saves_same_model_endpoint_provenance(monkeypatch):
    captured = {}
    chunks = [
        'data: {"type": "fallback", "candidate_index": 1, "selected_model": "selected-model", "answered_by": "selected-model", "answered_by_endpoint_id": "account-two", "answered_by_endpoint_label": "Account two"}\n\n',
        'data: {"delta": "partial answer"}\n\n',
        asyncio.CancelledError(),
    ]
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "chat",
        captured,
        chat_chunks=chunks,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "account-two", "model": "selected-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [
            ("https://backup.example/v1", "selected-model", {"Authorization": "Bearer two"}),
        ],
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "account-one",
            "endpoint_label": "Account one",
        },
    )

    response = await endpoint(_RouteRequest("chat"))
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in response.body_iterator:
            pass

    saved = captured["added_messages"][-1]
    assert saved.metadata["requested_endpoint_id"] == "account-one"
    assert saved.metadata["endpoint_id"] == "account-two"
    assert saved.metadata["requested_endpoint_label"] == "Account one"
    assert saved.metadata["endpoint_label"] == "account-two"


@pytest.mark.asyncio
async def test_chat_stream_route_excludes_fallback_outside_non_admin_allowlist(monkeypatch):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "backup", "model": "blocked-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("unauthorized fallback reached endpoint resolution"),
    )

    response = await endpoint(_RouteRequest("chat", privileges={
        "allowed_models": ["selected-model"],
        "allowed_models_restricted": True,
        "max_messages_per_day": 0,
    }))
    async for _ in response.body_iterator:
        pass

    assert captured == {"chat": [(
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
    )]}


class _NonStreamChatHandler:
    async def handle_memory_command(self, sess, message):
        return None


def _chat_endpoint(
    monkeypatch,
    *,
    owner="alice",
    session_incognito=False,
    endpoint_url="https://selected.example/v1",
    model="selected-model",
):
    saved = []
    session = SimpleNamespace(
        endpoint_url=endpoint_url,
        model=model,
        headers={"Authorization": "Bearer selected"},
        history=[],
        is_incognito=session_incognito,
        add_message=saved.append,
    )
    session_manager = SimpleNamespace(
        get_session=lambda session_id: session,
        save_sessions=lambda: None,
    )
    context = SimpleNamespace(
        user=owner,
        messages=[{"role": "user", "content": "hello"}],
        route_messages=[
            {"role": "user", "content": "old one"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "hello"},
        ],
        context_length=100,
        uprefs={},
        preset=SimpleNamespace(
            temperature=0.2,
            max_tokens=128,
            character_name=None,
        ),
        preprocessed=SimpleNamespace(attachment_meta=[]),
    )

    async def fake_build_context(*args, **kwargs):
        return context

    monkeypatch.setattr(chat_routes, "_verify_session_owner", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "effective_user", lambda request: owner)
    monkeypatch.setattr(chat_routes, "_clear_orphaned_session_endpoint", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat_routes, "_recover_empty_session_model", lambda *args, **kwargs: False)
    monkeypatch.setattr(chat_routes, "_enforce_chat_privileges", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat_routes, "build_chat_context", fake_build_context)
    monkeypatch.setattr(chat_routes, "clean_thinking_for_save", lambda reply, metadata: (reply, metadata))
    monkeypatch.setattr(chat_routes, "run_post_response_tasks", lambda *args, **kwargs: None)

    import core.database as database

    monkeypatch.setattr(database, "update_session_last_accessed", lambda session_id: None)

    router = chat_routes.setup_chat_routes(
        session_manager,
        _NonStreamChatHandler(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/chat")
    return endpoint, saved


@pytest.mark.asyncio
async def test_nonstream_chat_is_strict_by_default_and_reports_selected_route(monkeypatch):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {})
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("strict non-stream Chat resolved fallback entries"),
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append((url, model, kwargs.get("headers")))
        return "selected answer"

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    assert calls == [(
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
    )]
    assert response == {
        "response": "selected answer",
        "requested_model": "selected-model",
        "model": "selected-model",
        "requested_endpoint_id": None,
        "requested_endpoint_label": "Selected route",
        "endpoint_id": None,
        "endpoint_label": "Selected route",
    }
    assert saved[-1].metadata == {
        "model": "selected-model",
        "requested_model": "selected-model",
        "endpoint_id": None,
        "endpoint_label": "Selected route",
        "requested_endpoint_id": None,
        "requested_endpoint_label": "Selected route",
        "context_length": 100,
        "context_trimmed": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint_url", ["", None])
async def test_nonstream_chat_rejects_missing_selected_endpoint_before_fallback(
    monkeypatch,
    endpoint_url,
):
    endpoint, saved = _chat_endpoint(monkeypatch, endpoint_url=endpoint_url)

    with pytest.raises(HTTPException) as exc:
        await endpoint(
            _RouteRequest("chat"),
            ChatRequest(message="hello", session="session-1"),
        )

    assert exc.value.status_code == 400
    assert "not configured" in str(exc.value.detail)
    assert saved == []


@pytest.mark.asyncio
async def test_nonstream_chat_opt_in_advances_only_on_eligible_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: [
            ("https://backup.example/v1", "backup-model", {"Authorization": "Bearer backup"}),
        ],
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append((url, model, kwargs.get("headers")))
        if model == "selected-model":
            raise HTTPException(503, "selected unavailable")
        return "backup answer"

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    assert [call[1] for call in calls] == ["selected-model", "backup-model"]
    assert response == {
        "response": "backup answer",
        "requested_model": "selected-model",
        "model": "backup-model",
        "requested_endpoint_id": None,
        "requested_endpoint_label": "Selected route",
        "endpoint_id": "backup",
        "endpoint_label": "backup",
    }
    assert saved[-1].metadata == {
        "model": "backup-model",
        "requested_model": "selected-model",
        "endpoint_id": "backup",
        "endpoint_label": "backup",
        "requested_endpoint_id": None,
        "requested_endpoint_label": "Selected route",
        "context_length": 128000,
        "context_trimmed": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary_context", "backup_context", "expected_counts"),
    [
        (100, 1000, (1, 3)),
        (1000, 100, (3, 1)),
    ],
)
async def test_nonstream_chat_shapes_each_candidate_from_route_neutral_history(
    monkeypatch,
    primary_context,
    backup_context,
    expected_counts,
):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [("https://backup.example/v1", "backup-model", {})],
    )
    async def fake_compact(
        session, url, model, messages, headers=None, owner=None, **kwargs
    ):
        return (
            list(messages),
            backup_context if model == "backup-model" else primary_context,
            False,
        )

    monkeypatch.setattr(chat_routes, "maybe_compact", fake_compact)
    monkeypatch.setattr(
        chat_routes,
        "trim_for_context",
        lambda messages, budget: list(messages) if budget >= 1000 else list(messages[-1:]),
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append((model, list(messages)))
        if model == "selected-model":
            raise HTTPException(503, "selected unavailable")
        return "backup answer"

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    assert tuple(len(messages) for _model, messages in calls) == expected_counts
    assert response["model"] == "backup-model"


@pytest.mark.asyncio
async def test_nonstream_same_model_fallback_persists_endpoint_identity(monkeypatch):
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "account-two", "model": "selected-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [(
            "https://selected.example/v1",
            "selected-model",
            {"Authorization": "Bearer account-two"},
        )],
    )

    async def fake_call(url, model, messages, **kwargs):
        if kwargs.get("headers", {}).get("Authorization") == "Bearer selected":
            raise HTTPException(429, "rate limited")
        return "second account answer"

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    assert response["requested_model"] == response["model"] == "selected-model"
    assert response["endpoint_id"] == "account-two"
    assert saved[-1].metadata["endpoint_id"] == "account-two"


@pytest.mark.asyncio
async def test_nonstream_chat_does_not_fallback_on_ineligible_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: [
            ("https://backup.example/v1", "backup-model", {}),
        ],
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append(model)
        raise HTTPException(401, "invalid key")

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await endpoint(
            _RouteRequest("chat"),
            ChatRequest(message="hello", session="session-1"),
        )

    assert exc.value.status_code == 401
    assert calls == ["selected-model"]


@pytest.mark.asyncio
async def test_nonstream_chat_does_not_fallback_on_endpoint_configuration_error(monkeypatch):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [("https://backup.example/v1", "backup-model", {})],
    )

    async def fake_post(client, url, headers, **kwargs):
        calls.append(url)
        raise httpx.UnsupportedProtocol("unsupported protocol")

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", fake_post)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda key: None)
    endpoint, saved = _chat_endpoint(monkeypatch, endpoint_url="ftp://selected.example")

    with pytest.raises(HTTPException) as exc:
        await endpoint(
            _RouteRequest("chat"),
            ChatRequest(message="hello", session="session-1"),
        )

    assert exc.value.status_code == 502
    assert len(calls) == 1
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary_body", "expected_status"),
    [
        ({"error": {"type": "invalid_request_error", "message": "unsupported model"}}, 400),
        ({"unexpected": "successful but malformed provider body"}, 502),
    ],
)
async def test_nonstream_chat_real_parser_never_falls_back_on_provider_or_schema_error(
    monkeypatch,
    primary_body,
    expected_status,
):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: [
            ("https://backup.example/v1", "backup-model", {}),
        ],
    )

    class _Response:
        is_success = True
        status_code = 200
        text = ""

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    async def fake_post(_client, target_url, _headers, **kwargs):
        calls.append(target_url)
        if "selected.example" in target_url:
            return _Response(primary_body)
        return _Response({"choices": [{"message": {"content": "backup answer"}}]})

    monkeypatch.setattr(llm_core, "_get_http_client", lambda: object())
    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", fake_post)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda key: None)
    monkeypatch.setattr(llm_core, "_set_cached_response", lambda *args, **kwargs: None)
    endpoint, saved = _chat_endpoint(monkeypatch)

    with pytest.raises(HTTPException) as exc:
        await endpoint(
            _RouteRequest("chat"),
            ChatRequest(message="hello", session="session-1"),
        )

    assert exc.value.status_code == expected_status
    assert len(calls) == 1
    assert "selected.example" in calls[0]
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("use_fallback", [False, True])
async def test_nonstream_chat_real_parser_persists_provider_model_alias(
    monkeypatch,
    use_fallback,
):
    calls = []
    if use_fallback:
        monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "backup", "model": "backup-model"},
            ],
        })
        monkeypatch.setattr(
            foreground_model_routing,
            "resolve_fallback_entries",
            lambda *args, **kwargs: [
                ("https://backup.example/v1", "backup-model", {}),
            ],
        )
    else:
        monkeypatch.setattr(
            foreground_model_routing,
            "_load_policy_preferences",
            lambda owner: {},
        )

    class _Response:
        is_success = True
        status_code = 200
        text = ""

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    async def fake_post(_client, target_url, _headers, **kwargs):
        calls.append(target_url)
        if use_fallback and "selected.example" in target_url:
            return _Response({
                "error": {
                    "status": 503,
                    "message": "selected unavailable",
                },
            })
        return _Response({
            "model": "provider-backup-alias" if use_fallback else "provider-selected-alias",
            "choices": [{"message": {"content": "provider answer"}}],
        })

    monkeypatch.setattr(llm_core, "_get_http_client", lambda: object())
    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", fake_post)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda url: False)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *args, **kwargs: None)
    monkeypatch.setattr(llm_core, "_get_cached_response", lambda key: None)
    monkeypatch.setattr(llm_core, "_set_cached_response", lambda *args, **kwargs: None)
    endpoint, saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    expected_model = (
        "provider-backup-alias" if use_fallback else "provider-selected-alias"
    )
    assert response["response"] == "provider answer"
    assert response["model"] == expected_model
    assert saved[-1].metadata["model"] == expected_model
    assert response["endpoint_id"] == ("backup" if use_fallback else None)
    assert len(calls) == (2 if use_fallback else 1)


@pytest.mark.asyncio
async def test_nonstream_chat_does_not_treat_empty_response_as_unavailability(monkeypatch):
    calls = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "backup", "model": "backup-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: [
            ("https://backup.example/v1", "backup-model", {}),
        ],
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append(model)
        return ""

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch)

    response = await endpoint(
        _RouteRequest("chat"),
        ChatRequest(message="hello", session="session-1"),
    )

    assert calls == ["selected-model"]
    assert response["model"] == "selected-model"


@pytest.mark.asyncio
async def test_nonstream_named_owner_does_not_inherit_flat_opt_in(monkeypatch):
    calls = []
    monkeypatch.setattr(prefs_routes, "_load", lambda: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "shared", "model": "shared-model"},
        ],
    })
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("flat opt-in resolved a candidate for bob"),
    )

    async def fake_call(url, model, messages, **kwargs):
        calls.append(model)
        raise HTTPException(503, "selected unavailable")

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch, owner="bob")

    with pytest.raises(HTTPException) as exc:
        await endpoint(
            _RouteRequest("chat"),
            ChatRequest(message="hello", session="session-1"),
        )

    assert exc.value.status_code == 503
    assert calls == ["selected-model"]


def test_candidate_builder_appends_only_policy_authorized_fallbacks():
    """Chat and Agent share the same candidate-building policy boundary."""

    authorized = [("https://opt-in.example/v1", "opt-in-model", {})]
    policy = ForegroundModelPolicy(enabled=True, fallback_candidates=tuple(authorized))

    assert build_foreground_model_candidates(
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
        owner="alice",
        policy=policy,
    ) == [
        ("https://selected.example/v1", "selected-model", {"Authorization": "Bearer selected"}),
        *authorized,
    ]


def test_selected_endpoint_id_wins_over_route_equality_scan(monkeypatch):
    selected = {
        "endpoint_id": "account-two",
        "endpoint_label": "Account two",
        "endpoint_cost_tracked": True,
    }
    seen = []

    def exact_id_descriptor(endpoint_id, url, model, headers, owner=None):
        seen.append((endpoint_id, url, model, headers, owner))
        return selected

    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor_by_id",
        exact_id_descriptor,
        raising=False,
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_route_descriptor",
        lambda *args, **kwargs: {
            "endpoint_id": "account-one",
            "endpoint_label": "Account one",
            "endpoint_cost_tracked": True,
        },
    )

    descriptors = foreground_model_routing.build_foreground_route_descriptors(
        "https://provider.example/v1/chat/completions",
        "same-model",
        {"Authorization": "Bearer shared-key"},
        owner="alice",
        policy=ForegroundModelPolicy(),
        selected_endpoint_id="account-two",
    )

    assert descriptors == [selected]
    assert seen == [(
        "account-two",
        "https://provider.example/v1/chat/completions",
        "same-model",
        {"Authorization": "Bearer shared-key"},
        "alice",
    )]


@pytest.mark.asyncio
async def test_chat_stream_threads_form_endpoint_id_to_descriptor_builder(monkeypatch):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    seen = []

    def fake_descriptors(*args, selected_endpoint_id=None, **kwargs):
        seen.append(selected_endpoint_id)
        return [{
            "endpoint_id": selected_endpoint_id,
            "endpoint_label": "Selected endpoint",
            "endpoint_cost_tracked": True,
        }]

    monkeypatch.setattr(
        chat_routes,
        "build_foreground_route_descriptors",
        fake_descriptors,
    )
    request = _RouteRequest("chat")
    request._form["selected_endpoint_id"] = "account-two"

    response = await endpoint(request)
    async for _chunk in response.body_iterator:
        pass

    assert seen == ["account-two"]


@pytest.mark.asyncio
async def test_model_reconciliation_clears_stale_thinking_toggle(monkeypatch):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch,
        "agent",
        captured,
        session_model="qwen3-thinking",
    )

    def switch_to_grok(request, session, session_id, form_data, owner=None):
        session.model = "x-ai/grok-4.5"
        session.endpoint_url = "https://openrouter.ai/api/v1/chat/completions"

    monkeypatch.setattr(
        chat_routes,
        "_reconcile_selected_route_from_request",
        switch_to_grok,
    )
    request = _RouteRequest("agent")
    request._form["thinking_mode"] = "on"

    response = await endpoint(request)
    async for _chunk in response.body_iterator:
        pass

    assert captured["agent"]["primary"][1] == "x-ai/grok-4.5"
    assert captured["agent"]["thinking_mode"] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [None, "off", "on"])
async def test_stream_turns_ajax_thinking_off(monkeypatch, requested):
    """Without an explicit off, Ajax reasons by default and spends its reply budget on it."""
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, session_model="Ajax")
    request = _RouteRequest("agent")
    if requested:
        request._form["thinking_mode"] = requested

    response = await endpoint(request)
    async for _chunk in response.body_iterator:
        pass

    assert captured["agent"]["primary"][1] == "Ajax"
    assert captured["agent"]["thinking_mode"] == "off"


@pytest.mark.asyncio
async def test_nonstream_chat_turns_ajax_thinking_off(monkeypatch):
    modes = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner: {})

    async def fake_call(url, model, messages, **kwargs):
        modes.append((model, kwargs.get("thinking_mode")))
        return "answer"

    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch, model="Ajax")

    await endpoint(_RouteRequest("chat"), ChatRequest(message="hello", session="session-1"))

    assert modes == [("Ajax", "off")]


@pytest.mark.asyncio
async def test_nonstream_chat_threads_request_endpoint_id_to_descriptor_builder(
    monkeypatch,
):
    seen = []

    def fake_descriptors(*args, selected_endpoint_id=None, **kwargs):
        seen.append(selected_endpoint_id)
        return [{
            "endpoint_id": selected_endpoint_id,
            "endpoint_label": "Selected endpoint",
            "endpoint_cost_tracked": True,
        }]

    async def fake_call(url, model, messages, **kwargs):
        return "selected answer"

    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner: {},
    )
    monkeypatch.setattr(
        chat_routes,
        "build_foreground_route_descriptors",
        fake_descriptors,
    )
    monkeypatch.setattr(llm_core, "llm_call_async", fake_call)
    endpoint, _saved = _chat_endpoint(monkeypatch)

    await endpoint(
        _RouteRequest("chat"),
        ChatRequest(
            message="hello",
            session="session-1",
            selected_endpoint_id="account-two",
        ),
    )

    assert seen == ["account-two"]


def test_strict_policy_builds_only_the_selected_chat_candidate():
    candidates = build_foreground_model_candidates(
        "https://selected.example/v1",
        "selected-model",
        {"Authorization": "Bearer selected"},
        owner="alice",
        policy=ForegroundModelPolicy(),
    )

    assert candidates == [
        ("https://selected.example/v1", "selected-model", {"Authorization": "Bearer selected"})
    ]


def test_legacy_chat_resolver_is_disconnected():
    assert not hasattr(endpoint_resolver, "resolve_chat_fallback_candidates")


def test_retired_silent_endpoint_switcher_is_not_callable():
    assert not hasattr(chat_helpers, "try_fallback_endpoint")


@pytest.mark.parametrize(
    "prefs",
    [
        {},
        {"foreground_fallback_enabled": False, "foreground_model_fallbacks": [{"endpoint_id": "b", "model": "m"}]},
        {"foreground_fallback_enabled": "true", "foreground_model_fallbacks": [{"endpoint_id": "b", "model": "m"}]},
        {"foreground_fallback_enabled": True, "foreground_model_fallbacks": []},
        {"default_model_fallbacks": [{"endpoint_id": "legacy", "model": "legacy"}]},
    ],
)
def test_foreground_policy_fails_closed_without_explicit_complete_opt_in(monkeypatch, prefs):
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner=None: prefs)
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None: pytest.fail("disabled policy resolved fallback entries"),
    )

    assert resolve_foreground_model_policy("alice") == ForegroundModelPolicy()


def test_foreground_policy_resolves_ordered_owner_scoped_entries(monkeypatch):
    entries = [
        {"endpoint_id": f"ep-{i}", "model": f"model-{i}"}
        for i in range(MAX_FOREGROUND_FALLBACKS + 2)
    ]
    seen = {}
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": entries,
        },
    )

    def fake_resolve(resolved_entries, owner=None, *, require_exact_model=False):
        seen["entries"] = resolved_entries
        seen["owner"] = owner
        seen["require_exact_model"] = require_exact_model
        return [("https://backup.example/v1", "backup", {"Authorization": "secret"})]

    monkeypatch.setattr(foreground_model_routing, "resolve_fallback_entries", fake_resolve)

    policy = resolve_foreground_model_policy("alice")

    assert policy.enabled is True
    assert policy.fallback_candidates == (
        ("https://backup.example/v1", "backup", {"Authorization": "secret"}),
    )
    assert policy.eligible_statuses == FOREGROUND_AVAILABILITY_STATUSES
    assert policy.fallback_on_empty is False
    assert seen == {
        "entries": entries[:MAX_FOREGROUND_FALLBACKS],
        "owner": "alice",
        "require_exact_model": True,
    }


def test_foreground_policy_filters_allowed_models_before_maximum_slice(monkeypatch):
    disallowed = [
        {"endpoint_id": f"blocked-{i}", "model": f"blocked-model-{i}"}
        for i in range(MAX_FOREGROUND_FALLBACKS)
    ]
    allowed_entry = {"endpoint_id": "allowed", "model": "allowed-model"}
    seen = {}
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [*disallowed, allowed_entry],
        },
    )

    def fake_resolve(entries, owner=None, *, require_exact_model=False):
        seen["entries"] = entries
        return [("https://allowed.example/v1", "allowed-model", {})]

    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        fake_resolve,
    )

    policy = resolve_foreground_model_policy(
        "alice",
        allowed_models={"allowed-model"},
    )

    assert policy.enabled is True
    assert policy.fallback_candidates == (
        ("https://allowed.example/v1", "allowed-model", {}),
    )
    assert seen["entries"] == [allowed_entry]


def test_compatibility_resolver_keeps_descriptor_aligned_when_an_entry_is_skipped(
    monkeypatch,
):
    entries = [
        {"endpoint_id": "missing", "model": "missing-model"},
        {"endpoint_id": "backup", "model": "backup-model"},
    ]
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": entries,
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: [
            ("https://backup.example/v1", "backup-model", {})
        ],
    )

    policy = resolve_foreground_model_policy("alice")

    assert policy.fallback_candidates == (
        ("https://backup.example/v1", "backup-model", {}),
    )
    assert policy.fallback_descriptors[0]["endpoint_id"] == "backup"


def test_foreground_policy_loads_only_the_requested_users_preferences(monkeypatch):
    by_owner = {
        "alice": {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [{"endpoint_id": "alice-backup", "model": "alice-model"}],
        },
        "bob": {
            "foreground_fallback_enabled": False,
            "foreground_model_fallbacks": [{"endpoint_id": "bob-backup", "model": "bob-model"}],
        },
    }
    seen = []
    monkeypatch.setattr(foreground_model_routing, "_load_policy_preferences", lambda owner=None: by_owner[owner])

    def fake_resolve(entries, owner=None, *, require_exact_model=False):
        seen.append((entries, owner))
        assert require_exact_model is True
        return [(f"https://{owner}.example/v1", f"{owner}-model", {})]

    monkeypatch.setattr(foreground_model_routing, "resolve_fallback_entries", fake_resolve)

    assert resolve_foreground_model_policy("alice").enabled is True
    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()
    assert seen == [([{"endpoint_id": "alice-backup", "model": "alice-model"}], "alice")]


def test_named_owner_does_not_inherit_flat_single_user_fallback_consent(monkeypatch):
    monkeypatch.setattr(prefs_routes, "_load", lambda: {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "shared-backup", "model": "shared-model"},
        ],
    })
    monkeypatch.setattr(
        prefs_routes,
        "_load_for_user",
        lambda owner=None: pytest.fail("named foreground policy used flat compatibility loader"),
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("flat consent resolved candidate endpoints for bob"),
    )

    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()


def test_named_owner_unrelated_save_does_not_import_flat_fallback_consent(
    monkeypatch,
    tmp_path,
):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "single-user", "model": "single-model"},
        ],
        "default_model_fallbacks": [
            {"endpoint_id": "legacy", "model": "legacy-model"},
        ],
    }), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("Bob inherited flat fallback consent"),
    )

    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()
    bob = prefs_routes._load_for_user("bob")
    bob["theme"] = "dark"
    prefs_routes._save_for_user("bob", bob)

    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()
    raw = prefs_routes._load()
    assert raw["_users"]["bob"] == {"theme": "dark"}
    assert raw["default_model_fallbacks"][0]["endpoint_id"] == "legacy"


def test_startup_pref_migration_does_not_transfer_flat_fallback_consent(
    monkeypatch,
    tmp_path,
):
    database_file = tmp_path / "app.db"
    database_file.touch()
    (tmp_path / "auth.json").write_text(json.dumps({
        "users": {
            "alice": {"is_admin": True},
        },
    }), encoding="utf-8")
    prefs_file = tmp_path / "user_prefs.json"
    flat_fallbacks = [
        {"endpoint_id": "single-user", "model": "single-model"},
    ]
    legacy_fallbacks = [
        {"endpoint_id": "legacy", "model": "legacy-model"},
    ]
    prefs_file.write_text(json.dumps({
        "theme": "dark",
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": flat_fallbacks,
        "default_model_fallbacks": legacy_fallbacks,
    }), encoding="utf-8")
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite:///{database_file}")
    monkeypatch.setattr(database, "AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(database, "MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr(database, "USER_PREFS_FILE", str(prefs_file))
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail(
            "startup migration transferred flat fallback consent"
        ),
    )

    database._migrate_assign_legacy_owner()

    raw = json.loads(prefs_file.read_text(encoding="utf-8"))
    assert raw["foreground_fallback_enabled"] is True
    assert raw["foreground_model_fallbacks"] == flat_fallbacks
    assert raw["_users"]["alice"] == {
        "theme": "dark",
        "default_model_fallbacks": legacy_fallbacks,
    }
    assert resolve_foreground_model_policy("alice") == ForegroundModelPolicy()


def test_auth_disabled_write_in_multiuser_store_does_not_grant_named_consent(
    monkeypatch,
    tmp_path,
):
    prefs_file = tmp_path / "user_prefs.json"
    prefs_file.write_text(json.dumps({
        "_users": {
            "alice": {"theme": "dark"},
            "bob": {"theme": "light"},
        },
    }), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(prefs_file))
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail(
            "auth-disabled consent was written into a named owner"
        ),
    )

    ownerless = prefs_routes._load_for_user(None)
    ownerless["foreground_fallback_enabled"] = True
    ownerless["foreground_model_fallbacks"] = [
        {"endpoint_id": "single-user", "model": "single-model"},
    ]
    prefs_routes._save_for_user(None, ownerless)

    raw = prefs_routes._load()
    assert raw["foreground_fallback_enabled"] is True
    assert raw["foreground_model_fallbacks"][0]["endpoint_id"] == "single-user"
    assert raw["_users"]["alice"] == {"theme": "dark"}
    assert raw["_users"]["bob"] == {"theme": "light"}
    assert resolve_foreground_model_policy("alice") == ForegroundModelPolicy()
    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()


def test_named_owner_resolves_only_an_actual_scoped_preferences_dict(monkeypatch):
    entry = {"endpoint_id": "alice-backup", "model": "alice-model"}
    monkeypatch.setattr(prefs_routes, "_load", lambda: {
        "_users": {
            "alice": {
                "foreground_fallback_enabled": True,
                "foreground_model_fallbacks": [entry],
            },
            "bob": ["not", "a", "preferences", "dict"],
        },
    })
    seen = []
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: (
            seen.append((entries, owner, require_exact_model))
            or [("https://alice.example/v1", "alice-model", {})]
        ),
    )

    assert resolve_foreground_model_policy("alice").enabled is True
    assert resolve_foreground_model_policy("bob") == ForegroundModelPolicy()
    assert seen == [([entry], "alice", True)]


def test_auth_disabled_owner_none_preserves_flat_single_user_policy(monkeypatch):
    prefs = {
        "foreground_fallback_enabled": True,
        "foreground_model_fallbacks": [
            {"endpoint_id": "single-user-backup", "model": "backup-model"},
        ],
    }
    seen = []
    monkeypatch.setattr(prefs_routes, "_load_for_user", lambda owner=None: prefs)
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda entries, owner=None, require_exact_model=False: (
            seen.append((entries, owner, require_exact_model))
            or [("https://backup.example/v1", "backup-model", {})]
        ),
    )

    policy = resolve_foreground_model_policy(None)

    assert policy.enabled is True
    assert policy.fallback_candidates == (("https://backup.example/v1", "backup-model", {}),)
    assert seen == [(
        [{"endpoint_id": "single-user-backup", "model": "backup-model"}],
        None,
        True,
    )]


def test_foreground_policy_filters_models_outside_the_callers_allowlist(monkeypatch):
    seen = []
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "allowed", "model": "allowed-model"},
                {"endpoint_id": "blocked", "model": "blocked-model"},
            ],
        },
    )

    def fake_resolve(entries, owner=None, *, require_exact_model=False):
        seen.extend(entries)
        return [("https://allowed.example/v1", "allowed-model", {})]

    monkeypatch.setattr(foreground_model_routing, "resolve_fallback_entries", fake_resolve)

    policy = resolve_foreground_model_policy("alice", allowed_models={"allowed-model"})

    assert policy.enabled is True
    assert seen == [{"endpoint_id": "allowed", "model": "allowed-model"}]


def test_foreground_policy_is_strict_when_all_fallbacks_are_disallowed(monkeypatch):
    monkeypatch.setattr(
        foreground_model_routing,
        "_load_policy_preferences",
        lambda owner=None: {
            "foreground_fallback_enabled": True,
            "foreground_model_fallbacks": [
                {"endpoint_id": "blocked", "model": "blocked-model"},
            ],
        },
    )
    monkeypatch.setattr(
        foreground_model_routing,
        "resolve_fallback_entries",
        lambda *args, **kwargs: pytest.fail("disallowed entry reached credential resolution"),
    )

    assert resolve_foreground_model_policy(
        "alice",
        allowed_models={"selected-model"},
    ) == ForegroundModelPolicy()


def test_utility_resolver_does_not_inherit_legacy_chat_fallbacks(monkeypatch):
    seen_keys = []

    def fake_resolve(setting_key, owner=None):
        seen_keys.append((setting_key, owner))
        return [("https://utility.example/v1", "utility-model", {})]

    monkeypatch.setattr(endpoint_resolver, "_resolve_fallback_candidates", fake_resolve)

    assert endpoint_resolver.resolve_utility_fallback_candidates(owner="alice") == [
        ("https://utility.example/v1", "utility-model", {})
    ]
    assert seen_keys == [("utility_model_fallbacks", "alice")]


async def test_agent_stream_attributes_model_response_reference_to_round(monkeypatch, security_admin):
    from tests.test_canonical_execution_candidate import call, event, frames, request, run, script

    source = security_admin / "input.txt"
    source.write_text("status")
    ref = {"type": "model_response_ref", "response_id": "response-neutral-1", "model": "policy-model"}
    script(monkeypatch, [
        frames(call(arguments={"path": str(source)})),
        [event({**ref, "round": 99}), *frames(answer="Complete.")],
    ])
    _, events = await run(request(security_admin, "main"))
    assert [item for item in events if item.get("type") == "model_response_ref"] == [{**ref, "round": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored,requested", [(True, False), (False, True)])
async def test_nonstream_rejects_incognito_before_context(monkeypatch, stored, requested):
    endpoint, saved = _chat_endpoint(monkeypatch, session_incognito=stored)
    monkeypatch.setattr(chat_routes, "build_chat_context", lambda *a, **kw: pytest.fail("built context"))
    with pytest.raises(HTTPException) as error:
        await endpoint(_RouteRequest("chat"), ChatRequest(
            message="hello", session="session-1", incognito=requested,
        ))
    assert error.value.status_code == 400
    assert "/api/chat_stream" in error.value.detail
    assert not saved


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_agent_uses_only_ephemeral_incognito_history(monkeypatch, stored):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, capture_context=True, session_incognito=stored,
        session_history=[{"role": "user", "content": "regular conversation"}],
    )
    monkeypatch.setattr(chat_helpers, "_INCOGNITO_CONTEXTS", {})
    chat_helpers._append_incognito_message("session-1", "user", "Remember ticket A7")
    chat_helpers._append_incognito_message("session-1", "assistant", "OK")
    request = _RouteRequest("agent")
    request._form["incognito"] = "false" if stored else "true"
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    assert captured["build_context"]["incognito"] is True
    assert [m["content"] for m in captured["agent_history"]] == ["Remember ticket A7", "OK"]
    assert not captured.get("added_messages")


@pytest.mark.asyncio
@pytest.mark.parametrize("message,blocked", [("Hi!", True), ("Sup", True), ("Hi, search for tulips", False)])
async def test_ajax_greeting_tool_policy(monkeypatch, message, blocked):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, session_model="Ajax", capture_context=True)
    request = _RouteRequest("agent")
    request._form.update(message=message, compare_mode="false")
    monkeypatch.setattr(chat_routes, "coerce_message_and_session", lambda *a, **kw: (message, "session-1"))
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass
    assert captured["tool_policy"].block_all_tool_calls is blocked
    if blocked:
        assert not captured["contract"].offered
