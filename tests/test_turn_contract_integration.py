"""Exercise contract enforcement through the real generator and dispatcher."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from tests.runtime_evidence_helpers import server_authorized_executor


@pytest.fixture(autouse=True)
def standalone_dispatch_authority(monkeypatch):
    from src import tool_execution
    monkeypatch.setattr(tool_execution, "execute_tool_block",
                        server_authorized_executor(tool_execution.execute_tool_block))

from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.tool_types import ToolBlock
from src.turn_contract import (
    active_turn_contract, bind_turn_contract, resolve_turn_contract, with_turn_contract,
)


def contract(capabilities, **kwargs):
    return resolve_turn_contract(
        capabilities=capabilities, schemas=FUNCTION_TOOL_SCHEMAS,
        policy=kwargs.pop("policy", ToolPolicy()), **kwargs,
    )


@pytest.fixture
def forbidden_inference_and_execution(monkeypatch):
    from src import agent_loop, tool_execution

    spies = []
    for module, name in (
        (agent_loop, "stream_llm"),
        (agent_loop, "stream_llm_with_fallback"),
        (agent_loop, "execute_tool_block"),
        (tool_execution, "execute_tool_block"),
    ):
        spy = Mock(side_effect=AssertionError(f"Unexpected call: {name}"))
        monkeypatch.setattr(module, name, spy)
        spies.append(spy)
    yield
    for spy in spies:
        spy.assert_not_called()


@pytest.mark.asyncio
async def test_selected_contract_does_not_bypass_owner_guard(monkeypatch):
    from src import tool_execution, tool_implementations

    selected = contract({"cookbook_admin"})
    assert selected.permits("download_model")
    handler = AsyncMock(side_effect=AssertionError("Download executed"))
    monkeypatch.setattr(tool_implementations, "do_download_model", handler)
    # Stub identity lookup, retaining the real dispatcher's admin guard.
    identity = Mock(return_value=False)
    monkeypatch.setattr(tool_execution, "owner_is_admin_or_single_user", identity)
    with bind_turn_contract(selected):
        description, result = await tool_execution.execute_tool_block(
            ToolBlock("download_model", '{"repo_id":"example/model"}'),
            owner="non-admin", security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        )
    assert "BLOCKED" in description
    assert result["exit_code"] == 1
    assert "requires an admin" in result["error"]
    identity.assert_called_with("non-admin")
    handler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatched_approval", [False, True])
async def test_selected_contract_does_not_bypass_approval_guard(monkeypatch, mismatched_approval):
    from src import tool_capabilities, tool_execution
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action

    selected = contract({"shell_files"})
    assert selected.permits("bash")
    # Exercise the gate explicitly, independent of deployment configuration.
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_capabilities, "TOOL_APPROVAL_GATE_ENABLED", True)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )
    implementation = AsyncMock(side_effect=AssertionError("Shell execution reached"))
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", implementation)
    grant = None
    if mismatched_approval:
        store = ToolApprovalStore()
        pending = store.create(
            owner="alice", session_id="test-session", origin_run_id="test-run",
            tool_name="bash", content="printf approved", workspace=None,
            external_untrusted_context_seen=True,
            capabilities=capabilities_for_action("bash", "printf approved"),
        )
        grant = store.consume(pending.approval_id, decision="approve",
                              owner="alice", session_id="test-session")
        assert grant is not None
    with bind_turn_contract(selected):
        description, result = await tool_execution.execute_tool_block(
            ToolBlock("bash", "printf unapproved > /tmp/turn-contract-unapproved"),
            owner="alice", session_id="test-session",
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
            exact_approval=grant,
        )
    assert result["blocked"] is True
    if mismatched_approval:
        assert "BLOCKED" in description
        assert result["exit_code"] == 1
        assert result["policy"] == "exact_tool_approval"
    else:
        # The gate offers the exact, single-use card for this call instead.
        assert "APPROVAL REQUIRED" in description
        assert result["approval_required"] is True
        assert result["policy"] == "exact_operation_approval"
        assert "printf unapproved" in result["ask_user"]["action"]["content"]
        assert [o["label"] for o in result["ask_user"]["options"]] == ["Allow once", "Deny"]
    implementation.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "close", "exception", "cancel"])
async def test_asyncgen_decorator_closes_inner_stream_before_restoring(ending):
    import inspect

    selected, outer = contract({"calendar"}), contract({"notes"})
    cleaned = []

    async def source(turn_contract=None):
        """A stream with cleanup that depends on its contract."""
        try:
            assert active_turn_contract() is turn_contract
            yield "chunk"
            if ending == "exception":
                raise RuntimeError("stream failure")
            if ending == "cancel":
                raise asyncio.CancelledError()
        finally:
            cleaned.append(active_turn_contract())

    decorated = with_turn_contract(source)
    assert decorated.__name__ == source.__name__
    assert decorated.__doc__ == source.__doc__
    assert inspect.signature(decorated) == inspect.signature(source)
    with bind_turn_contract(outer):
        stream = decorated(selected)  # Positional contract also binds.
        try:
            assert await anext(stream) == "chunk"
            if ending == "close":
                await stream.aclose()
            else:
                expected = {"complete": StopAsyncIteration, "exception": RuntimeError,
                            "cancel": asyncio.CancelledError}[ending]
                with pytest.raises(expected):
                    await anext(stream)
            assert cleaned == [selected]
            assert active_turn_contract() is outer
        finally:
            await stream.aclose()


@pytest.mark.asyncio
async def test_asyncgen_decorator_omitted_contract_does_not_inherit_other_turn():
    @with_turn_contract
    async def source(turn_contract=None):
        assert active_turn_contract() is None
        yield "chunk"

    outer = contract({"calendar"})
    with bind_turn_contract(outer):
        assert [chunk async for chunk in source()] == ["chunk"]
        assert active_turn_contract() is outer


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["disabled_tools", "policy", "hidden", "all"])
async def test_runtime_denial_still_blocks_tool_selected_by_contract(monkeypatch, denial):
    from src import tool_execution, tool_implementations

    selected = contract({"calendar"})
    assert selected.permits("manage_calendar")
    handler = AsyncMock(side_effect=AssertionError("Denied calendar tool executed"))
    monkeypatch.setattr(tool_implementations, "do_manage_calendar", handler)
    runtime = {
        "disabled_tools": {"disabled_tools": {"manage_calendar"}},
        "policy": {"tool_policy": ToolPolicy(disabled_tools=frozenset({"manage_calendar"}))},
        "hidden": {"tool_policy": ToolPolicy(hidden_tools=frozenset({"manage_calendar"}))},
        "all": {"tool_policy": ToolPolicy(block_all_tool_calls=True)},
    }[denial]
    with bind_turn_contract(selected):
        description, result = await tool_execution.execute_tool_block(
            ToolBlock("manage_calendar", '{"action":"list"}'),
            security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT, **runtime,
        )
    assert "BLOCKED" in description
    assert result["exit_code"] == 1
    assert "disabled" in result["error"] or "policy" in result["error"]
    assert result.get("failure_kind") != "turn_contract_denied"
    handler.assert_not_called()
