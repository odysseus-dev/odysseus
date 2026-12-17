"""An exact approval cannot restore a backend removed from child authority."""
from dataclasses import replace

import pytest

from src.agent_runtime.authority import OperationGrant, RequestAuthority, bind_request_authority
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from tests.approval_security_helpers import security_admin  # noqa: F401


@pytest.mark.parametrize("with_approval", [False, True])
@pytest.mark.parametrize("removed", [False, True])
async def test_inherited_native_backend_revocation_blocks_before_effect(security_admin, with_approval, removed):
    tmp_path = security_admin
    authority = RequestAuthority("backend-ceiling", "alice", "thread", str(tmp_path),
                                 (OperationGrant("write_file"),))
    content = "effect.txt\nprotected"
    store = ToolApprovalStore()
    pending = store.create(owner="alice", session_id="thread", origin_run_id="run",
        tool_name="write_file", content=content, workspace=str(tmp_path), request_authority=authority,
        external_untrusted_context_seen=True, capabilities=capabilities_for_action("write_file", content))
    exact = store.consume(pending.approval_id, decision="approve", owner="alice", session_id="thread",
                          allow_continuation=False) if with_approval else None
    assert pending.backend_operation is not None and pending.resource_operation is not None
    child = authority.intersect(replace(authority, backend_resources=()) if removed else replace(authority))
    assert child.inherited
    assert bool(child.backend_resources) is not removed
    assert child.grants == authority.grants and child.resource_roots == authority.resource_roots
    with bind_request_authority(child):
        _, result = await execute_tool_block(ToolBlock("write_file", content), owner="alice",
            session_id="thread", workspace=str(tmp_path), request_authority=child, exact_approval=exact,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=with_approval))
    if removed:
        assert result.get("blocked") is True, result
        assert result.get("failure_kind") == "resource_identity_denied", result
        assert exact is None or not exact._claimed
        assert not (tmp_path / "effect.txt").exists()
    else:
        assert result.get("exit_code") == 0, result
        assert exact is None or exact._claimed
        assert (tmp_path / "effect.txt").read_text().strip() == "protected"
