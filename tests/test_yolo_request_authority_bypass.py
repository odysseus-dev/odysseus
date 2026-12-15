"""YOLO mode (tool_approval_mode=off) must bypass the request-authority gate.

Issue #7451: when an operator sets tool_approval_mode=off the agent should be
able to run any tool, not just the ones semantically implied by the user's
request text. The request-authority semantic-intent check is an anti-prompt-
injection defence; explicitly disabling approval mode is a deliberate operator
choice to remove that barrier. Explicit disables (block_all, disabled_tools,
disable_mcp) are still enforced.
"""
import pytest
from unittest.mock import AsyncMock

from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_types import ToolBlock


def _authority(*tools, owner="alice", session_id="s", workspace=""):
    return RequestAuthority(
        "yolo-test-request",
        owner,
        session_id,
        workspace,
        tuple(OperationGrant(tool) for tool in tools),
    )


# manage_tasks is used throughout because it requires no sealed workspace or
# launch scope, keeping these tests focused purely on the authority gate.


@pytest.mark.asyncio
async def test_yolo_mode_bypasses_request_authority_semantic_gate(monkeypatch):
    """With approval_gate_bypassed=True and tool_approval_mode=off, a tool that
    is NOT in the authority grants must still be allowed through."""
    import src.tool_execution as execution
    import src.settings as settings_mod

    implementation = AsyncMock(return_value=("manage_tasks", {"exit_code": 0}))
    monkeypatch.setattr(execution, "_execute_tool_block_impl", implementation)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: "off" if key == "tool_approval_mode" else default,
    )

    # Authority grants only "transcribe_media", not "manage_tasks".
    auth = _authority("transcribe_media")
    security_context = ToolRunSecurityContext(
        external_untrusted_context_seen=False,
        approval_gate_bypassed=True,
    )

    _, result = await execution.execute_tool_block(
        ToolBlock("manage_tasks", '{"action":"list"}'),
        owner="alice",
        session_id="s",
        workspace="",
        security_context=security_context,
        request_authority=auth,
    )

    assert result["exit_code"] == 0, (
        "YOLO mode must let through tools not in the authority grants"
    )
    implementation.assert_awaited_once()


@pytest.mark.asyncio
async def test_yolo_mode_still_blocks_explicitly_disabled_tools(monkeypatch):
    """Even with YOLO mode active, tools in disabled_tools must remain blocked."""
    import src.tool_execution as execution
    import src.settings as settings_mod

    implementation = AsyncMock(return_value=("manage_tasks", {"exit_code": 0}))
    monkeypatch.setattr(execution, "_execute_tool_block_impl", implementation)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: "off" if key == "tool_approval_mode" else default,
    )

    # Authority grants "manage_tasks" but it is in disabled_tools.
    auth = _authority("manage_tasks")
    security_context = ToolRunSecurityContext(
        external_untrusted_context_seen=False,
        approval_gate_bypassed=True,
    )

    _, result = await execution.execute_tool_block(
        ToolBlock("manage_tasks", '{"action":"list"}'),
        owner="alice",
        session_id="s",
        workspace="",
        disabled_tools={"manage_tasks"},
        security_context=security_context,
        request_authority=auth,
    )

    assert result["blocked"] is True, (
        "disabled_tools must still be blocked even in YOLO mode"
    )
    assert result["failure_kind"] == "request_authority_denied"
    implementation.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_yolo_mode_still_enforces_request_authority(monkeypatch):
    """When tool_approval_mode=ask (default), the semantic gate must still block
    tools not in the authority grants even if approval_gate_bypassed is False."""
    import src.tool_execution as execution
    import src.settings as settings_mod

    implementation = AsyncMock(return_value=("manage_tasks", {"exit_code": 0}))
    monkeypatch.setattr(execution, "_execute_tool_block_impl", implementation)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: "ask" if key == "tool_approval_mode" else default,
    )

    # Authority grants only "transcribe_media", not "manage_tasks".
    auth = _authority("transcribe_media")
    security_context = ToolRunSecurityContext(
        external_untrusted_context_seen=False,
        approval_gate_bypassed=False,
    )

    _, result = await execution.execute_tool_block(
        ToolBlock("manage_tasks", '{"action":"list"}'),
        owner="alice",
        session_id="s",
        workspace="",
        security_context=security_context,
        request_authority=auth,
    )

    assert result["blocked"] is True, (
        "Without YOLO mode the request authority gate must still block out-of-scope tools"
    )
    assert result["failure_kind"] == "request_authority_denied"
    implementation.assert_not_awaited()
