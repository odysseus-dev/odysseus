"""Scheduled tasks keep the backend scope approved at admission."""
import json

import pytest

from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority, restore_task_authority
from src.agent_runtime.remote_resources import bind_backend_for_operation
from src.agent_runtime.resources import ResourceIdentityError
from src.mcp_manager import McpManager
from tests.test_remote_resource_identity import connect


@pytest.mark.parametrize("inherited, changed_path, legacy", [
    (True, True, False), (False, True, False),
    (True, False, False), (False, False, False), (False, False, True),
])
def test_task_restore_only_refreshes_direct_unchanged_mcp_backend(
    monkeypatch, inherited, changed_path, legacy
):
    mcp_manager = McpManager()
    monkeypatch.setattr("src.tool_execution.get_mcp_manager", lambda: mcp_manager)
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: mcp_manager)
    monkeypatch.setattr("src.tool_utils.load_mcp_disabled_map", lambda: {})
    connect(mcp_manager, url="https://example.test/first")
    tool = "mcp__alpha__read"
    original = RequestAuthority("request", "alice", "chat", "", (OperationGrant(tool),), inherited=inherited)
    document = original.to_dict()
    if legacy:
        document["backend_resources"][0].pop("configuration_id", None)
    snapshot = json.dumps({"task_input": ["read", "llm", None], "authority": document})

    def restore():
        return restore_task_authority(snapshot, "read", "llm", None, owner="alice", session_id="run")

    operation = ExactOperation.normalize(tool, "{}")
    if not legacy:
        assert bind_backend_for_operation(restore(), operation).resource == original.backend_resources[0]
    connect(mcp_manager, url="https://example.test/second" if changed_path else "https://example.test/first")
    restored = restore()
    assert restored.permits(operation)
    if inherited or changed_path or legacy:
        with pytest.raises(ResourceIdentityError):
            bind_backend_for_operation(restored, operation)
    else:
        assert bind_backend_for_operation(restored, operation).resource == mcp_manager.resource_identity(tool)
