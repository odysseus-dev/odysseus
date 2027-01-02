from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from core.models import ChatMessage
import routes.history_routes as history_routes
import routes.session_routes as session_routes


class _FakeQuery:
    def __init__(self, rows=None, first_row=None):
        self._rows = rows or []
        self._first_row = first_row

    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._first_row


class _FakeDb:
    def __init__(self):
        self.added = []
        self.deleted = []
        self.session_row = SimpleNamespace(message_count=0, updated_at=None)

    def query(self, model):
        if model is history_routes.DbSession:
            return _FakeQuery(first_row=self.session_row)
        return _FakeQuery(rows=[])

    def add(self, row):
        self.added.append(row)

    def delete(self, row):
        self.deleted.append(row)

    def commit(self):
        pass

    def close(self):
        pass


class _FakeSessionManager:
    def __init__(self, session):
        self.session = session
        self.saved = False
        self.replaced_messages = None

    def get_session(self, session_id):
        if session_id != self.session.id:
            raise KeyError(session_id)
        return self.session

    def save_sessions(self):
        self.saved = True

    def replace_messages(self, session_id, messages):
        if session_id != self.session.id:
            return False
        self.replaced_messages = list(messages)
        self.session.history = list(messages)
        self.session.message_count = len(messages)
        return True


class _FakeSession:
    id = "session-1"
    name = "Tool session"
    endpoint_url = "http://example.test/v1"
    model = "test-model"
    headers = {}
    owner = "session-owner"

    def __init__(self, history):
        self.history = history
        self.message_count = len(history)

    def get_context_messages(self):
        return [
            msg.to_dict() if isinstance(msg, ChatMessage) else msg
            for msg in self.history
        ]


def _compact_prompt_for(monkeypatch, history):
    captured = {}

    async def fake_llm_call_async(endpoint_url, model, messages, **kwargs):
        captured["messages"] = messages
        return "Summary text"

    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda request, session_id: None)
    monkeypatch.setattr(history_routes, "SessionLocal", lambda: _FakeDb())

    import src.agent_runs as agent_runs
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core
    import src.model_context as model_context

    monkeypatch.setattr(agent_runs, "is_active", lambda session_id: False)
    def fake_resolve_endpoint(kind, owner=None, **kwargs):
        captured.setdefault("resolve_calls", []).append((kind, owner))
        if "fallback_url" in kwargs:
            captured.setdefault("fallback_calls", []).append(
                (kind, owner, kwargs)
            )
        return None, None, {}

    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", fake_resolve_endpoint)
    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm_call_async)
    monkeypatch.setattr(model_context, "estimate_tokens", lambda messages: 100)
    monkeypatch.setattr(model_context, "get_context_length", lambda endpoint_url, model: 1000)

    session = _FakeSession(history)
    manager = _FakeSessionManager(session)
    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(manager))

    response = TestClient(app).post("/api/session/session-1/compact")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert manager.saved is True
    assert any(
        kind == "utility"
        and kwargs.get("fallback_url") == session.endpoint_url
        and kwargs.get("fallback_model") == session.model
        and kwargs.get("fallback_headers") == session.headers
        for kind, _owner, kwargs in captured.get("fallback_calls", [])
    )
    return captured["messages"][1]["content"]


def _registered_compact_response(monkeypatch, history, active_run=False):
    captured = {}

    async def fake_llm_call_async(endpoint_url, model, messages, **kwargs):
        captured["messages"] = messages
        return "Summary text"

    monkeypatch.setattr(
        session_routes,
        "router",
        APIRouter(prefix="/api", tags=["sessions"]),
    )
    monkeypatch.setattr(session_routes, "_verify_session_owner", lambda request, session_id: None)
    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda request, session_id: None)
    monkeypatch.setattr(history_routes, "SessionLocal", lambda: _FakeDb())

    import src.agent_runs as agent_runs
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core

    monkeypatch.setattr(agent_runs, "is_active", lambda session_id: active_run)
    def fake_resolve_endpoint(kind, owner=None, **kwargs):
        captured.setdefault("resolve_calls", []).append((kind, owner))
        if "fallback_url" in kwargs:
            captured.setdefault("fallback_calls", []).append(
                (kind, owner, kwargs)
            )
        return None, None, {}

    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", fake_resolve_endpoint)
    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm_call_async)

    session = _FakeSession(history)
    manager = _FakeSessionManager(session)
    app = FastAPI()
    app.include_router(session_routes.setup_session_routes(manager, {}))
    app.include_router(history_routes.setup_history_routes(manager))

    response = TestClient(app).post("/api/session/session-1/compact")
    return response, captured, manager


def test_manual_compact_tolerates_chatmessage_with_none_content(monkeypatch):
    compact_prompt = _compact_prompt_for(
        monkeypatch,
        [
            ChatMessage(role="user", content="start"),
            ChatMessage(role="assistant", content=None),
            ChatMessage(role="tool", content="tool result"),
            ChatMessage(role="assistant", content="done"),
            ChatMessage(role="user", content="next"),
            ChatMessage(role="assistant", content="final"),
        ],
    )
    assert "ASSISTANT: None" not in compact_prompt
    assert "ASSISTANT: " in compact_prompt


def test_manual_compact_tolerates_dict_message_with_none_content(monkeypatch):
    compact_prompt = _compact_prompt_for(
        monkeypatch,
        [
            {"role": "user", "content": "start"},
            {"role": "assistant", "content": None},
            ChatMessage(role="tool", content="tool result"),
            ChatMessage(role="assistant", content="done"),
            ChatMessage(role="user", content="next"),
            ChatMessage(role="assistant", content="final"),
        ],
    )
    assert "ASSISTANT: None" not in compact_prompt
    assert "ASSISTANT: " in compact_prompt


def test_manual_compact_refuses_a_model_that_the_owner_may_not_use(monkeypatch):
    """The refusal arrives as such and the chat stays as it was."""
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core
    import src.model_context as model_context

    async def no_call(*args, **kwargs):
        raise AssertionError("no model may be asked")

    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda request, session_id: None)
    monkeypatch.setattr("src.auth_helpers.effective_user", lambda request: "bob")
    monkeypatch.setattr("src.model_policy.allowed_models_for_owner",
                        lambda owner, auth_manager=None: frozenset({"cheap-mini"}))
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda *args, **kwargs: (None, None, None))
    monkeypatch.setattr(llm_core, "llm_call_async", no_call)
    monkeypatch.setattr(model_context, "get_context_length", lambda endpoint_url, model: 1000)
    history = [ChatMessage(role="user", content=f"Question {number}") for number in range(8)]
    manager = _FakeSessionManager(_FakeSession(list(history)))
    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(manager))

    response = TestClient(app).post("/api/session/session-1/compact")

    assert response.status_code == 403
    assert response.json()["detail"] == "Your account is not allowed to use model 'test-model'."
    assert manager.session.history == history
    assert manager.saved is False


def test_registered_manual_compact_route_tolerates_none_content(monkeypatch):
    response, captured, manager = _registered_compact_response(
        monkeypatch,
        [
            ChatMessage(role="user", content="start"),
            ChatMessage(role="assistant", content=None),
            ChatMessage(role="tool", content="tool result"),
            ChatMessage(role="assistant", content="done"),
            ChatMessage(role="user", content="next"),
            ChatMessage(role="assistant", content="final"),
        ],
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    compact_prompt = captured["messages"][1]["content"]
    assert "ASSISTANT: None" not in compact_prompt
    assert "ASSISTANT: " in compact_prompt
    assert manager.replaced_messages is not None


def test_registered_manual_compact_route_uses_session_owner(monkeypatch):
    response, captured, manager = _registered_compact_response(
        monkeypatch,
        [
            ChatMessage(role="user", content="start"),
            ChatMessage(role="assistant", content="tool call"),
            ChatMessage(role="tool", content="tool result"),
            ChatMessage(role="assistant", content="done"),
            ChatMessage(role="user", content="next"),
            ChatMessage(role="assistant", content="final"),
        ],
    )

    assert response.status_code == 200
    assert manager.replaced_messages is not None
    assert ("utility", "session-owner") in captured["resolve_calls"]
    assert any(
        kind == "utility"
        and owner == "session-owner"
        and kwargs.get("fallback_url") == manager.session.endpoint_url
        and kwargs.get("fallback_model") == manager.session.model
        and kwargs.get("fallback_headers") == manager.session.headers
        for kind, owner, kwargs in captured.get("fallback_calls", [])
    )


def test_compacting_a_discuss_chat_keeps_its_report(monkeypatch):
    text = "=== REPORT ===\n" + "finding " * 1000
    report = ChatMessage("system", text, metadata={"research_spinoff_from": "rp-1"})
    turns = [ChatMessage(role, f"{role} {number}") for number in range(5) for role in ("user", "assistant")]
    response, captured, manager = _registered_compact_response(monkeypatch, [report, *turns])

    assert response.status_code == 200
    kept_report, summary, *recent = manager.replaced_messages
    assert kept_report is report and report.content == text
    assert summary.metadata["compacted"] is True
    assert recent == turns[-4:]
    assert "REPORT" not in captured["messages"][1]["content"]


def test_registered_manual_compact_route_rejects_active_agent_run(monkeypatch):
    response, captured, manager = _registered_compact_response(
        monkeypatch,
        [
            ChatMessage(role="user", content="start"),
            ChatMessage(role="assistant", content="tool call"),
            ChatMessage(role="tool", content="tool result"),
            ChatMessage(role="assistant", content="done"),
            ChatMessage(role="user", content="next"),
            ChatMessage(role="assistant", content="final"),
        ],
        active_run=True,
    )

    assert response.status_code == 409
    assert "active run" in response.text
    assert captured == {}
    assert manager.replaced_messages is None


@pytest.mark.parametrize("routes", ["session", "history"])
@pytest.mark.parametrize("model, status, detail", [
    ("", 400, "No model configured for compaction"), ("big-model", 403, "not allowed to use model 'big-model'"),
])
def test_compacting_without_a_model_is_no_question_of_permission(monkeypatch, routes, model, status, detail):
    import src.agent_runs as agent_runs
    import src.endpoint_resolver as endpoint_resolver
    import src.model_context as model_context
    import src.model_policy as model_policy

    module = session_routes if routes == "session" else history_routes
    monkeypatch.setattr(session_routes, "router", APIRouter(prefix="/api", tags=["sessions"]))
    monkeypatch.setattr(module, "_verify_session_owner", lambda request, session_id: None)
    monkeypatch.setattr(agent_runs, "is_active", lambda session_id: False)
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda *args, **kwargs: (None, None, {}))
    monkeypatch.setattr(model_context, "get_context_length", lambda endpoint_url, model: 1000)
    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda owner, **kwargs: ["cheap-model"])

    session = _FakeSession([ChatMessage("user", f"Message {number}") for number in range(8)])
    session.model = model
    manager = _FakeSessionManager(session)
    app = FastAPI()
    app.include_router(session_routes.setup_session_routes(manager, {}) if routes == "session"
                       else history_routes.setup_history_routes(manager))
    response = TestClient(app).post("/api/session/session-1/compact")
    assert response.status_code == status and detail in response.json()["detail"]
