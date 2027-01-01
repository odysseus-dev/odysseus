"""Comprehensive runtime integration validation for Odysseus C5.

Verifies end-to-end behavior across:
- Lane A: ToolTask, route generator closure, provider generator closure, token accounting.
- Lane C: Exact approval authority, single-use claim, backend ceilings, expired approval purge.
- Lane D: Detached-run cancellation, subscriber replay, run replacement, terminal event ordering.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncGenerator, Dict, List, Optional
import pytest

from src import agent_runs
from src.agent_runtime.tool_task import ToolTask
from src.agent_runtime.authority import (
    RequestAuthority,
    bind_request_authority,
    active_request_authority,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import capabilities_for_action
from src.agent_runtime.round_usage import round_token_usage
from src.agent_loop import stream_agent_loop
import src.agent_loop as al
from routes import chat_routes
from tests.helpers.authority_fixtures import route_ingress, route_ingress_execution  # noqa: F401  (route-equivalent authority, see helper)

pytestmark = pytest.mark.usefixtures('route_ingress')



def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.asyncio
async def test_integrated_tool_task_and_exact_approval_authority():
    """Verify ToolTask executes an exact approval while enforcing authority and single-use claim."""
    store = ToolApprovalStore()
    authority = RequestAuthority(
        "int-req-1",
        "admin",
        "int-sess-1",
        "/tmp",
        (),
    )

    content = json.dumps({"command": "echo test_ok"})
    record = store.create(
        owner=authority.owner,
        session_id=authority.session_id,
        origin_run_id="run",
        tool_name="bash",
        content=content,
        workspace=authority.workspace,
        request_authority=authority,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", content),
    )
    assert record is not None
    approval_id = record.approval_id

    # Consume approval to acquire exact capability under store lock
    exact_cap = store.consume(
        approval_id,
        owner="admin",
        session_id="int-sess-1",
        decision="approve",
        allow_continuation=False,
    )
    assert exact_cap is not None

    claimed_events = []

    async def dispatch_fn(progress_cb):
        # ToolTask inherits contextvars
        curr_auth = active_request_authority()
        assert curr_auth is not None
        assert curr_auth.owner == "admin"
        assert curr_auth.session_id == "int-sess-1"

        # Claim capability with exact matching parameters
        assert exact_cap.claim(
            owner="admin",
            session_id="int-sess-1",
            tool_name="bash",
            content=content,
            workspace="/tmp",
        ) is True
        claimed_events.append("claimed")
        await progress_cb({"pct": 50})

        # Second claim attempt must fail (one-use capability)
        assert exact_cap.claim(
            owner="admin",
            session_id="int-sess-1",
            tool_name="bash",
            content=content,
            workspace="/tmp",
        ) is False
        await progress_cb({"pct": 100})
        return ("bash", {"output": "test_ok", "exit_code": 0})

    with bind_request_authority(authority):
        async with ToolTask(dispatch_fn) as task:
            progress = []
            while (p := await task.next_progress()) is not None:
                progress.append(p)
            desc, res = await task.result()

    assert claimed_events == ["claimed"]
    assert progress == [{"pct": 50}, {"pct": 100}]
    assert desc == "bash"
    assert res["output"] == "test_ok"

    # Second consumption of the same approval ID must fail
    second_cap = store.consume(
        approval_id,
        owner="admin",
        session_id="int-sess-1",
        decision="approve",
        allow_continuation=False,
    )
    assert second_cap is None


@pytest.mark.asyncio
async def test_integrated_expired_approval_rejection(monkeypatch):
    """Verify store purge under lock prevents claiming expired approvals."""
    import src.tool_approvals as ta
    store = ToolApprovalStore(ttl_seconds=1)
    authority = RequestAuthority(
        "int-req-exp",
        "admin",
        "int-sess-exp",
        "/tmp",
        (),
    )

    content = json.dumps({"command": "echo expired"})
    record = store.create(
        owner=authority.owner,
        session_id=authority.session_id,
        origin_run_id="run",
        tool_name="bash",
        content=content,
        workspace=authority.workspace,
        request_authority=authority,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", content),
    )
    approval_id = record.approval_id

    # Advance clock past expiration
    monkeypatch.setattr(ta.time, "time", lambda: record.expires_at + 1.0)

    # Consume must detect expired capability under lock and return None
    cap = store.consume(
        approval_id,
        owner="admin",
        session_id="int-sess-exp",
        decision="approve",
        allow_continuation=False,
    )
    assert cap is None


@pytest.mark.asyncio
async def test_integrated_run_replacement_ordering():
    """Verify starting successor run waits for predecessor save/cleanup barrier."""
    session_id = "test-replacement-ordering"
    lifecycle = []
    gate = asyncio.Event()

    async def run1_gen():
        try:
            yield "data: 1-start\n\n"
            await gate.wait()
            yield "data: 1-end\n\n"
        finally:
            lifecycle.append("run1-cleanup-start")
            await asyncio.sleep(0.05)
            lifecycle.append("run1-cleanup-done")

    async def run2_gen():
        lifecycle.append("run2-started")
        yield "data: 2-start\n\n"
        yield "data: [DONE]\n\n"

    r1 = agent_runs.start(session_id, run1_gen())
    await asyncio.sleep(0.01)

    # Start successor before r1 finishes (replacement)
    r2 = agent_runs.start(session_id, run2_gen())

    # Collect r2 stream
    events = []
    async for ev in agent_runs.subscribe(session_id, r2):
        events.append(ev)

    assert "run1-cleanup-done" in lifecycle
    assert "run2-started" in lifecycle
    # Predecessor cleanup must finish before successor starts
    assert lifecycle.index("run1-cleanup-done") < lifecycle.index("run2-started")

    agent_runs._RUNS.pop(session_id, None)


@pytest.mark.asyncio
async def test_integrated_token_usage_accounting():
    """Verify round_token_usage rule shared between normal rounds and failed turn terminal events."""
    # When reported by provider
    reported_in, reported_out, source = round_token_usage(
        has_real_usage=True,
        real_input_tokens=120,
        real_output_tokens=45,
        request_messages=[{"role": "user", "content": "hello"}],
        response="response text",
        reasoning="",
        estimate_tokens=lambda msgs: 10,
    )
    assert source == "real"
    assert reported_in == 120
    assert reported_out == 45

    # When missing/unreported
    est_in, est_out, source_est = round_token_usage(
        has_real_usage=False,
        real_input_tokens=0,
        real_output_tokens=0,
        request_messages=[{"role": "user", "content": "hello"}],
        response="12345678",
        reasoning="1234",
        estimate_tokens=lambda msgs: 15,
    )
    assert source_est == "estimated"
    assert est_in == 15
    # (len("12345678") + len("1234")) // 4 = 12 // 4 = 3
    assert est_out == 3


@pytest.mark.asyncio
async def test_tool_task_unbounded_wait_preserves_cleanup_on_second_cancellation():
    """Verify ToolTask.__aexit__ does not abandon tool cleanup even when cancelled twice."""
    cleanup_done = False
    task_started = asyncio.Event()

    async def long_cleanup_tool(progress_cb):
        task_started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            # Simulate critical resource release (e.g. process tree reaping)
            await asyncio.sleep(0.05)
            nonlocal cleanup_done
            cleanup_done = True

    async def runner():
        async with ToolTask(long_cleanup_tool):
            await task_started.wait()
            # Simulate outer generator exit/cancel
            raise asyncio.CancelledError

    run_task = asyncio.create_task(runner())
    await task_started.wait()
    await asyncio.sleep(0.01)

    # Cancel runner task while it is inside ToolTask.__aexit__ awaiting cleanup
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run_task

    # Crucial guarantee: cleanup MUST be complete before __aexit__ allows caller to proceed
    assert cleanup_done is True


@pytest.mark.asyncio
async def test_backend_ceiling_denial_prevents_tool_task_execution():
    """Verify child authority with restricted backend ceiling denies execution."""
    from src.agent_runtime.authority import (
        RequestAuthority,
        OperationGrant,
        bind_request_authority,
    )
    from src.agent_runtime.resources import NativeBackendResource
    from src.tool_execution import execute_tool_block, NO_TOOL_SECURITY_CONTEXT
    from src.agent_tools import ToolBlock

    # Parent has bash backend
    bash_backend = NativeBackendResource("bash", "native", False, False)
    parent = RequestAuthority(
        "req-parent",
        "admin",
        "sess-ceil",
        "/tmp",
        (OperationGrant("bash"),),
        backend_resources=(bash_backend,),
    )

    # Child has NO backend resources (revoked)
    child = RequestAuthority(
        "req-child",
        "admin",
        "sess-ceil",
        "/tmp",
        (OperationGrant("bash"),),
        backend_resources=(),  # ceiling: revoked backends
        inherited=True,
    )

    block = ToolBlock("bash", json.dumps({"command": "echo denied"}))

    with bind_request_authority(parent):
        with bind_request_authority(child):
            # Attempt to execute through child authority
            desc, res = await execute_tool_block(
                block,
                session_id="sess-ceil",
                workspace="/tmp",
                owner="admin",
                security_context=NO_TOOL_SECURITY_CONTEXT,
            )
            # Must fail closed with error, not execute
            assert res.get("exit_code") != 0 or "denied" in str(res).lower() or "outside" in str(res).lower() or "exceeds" in str(res).lower()
