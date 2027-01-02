"""Regression tests for persisted tool-history accounting in session context routes.

Covers issue #7702: GET /api/session/{session_id}/context (and the manual
/api/session/{session_id}/compact stats in routes/history/history_routes.py)
must use the same tool-history-aware token estimator as maybe_compact() so
tool-heavy agent chats are not severely under-reported in the Chat Context UI.
"""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.models import ChatMessage
import routes.history_routes as history_routes
from src.context_compactor import estimate_message_tokens
from src.model_context import estimate_tokens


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


class _FakeSession:
    id = "session-ctx-1"
    name = "Tool Context Session"
    endpoint_url = "http://127.0.0.1:8086/v1"
    model = "test-model"
    headers = {}
    owner = "local"
    temperature_override = None
    max_tokens_override = None
    thinking_mode = "off"
    memory_extraction_enabled = True
    memory_injection_enabled = True
    skill_injection_enabled = True

    def __init__(self, history):
        self.history = list(history)
        self.message_count = len(self.history)

    def get_context_messages(self):
        return [
            msg.to_dict() if isinstance(msg, ChatMessage) else msg
            for msg in self.history
            if (getattr(msg, "metadata", None) or {}).get("source") != "slash"
        ]


class _FakeSessionManager:
    def __init__(self, session):
        self.session = session
        self.saved = False

    def get_session(self, session_id):
        if session_id != self.session.id:
            raise KeyError(session_id)
        return self.session

    def save_sessions(self):
        self.saved = True


def _make_tool_events(count: int, body: str = "architecture evidence line ") -> list[dict]:
    payload = body * 60
    return [
        {
            "tool": "bash",
            "native_call": {
                "id": f"call_{i}",
                "name": "bash",
                "arguments": f'{{"command": "cat file_{i}.py"}}',
            },
            "native_result": {"content": payload, "arms_gate": False},
            "output": payload,
            "round": i + 1,
        }
        for i in range(count)
    ]


def _build_client(monkeypatch, history, *, context_length=16384, auto_threshold=85):
    import src.context_compactor as cc
    import src.model_context as mc
    import src.model_customization as cust

    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda *a, **k: None)
    monkeypatch.setattr(mc, "get_context_length", lambda *a, **k: context_length)
    monkeypatch.setattr(cc, "auto_compact_threshold_percent", lambda: auto_threshold)
    monkeypatch.setattr(cust, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(cust, "resolve_temperature", lambda *a, **k: 1.0)

    session = _FakeSession(history)
    manager = _FakeSessionManager(session)
    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(manager))
    return TestClient(app), session, manager


def test_session_context_includes_persisted_tool_events(monkeypatch):
    history = [
        ChatMessage("user", "Inspect the repository architecture."),
        ChatMessage(
            "assistant",
            "Reached the step limit (20) before I had an answer. The results so far are kept in this chat.",
            metadata={"tool_events": _make_tool_events(20)},
        ),
    ]
    client, session, _ = _build_client(monkeypatch, history, context_length=10000, auto_threshold=85)

    resp = client.get(f"/api/session/{session.id}/context")
    assert resp.status_code == 200
    body = resp.json()

    ctx_msgs = session.get_context_messages()
    prose_only = estimate_tokens(ctx_msgs)
    expected = estimate_message_tokens(ctx_msgs)

    assert expected > prose_only + 5000
    assert body["used_tokens"] == expected
    assert body["context_percent"] == round((expected / 10000) * 100, 1)
    assert body["should_compact"] is (body["context_percent"] >= 85)


def test_session_context_includes_clean_v3_turn_trace(monkeypatch):
    large_output = "search finding detail " * 80
    history = [
        ChatMessage("user", "Summarize the findings."),
        ChatMessage(
            "assistant",
            "Done.",
            metadata={
                "clean_v3_turn": [
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_v3_1",
                                "type": "function",
                                "function": {"name": "web_search", "arguments": '{"query": "odysseus"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_v3_1",
                        "content": large_output,
                    },
                    {"role": "assistant", "content": "Done."},
                ]
            },
        ),
    ]
    client, session, _ = _build_client(monkeypatch, history, context_length=16384)

    resp = client.get(f"/api/session/{session.id}/context")
    assert resp.status_code == 200
    body = resp.json()

    ctx_msgs = session.get_context_messages()
    assert body["used_tokens"] == estimate_message_tokens(ctx_msgs)
    assert body["used_tokens"] > estimate_tokens(ctx_msgs) + 300


def test_session_context_matches_prose_estimate_without_tool_events(monkeypatch):
    history = [
        ChatMessage("user", "Hello there!"),
        ChatMessage("assistant", "Hi! How can I help you today?"),
    ]
    client, session, _ = _build_client(monkeypatch, history, context_length=32768)

    resp = client.get(f"/api/session/{session.id}/context")
    assert resp.status_code == 200
    body = resp.json()

    ctx_msgs = session.get_context_messages()
    assert body["used_tokens"] == estimate_tokens(ctx_msgs)
    assert body["used_tokens"] == estimate_message_tokens(ctx_msgs)


def test_history_compact_stats_reflect_persisted_tool_events(monkeypatch):
    import src.agent_runs as agent_runs
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core
    import src.model_context as mc

    async def fake_llm_call_async(*args, **kwargs):
        return "Compact summary of earlier tool work."

    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda *a, **k: None)
    monkeypatch.setattr(history_routes, "SessionLocal", lambda: _FakeDb())
    monkeypatch.setattr(agent_runs, "is_active", lambda sid: False)
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda *a, **k: (None, None, {}))
    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm_call_async)
    monkeypatch.setattr(mc, "get_context_length", lambda *a, **k: 20000)

    # First two messages are older (compacted away); last 4 messages are kept verbatim.
    history = [
        ChatMessage("user", "Initial heavy investigation."),
        ChatMessage(
            "assistant",
            "Reached the step limit (20) before I had an answer.",
            metadata={"tool_events": _make_tool_events(12)},
        ),
        ChatMessage("user", "Follow-up 1"),
        ChatMessage("assistant", "Short reply 1"),
        ChatMessage("user", "Follow-up 2"),
        ChatMessage("assistant", "Short reply 2"),
    ]
    session = _FakeSession(history)
    expected_before_tokens = estimate_message_tokens(session.get_context_messages())
    expected_before_pct = round((expected_before_tokens / 20000) * 100, 1)

    manager = _FakeSessionManager(session)
    app = FastAPI()
    app.include_router(history_routes.setup_history_routes(manager))

    resp = TestClient(app).post(f"/api/session/{session.id}/compact")
    assert resp.status_code == 200
    body = resp.json()

    expected_after_tokens = estimate_message_tokens(session.get_context_messages())
    expected_after_pct = round((expected_after_tokens / 20000) * 100, 1)

    assert expected_before_pct > 20.0
    assert body["before"] == expected_before_pct
    assert body["after"] == expected_after_pct
    assert body["after"] < body["before"]
