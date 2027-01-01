"""Regression for idle UI polls that must not count as foreground activity."""

from src.interactive_gate import should_track_interactive_request


def test_email_unread_state_is_passive_like_urgency_state():
    assert should_track_interactive_request("/api/email/urgency-state") is False
    assert should_track_interactive_request("/api/email/unread-state") is False


def test_task_notification_logs_are_passive():
    assert should_track_interactive_request("/api/tasks/notification-logs", "GET") is False
    assert should_track_interactive_request("/api/tasks/notification-logs", "POST") is False


def test_real_interactive_paths_still_tracked():
    assert should_track_interactive_request("/api/chat_stream") is True
    assert should_track_interactive_request("/api/email/messages") is True
    assert should_track_interactive_request("/api/tasks", method="POST") is True


def test_options_never_tracked():
    assert should_track_interactive_request("/api/email/unread-state", method="OPTIONS") is False
    assert should_track_interactive_request("/api/chat_stream", method="OPTIONS") is False


def test_foreground_gate_uses_shared_http_and_detached_stream_state(monkeypatch):
    from types import SimpleNamespace
    from routes import chat_routes
    from src import agent_runs, interactive_gate

    monkeypatch.setattr(agent_runs, "_RUNS", {})
    assert interactive_gate._has_active_chat_stream() is False
    monkeypatch.setitem(chat_routes._active_streams, "live-http", {"status": "streaming"})
    assert interactive_gate._has_active_chat_stream() is True
    chat_routes._active_streams.pop("live-http")
    agent_runs._RUNS["detached"] = SimpleNamespace(status="running")
    assert interactive_gate._has_active_chat_stream() is True
    agent_runs._RUNS["detached"].status = "done"
    assert interactive_gate._has_active_chat_stream() is False
