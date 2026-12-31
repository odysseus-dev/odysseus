import json
from dataclasses import replace

from src.agent_runtime.authority import (
    RequestAuthority,
    _refresh_task_mcp_identities,
    restore_task_authority,
)
from src.agent_runtime.resources import ExternalResource


def _mcp_resource(incarnation, *, tool="mcp__email__search_emails", owner=""):
    return ExternalResource(
        "mcp",
        "stdio:email",
        "email",
        tool,
        incarnation,
        owner=owner,
    )


class _FakeManager:
    def __init__(self, resource):
        self.resource = resource
        self.calls = []

    def resource_identity(self, qualified_name):
        self.calls.append(qualified_name)
        return self.resource


def _authority_with(resource, *, owner="alice"):
    return replace(
        RequestAuthority.empty(owner=owner),
        backend_resources=(resource,),
    )


def test_restore_task_authority_refreshes_mcp_incarnation(monkeypatch):
    sealed = _mcp_resource("sealed-incarnation")
    current = _mcp_resource("current-incarnation")
    manager = _FakeManager(current)
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: manager)
    snapshot = json.dumps({
        "task_input": ["monitor inbox", "llm", None],
        "authority": _authority_with(sealed).to_dict(),
    })

    restored = restore_task_authority(
        snapshot,
        "monitor inbox",
        "llm",
        None,
        owner="alice",
        session_id="session-1",
    )

    assert manager.calls == ["mcp__email__search_emails"]
    assert restored.backend_resources[0].incarnation == "current-incarnation"
    assert restored.backend_resources[0].tool_id == sealed.tool_id
    assert restored.backend_resources[0].endpoint_id == sealed.endpoint_id
    assert restored.owner == "alice"
    assert restored.inherited is True


def test_refresh_keeps_sealed_resource_when_stable_scope_differs(monkeypatch):
    sealed = _mcp_resource("sealed-incarnation")
    current = _mcp_resource("current-incarnation", tool="mcp__email__read_email")
    monkeypatch.setattr(
        "src.tool_utils.get_mcp_manager",
        lambda: _FakeManager(current),
    )

    refreshed = _refresh_task_mcp_identities(_authority_with(sealed))

    assert refreshed.backend_resources[0].incarnation == "sealed-incarnation"


def test_refresh_rejects_resource_owned_by_someone_else(monkeypatch):
    sealed = _mcp_resource("sealed-incarnation")
    current = _mcp_resource("current-incarnation", owner="mallory")
    monkeypatch.setattr(
        "src.tool_utils.get_mcp_manager",
        lambda: _FakeManager(current),
    )

    refreshed = _refresh_task_mcp_identities(_authority_with(sealed))

    assert refreshed.backend_resources[0].incarnation == "sealed-incarnation"


def test_heartbeat_route_stops_only_the_tasks_of_its_own_user():
    src = open("app.py", encoding="utf-8").read()
    start = src.index("async def activity_heartbeat")
    block = src[start:start + 1200]

    assert "mark_browser_activity()" in block
    # Whoever uses the app comes first, but only their own tasks make way.
    assert "maybe_stop_background_tasks_for_heartbeat(partial(_stop_own_background_tasks, request))" in block
    assert "stop_background_tasks_for_foreground" not in block


def test_foreground_middleware_only_tracks_activity():
    src = open("app.py", encoding="utf-8").read()
    start = src.index("class _InteractiveActivityMiddleware")
    block = src[start:start + 1200]

    assert "track_interactive_request(path, request.method)" in block
    assert "stop_background_tasks_for_foreground" not in block
