"""Focused lifecycle checks for request-local tool contracts (Gate 08 triage)."""

import asyncio

import pytest

from src.turn_contract import active_turn_contract, bind_turn_contract, resolve_turn_contract
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def _contract(capability):
    return resolve_turn_contract(
        capabilities={capability}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy()
    )


@pytest.mark.asyncio
async def test_contract_binding_restores_after_success_exception_and_nested_scope():
    outer, inner = _contract("notes"), _contract("calendar")
    baseline = active_turn_contract()

    with bind_turn_contract(outer):
        assert active_turn_contract() is outer
        with bind_turn_contract(inner):
            assert active_turn_contract() is inner
        assert active_turn_contract() is outer
        with pytest.raises(RuntimeError, match="injected"):
            with bind_turn_contract(inner):
                raise RuntimeError("injected")
        assert active_turn_contract() is outer

    assert active_turn_contract() is baseline


@pytest.mark.asyncio
async def test_contract_binding_restores_after_cancellation():
    outer, inner = _contract("notes"), _contract("calendar")
    baseline = active_turn_contract()
    entered = asyncio.Event()

    async def worker():
        with bind_turn_contract(inner):
            entered.set()
            await asyncio.Event().wait()

    with bind_turn_contract(outer):
        task = asyncio.create_task(worker())
        await entered.wait()
        assert active_turn_contract() is outer
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert active_turn_contract() is outer

    assert active_turn_contract() is baseline


@pytest.mark.asyncio
async def test_concurrent_contract_bindings_are_isolated_and_restore_parent():
    first, second = _contract("notes"), _contract("calendar")
    baseline = active_turn_contract()
    rendezvous = asyncio.Barrier(2)

    async def worker(selected):
        with bind_turn_contract(selected):
            await rendezvous.wait()
            assert active_turn_contract() is selected
            await asyncio.sleep(0)
            assert active_turn_contract() is selected
        return active_turn_contract()

    results = await asyncio.gather(worker(first), worker(second))
    assert results == [baseline, baseline]
    assert active_turn_contract() is baseline


@pytest.mark.asyncio
async def test_approval_guard_refusal_restores_outer_contract(monkeypatch):
    from unittest.mock import AsyncMock

    from src import tool_capabilities, tool_execution
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock

    monkeypatch.setattr(tool_capabilities, "TOOL_APPROVAL_GATE_ENABLED", True)
    implementation = AsyncMock(side_effect=AssertionError("unapproved operation executed"))
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", implementation)
    outer, request = _contract("notes"), _contract("shell_files")

    with bind_turn_contract(outer):
        with bind_turn_contract(request):
            _, result = await tool_execution.execute_tool_block(
                ToolBlock("bash", "printf approval-lifecycle"),
                owner="gate08-test",
                session_id="gate08-lifecycle",
                security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
            )
            assert result["blocked"] is True
            assert active_turn_contract() is request
        assert active_turn_contract() is outer

    implementation.assert_not_awaited()
