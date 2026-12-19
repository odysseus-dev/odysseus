"""Tests for R-B1 trusted durable cohort binding and child task registration."""
import asyncio
from contextlib import aclosing
import json
import pytest

from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, run, script, DONE
from src.agent_runtime.canonical_engine import check_supported, event
from src.agent_runtime.durability.contracts import Conflict
from src.agent_runtime.tool_task import ToolTask


class MockRuntimeHook:
    abi_version = "1"

    def __init__(self, expected_invocation=None, fail_owner=False):
        self.expected_invocation = expected_invocation
        self.fail_owner = fail_owner
        self.registered_dispatches = []
        self.exited_dispatches = []
        self.started_rounds = []
        self.exited_rounds = []

    def require_owner(self, invocation):
        if self.fail_owner:
            raise Conflict("Conflict: task or authority not authorized as OWNER")
        if self.expected_invocation is not None and invocation is not self.expected_invocation:
            raise Conflict("Conflict: invocation mismatch")

    def round_started(self, round_id: str):
        self.started_rounds.append(round_id)

    def round_exited(self, receipt):
        self.exited_rounds.append(receipt)

    def register_dispatch(self, task, action_id: str):
        self.registered_dispatches.append((task, action_id))

    def dispatch_exited(self, task, action_id: str, disposition):
        self.exited_dispatches.append((task, action_id, disposition))


@pytest.fixture(autouse=True)
def candidate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_options_carried_attachment_unconditionally_rejected(security_admin, entry):
    """options['durable_attachment'] is rejected unconditionally across all profiles."""
    options = request(security_admin, entry, durable_attachment=object())
    with pytest.raises(ValueError, match="B2 durable attachment"):
        check_supported(options)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_trusted_hook_lifecycle_and_dispatch_registration(monkeypatch, security_admin, entry):
    """Trusted live hook verifies OWNER, registers child dispatch tasks, and reports exit."""
    active_hook = MockRuntimeHook()

    def mock_hook_lookup(inv, *, role, action_id=None):
        if role == "OWNER":
            return active_hook
        return None

    # Patch hook lookup into runtime_hooks
    monkeypatch.setattr(
        "src.agent_runtime.runtime_hooks.current_runtime_hook",
        mock_hook_lookup,
    )

    source = security_admin / "input.txt"
    source.write_text("cohort test file")

    script(
        monkeypatch,
        [
            frames(call("tc-action-1", arguments={"path": str(source)})),
            frames(answer="File content read successfully."),
        ],
    )
    chunks, events = await run(request(security_admin, entry), entry)

    assert chunks.count(DONE) == 1
    # Verify rounds started and exited on hook
    assert len(active_hook.started_rounds) >= 1
    assert len(active_hook.exited_rounds) >= 1

    # Verify dispatch child was registered before completion
    assert len(active_hook.registered_dispatches) == 1
    task, action_id = active_hook.registered_dispatches[0]
    terminal = next(e["data"] for e in events if e.get("type") == "metrics")
    assert action_id == terminal["action_receipts"][0]["action_id"]
    assert terminal["action_receipts"][0]["call_id"] == "tc-action-1"
    assert isinstance(task, asyncio.Task)

    # Verify dispatch exit was recorded
    assert len(active_hook.exited_dispatches) == 1
    exit_task, exit_action, exit_disp = active_hook.exited_dispatches[0]
    assert exit_task is task
    assert exit_action == action_id
    assert exit_disp == "CLEAN"


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_unauthorized_hook_owner_conflict_aborts_execution(monkeypatch, security_admin, entry):
    """If hook.require_owner detects wrong task, revoked scope, or invalid authority, execution aborts."""
    conflict_hook = MockRuntimeHook(fail_owner=True)

    def mock_hook_lookup(inv, *, role, action_id=None):
        return conflict_hook

    monkeypatch.setattr(
        "src.agent_runtime.runtime_hooks.current_runtime_hook",
        mock_hook_lookup,
    )
    requests = script(monkeypatch, [])
    chunks, events = await run(request(security_admin, entry), entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("Conflict: task or authority not authorized" in chunk for chunk in chunks)
    assert DONE not in chunks


@pytest.mark.asyncio
async def test_tool_task_start_handshake_order():
    """ToolTask ensures on_start callback runs and completes before dispatch executes."""
    trace = []

    def on_start(task):
        trace.append("on_start_registered")

    async def dispatch(progress_cb):
        trace.append("dispatch_executed")
        return "result"

    async with ToolTask(dispatch, on_start=on_start) as tool:
        res = await tool.result()

    assert res == "result"
    assert trace == ["on_start_registered", "dispatch_executed"]


@pytest.mark.asyncio
async def test_tool_task_on_start_failure_cancels_child():
    """If on_start fails, dispatch is never executed and task is cleaned up."""
    trace = []

    def failing_on_start(task):
        trace.append("on_start_failed")
        raise RuntimeError("registration failed")

    async def dispatch(progress_cb):
        trace.append("dispatch_never_runs")
        return "result"

    with pytest.raises(RuntimeError, match="registration failed"):
        async with ToolTask(dispatch, on_start=failing_on_start) as tool:
            await tool.result()

    assert trace == ["on_start_failed"]


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("refused", [1, 2, 3])
@pytest.mark.parametrize("eager", [False, True])
async def test_refused_batch_registration_reaps_the_exact_child(
        monkeypatch, security_admin, entry, refused, eager):
    from src import tool_execution
    from src.agent_runtime import journal

    class Hook(MockRuntimeHook):
        def register_dispatch(self, task, action_id):
            action = journal.current_journal().actions[-1]
            assert action.action_id == action_id
            attempts.append((task, action))
            if len(attempts) == refused:
                raise RuntimeError("registration refused")
            super().register_dispatch(task, action_id)

        def dispatch_exited(self, task, action_id, disposition):
            assert task.done()
            super().dispatch_exited(task, action_id, disposition)

    attempts, entered = [], []
    hook = Hook()
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook",
                        lambda inv, *, role: hook)

    async def execute(block, **kwargs):
        task, action = attempts[-1]
        assert task is asyncio.current_task()
        assert journal._ACTION.get() is action
        assert action not in entered
        entered.append(action)
        return "read", {"output": "fixture", "exit_code": 0}

    monkeypatch.setattr(tool_execution, "execute_tool_block", execute)
    calls = [call(f"read-{index}", arguments={"path": f"input-{index}.txt"})
             for index in range(1, 4)]
    requests = script(monkeypatch, [frames(*calls)])

    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    if eager:
        if not hasattr(asyncio, "eager_task_factory"):
            pytest.skip("asyncio eager task factory requires Python 3.12")
        loop.set_task_factory(asyncio.eager_task_factory)
    try:
        chunks, events = await run(request(security_admin, entry), entry)
    finally:
        loop.set_task_factory(previous)

    assert len(requests) == 1
    assert len(attempts) == refused
    assert [action.call_id for action in entered] == [c["id"] for c in calls[:refused - 1]]
    assert attempts[-1][0].cancelled()
    assert hook.exited_dispatches == [(task, action.action_id, "CLEAN")
                                     for task, action in attempts[:-1]]
    assert any("registration refused" in c for c in chunks if c.startswith("event: error"))
    assert DONE not in chunks
    assert next(e["data"] for e in events if e.get("type") == "completion_decision")["status"] == "failed"


async def test_startup_refusal_propagates_the_same_exception():
    error = RuntimeError("refused")
    children = []

    def refuse(task):
        children.append(task)
        raise error

    async def unexpected(progress):
        pytest.fail("unregistered producer entered")

    tool = ToolTask(unexpected, on_start=refuse)
    with pytest.raises(RuntimeError) as caught:
        async with tool:
            pytest.fail("unregistered context entered")
    assert caught.value is error
    assert children[0].cancelled()
    assert tool.registered_task is None


async def test_cancel_during_registered_startup_reaps_before_reporting(
        monkeypatch, security_admin, caplog):
    from src import tool_execution

    class Hook(MockRuntimeHook):
        def register_dispatch(self, task, action_id):
            super().register_dispatch(task, action_id)
            asyncio.current_task().cancel("owner stopped")

        def dispatch_exited(self, task, action_id, disposition):
            assert task.cancelled()
            super().dispatch_exited(task, action_id, disposition)
            raise RuntimeError("private callback diagnostic")

    async def unexpected(*args, **kwargs):
        pytest.fail("producer entered after owner cancelled startup")

    hook = Hook()
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook",
                        lambda inv, *, role: hook)
    monkeypatch.setattr(tool_execution, "execute_tool_block", unexpected)
    script(monkeypatch, [frames(call())])
    with pytest.raises(asyncio.CancelledError, match="owner stopped"):
        await asyncio.create_task(run(request(security_admin, "main")))
    task, action_id = hook.registered_dispatches[0]
    assert hook.exited_dispatches == [(task, action_id, "FAILED")]
    assert "Failed to synchronously deliver dispatch exit receipt" in caplog.text
    assert "private callback diagnostic" not in caplog.text


@pytest.mark.parametrize("producer_fails", [False, True])
async def test_exit_delivery_error_reaches_real_completion_gate(
        monkeypatch, security_admin, producer_fails, caplog):
    from src import tool_execution

    class Hook(MockRuntimeHook):
        def dispatch_exited(self, task, action_id, disposition):
            assert task.done()
            super().dispatch_exited(task, action_id, disposition)
            raise RuntimeError("private callback diagnostic")

    async def execute(*args, **kwargs):
        if producer_fails:
            raise ValueError("producer failed")
        return "read", {"output": "fixture", "exit_code": 0}

    hook = Hook()
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook",
                        lambda inv, *, role: hook)
    monkeypatch.setattr(tool_execution, "execute_tool_block", execute)
    requests = script(monkeypatch, [frames(call(), call("second", arguments={"path": "second.txt"}))])
    chunks, events = await run(request(security_admin, "main"))
    terminal = next(e["data"] for e in events if e.get("type") == "agent_terminal")
    assert terminal["dispatch_cleanup_failures"] == ["dispatch_exit_delivery_failed"]
    assert terminal["completion_decision"]["status"] == "failed"
    assert not terminal["completion_decision"]["can_complete"]
    errors = [c for c in chunks if c.startswith("event: error")]
    assert len(errors) == 1
    public = ("Tool execution failed before a result could be confirmed." if producer_fails
              else "Tool dispatch exit reporting failed")
    assert public in errors[0] and "producer failed" not in "".join(chunks)
    assert "private callback diagnostic" not in "".join(chunks) + caplog.text
    assert len(requests) == len(hook.registered_dispatches) == len(hook.exited_dispatches) == 1
    assert hook.exited_dispatches[0][2] == ("FAILED" if producer_fails else "CLEAN")
    assert DONE not in chunks


@pytest.mark.parametrize("failure", ["resolver", "version"])
async def test_invalid_live_scope_never_continues_without_hook(
        monkeypatch, security_admin, failure):
    hook = MockRuntimeHook()
    if failure == "version":
        hook.abi_version = "unexpected"

    def lookup(inv, *, role):
        if failure == "resolver":
            raise AttributeError("broken registry")
        return hook

    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook", lookup)
    requests = script(monkeypatch, [])
    chunks, _ = await run(request(security_admin, "main"))
    assert not requests and not hook.started_rounds
    assert any(c.startswith("event: error") for c in chunks)
    assert DONE not in chunks
