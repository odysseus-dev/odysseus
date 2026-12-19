"""Cross-attempt B5 scheduling through the real held engine, with inert dispatch."""
import asyncio
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from src import llm_core, tool_execution
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.agent_runtime.canonical_engine import event
from src.agent_runtime.durability.contracts import Conflict, PreparedRequestV1
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation, current_invocation
from src.agent_runtime.invocation_holder import ExecutionInvocationHolder, _FixtureDispatchArbitration
from src.agent_runtime.journal import ActionJournal, current_action_receipt, record_action
from src.agent_runtime.resource_arbitration import ArbitrationLimits, CleanupReceipt, LeaseOwner
from src.agent_runtime.runtime_selection import COMPACT_PREVIEW_MODE
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_full_inventory_contract
from tests.test_hv2_integration_canonical_runtime import (
    candidate_mode, consume, finalize, native_document_turn, test_env,
)


class FixtureRuntime:
    def __init__(self, test_env, monkeypatch):
        self.env = test_env
        self.manager, self.database, self.store, self.evidence, _ = test_env
        self.attempts = {}
        self.invocations = {}
        self.receipts = []
        self.cleanup_queries = []
        self.starts = []
        self.running = 0
        self.peak_running = 0
        self.fixture = _FixtureDispatchArbitration(
            self.store, {key: ((key, "write"),) for key in "abcd"},
            limits=ArbitrationLimits(2, 2, 1, 1), select=self.select,
            joined_cleanup=self.joined_cleanup,
        )
        self.arbiter = self.fixture.arbiter
        self.real_dispatch = tool_execution.execute_tool_block
        monkeypatch.setattr(llm_core, "stream_llm", self.model)
        monkeypatch.setattr(tool_execution, "execute_tool_block", self.dispatch)

    def add(self, name, descriptor, *, real_dispatch=False, cleanup="CLEAN", project_id=None):
        authority = RequestAuthority.empty(owner="alice", session_id="s1", project_id=project_id)
        authority = replace(authority, grants=(OperationGrant("get_workspace"),))
        admission = self.store.admit(authority, name, PreparedRequestV1("b5-b", "0" * 64, "main"))
        effects = EffectLog(hashlib.sha256(name.encode()).hexdigest()[:32], directory=self.evidence.directory)
        invocation = ExecutionInvocation(ActionJournal(effects=effects), authority)
        holder = ExecutionInvocationHolder(self.store, admission, invocation, _fixture_arbitration=self.fixture)
        item = SimpleNamespace(name=name, holder=holder, descriptor=descriptor, cleanup=cleanup,
                               live_gate08=real_dispatch, selections=0, recheck=None,
                               issued=asyncio.Event(), entered=asyncio.Event(),
                               finish=asyncio.Event(), quiesced=False, task=None)
        self.attempts[holder.attachment.attempt_id] = item
        self.invocations[holder.journal_invocation_id] = item
        return item

    def select(self, attachment, action):
        item = self.attempts[attachment.attempt_id]
        assert action is item.holder.invocation.journal.actions[-1]
        assert action.action_id.startswith(attachment.journal_invocation_id + ":action:")
        item.selections += 1
        if item.selections > 1 and item.recheck is not None:
            return item.recheck()
        item.issued.set()
        return item.descriptor

    def joined_cleanup(self, lease, action):
        item = self.attempts[lease.owner.attempt_id]
        self.cleanup_queries.append(item.name)
        assert lease.task.done() and item.quiesced
        assert lease.owner == LeaseOwner(item.holder.attachment.attempt_id, item.holder.attachment.generation,
                                         action.action_id)
        if item.cleanup == "raise":
            raise RuntimeError("fixture cleanup evidence unavailable")
        receipt = CleanupReceipt(lease, lease.owner, lease.task, item.cleanup)
        self.receipts.append(receipt)
        return receipt

    async def model(self, **kwargs):
        if any(message["role"] == "tool" for message in kwargs["messages"]):
            yield event({"delta": "Fixture round complete."})
        else:
            yield event({"type": "tool_calls", "calls": [
                {"id": "shared-provider-id", "name": "get_workspace", "arguments": "{}"},
            ]})
        yield "data: [DONE]\n\n"

    async def dispatch(self, block, **kwargs):
        item = self.invocations[current_invocation().journal_invocation_id]
        if item.live_gate08:
            try:
                return await self.real_dispatch(block, **kwargs)
            finally:
                item.quiesced = True
        return await self.inert_dispatch(block, **kwargs)

    @record_action
    async def inert_dispatch(self, block, **kwargs):
        item = self.invocations[current_invocation().journal_invocation_id]
        action = current_action_receipt()
        self.starts.append((item.name, action.action_id))
        self.running += 1
        self.peak_running = max(self.peak_running, self.running)
        item.entered.set()
        try:
            await item.finish.wait()
            return "Fixture result", {"output": item.name, "exit_code": 0, "fixture_action_id": action.action_id}
        finally:
            self.running -= 1
            item.quiesced = True

    async def consume_attempt(self, item, profile):
        contract = resolve_full_inventory_contract(schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
        if profile == "main-wrapped-compact":
            contract = replace(contract, selection_mode=COMPACT_PREVIEW_MODE)
        return await consume(item.holder, turn_contract=contract)

    def launch(self, item, profile="main"):
        item.task = asyncio.create_task(self.consume_attempt(item, profile))

    async def close(self):
        tasks = [item.task for item in self.attempts.values() if item.task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        async with asyncio.timeout(10):
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
async def runtime(test_env, monkeypatch):
    fixture = FixtureRuntime(test_env, monkeypatch)
    try:
        yield fixture
    finally:
        await fixture.close()


async def reached(marker):
    await asyncio.wait_for(marker.wait(), 10)


async def finish(item):
    item.finish.set()
    return await asyncio.wait_for(item.task, 10)


def output(chunks):
    return next(json.loads(chunk[6:]) for chunk in chunks if '"type": "tool_output"' in chunk)


@pytest.mark.parametrize("profile", ["main", "main-wrapped-compact"])
async def test_held_attempts_overlap_only_in_fixture_dispatch_and_keep_result_identity(
    runtime, profile, record_property, monkeypatch,
):
    save_calls = []
    owner_refusals = []

    def unexpected_save(*args, **kwargs):
        save_calls.append(kwargs["result_key"])
        pytest.fail("Fixture output reached durable assistant save")

    monkeypatch.setattr(runtime.manager, "save_message_durable", unexpected_save)

    async def consume_and_attempt_finalization(item):
        chunks = await runtime.consume_attempt(item, profile)
        holder = item.holder
        assert asyncio.current_task() is holder._owner_task is item.task
        assert holder.hazards == ("durable_dispatch_not_admitted",)
        assert holder.round_receipts and holder._producer_finished and holder._stream_drained
        with pytest.raises(Conflict, match="^Invocation cleanup or stream completion is unacknowledged$"):
            await finalize(holder, runtime.manager, key=item.name)
        owner_refusals.append(item.name)
        return chunks

    first, second = runtime.add("first", "a"), runtime.add("second", "b")
    first.task = asyncio.create_task(consume_and_attempt_finalization(first))
    second.task = asyncio.create_task(consume_and_attempt_finalization(second))
    await reached(first.entered)
    await reached(second.entered)

    assert runtime.running == runtime.peak_running == 2
    record_property("fixture_active_dispatches", runtime.peak_running)
    assert len(runtime.arbiter.unresolved_leases) == 2
    assert not first.task.done() and not second.task.done()
    second_chunks = await finish(second)
    assert not first.task.done()
    first_chunks = await finish(first)

    for item, chunks in ((first, first_chunks), (second, second_chunks)):
        action, = item.holder.invocation.journal.actions
        receipt = next(receipt for receipt in runtime.receipts if receipt.owner.action_id == action.action_id)
        result = output(chunks)
        assert result["fixture_action_id"] == action.action_id
        assert result["tool_call_id"] == action.call_id == "shared-provider-id"
        assert receipt.owner == LeaseOwner(item.holder.attachment.attempt_id, item.holder.attachment.generation,
                                           action.action_id)
        assert action.execution_id is None and not action.outcome["authoritative"]
        assert any(f'"execution_profile": "{profile}"' in chunk for chunk in chunks)
        assert not item.holder.completion_decision.can_complete
    assert runtime.starts[0][1] != runtime.starts[1][1]
    assert runtime.arbiter.unresolved_leases == () and runtime.arbiter.pending_count == 0
    assert owner_refusals == ["second", "first"]
    assert save_calls == []
    record_property("fixture_exact_owner_refusals", len(owner_refusals))
    record_property("fixture_durable_save_calls", len(save_calls))
    with runtime.database.engine.raw_connection() as raw:
        assert raw.execute("SELECT count(*) FROM b2_operations").fetchone() == (0,)
        assert raw.execute("SELECT count(*) FROM documents").fetchone() == (0,)
        save_rows = raw.execute("SELECT count(*) FROM b2_result_saves").fetchone()[0]
        assistant_rows = raw.execute("SELECT count(*) FROM chat_messages WHERE role='assistant'").fetchone()[0]
        assert save_rows == assistant_rows == 0
        record_property("fixture_durable_save_rows", save_rows)
        record_property("fixture_assistant_rows", assistant_rows)


async def test_cross_attempt_conflict_bypass_and_overload_use_the_same_bounded_arbiter(runtime):
    first, second = runtime.add("holder-a", "a"), runtime.add("holder-b", "b")
    conflict, disjoint = runtime.add("wait-a", "a"), runtime.add("wait-c", "c")
    overload = runtime.add("refused", "d")
    for item in (first, second):
        runtime.launch(item)
        await reached(item.entered)
    for item in (conflict, disjoint):
        runtime.launch(item)
        await reached(item.issued)
    assert runtime.arbiter.pending_count == 2
    runtime.launch(overload)
    chunks = await asyncio.wait_for(overload.task, 10)
    assert any("Resource arbitration queue is full" in chunk for chunk in chunks)
    assert not overload.entered.is_set() and not overload.holder.completion_decision.can_complete

    await finish(second)
    await reached(disjoint.entered)
    assert not conflict.entered.is_set() and runtime.arbiter.pending_count == 1
    await finish(first)
    await reached(conflict.entered)
    assert runtime.peak_running == 2
    await finish(disjoint)
    await finish(conflict)
    assert runtime.arbiter.pending_count == 0 and runtime.arbiter.unresolved_leases == ()


@pytest.mark.parametrize("reason", ["unqualified", "cancel-before-admission", "cancel-queued",
                                    "changed-on-wake", "cancel-after-lease"])
async def test_refusal_withdraws_or_releases_exact_unentered_fixture_claim(runtime, monkeypatch, reason):
    holder = runtime.add("blocker", "a")
    pending = runtime.add("pending", "a" if reason != "unqualified" else None)
    runtime.launch(holder)
    await reached(holder.entered)
    if reason == "cancel-before-admission":
        register = pending.holder.register_dispatch

        def cancel_owner(task, action_id):
            register(task, action_id)
            asyncio.current_task().cancel()

        monkeypatch.setattr(pending.holder, "register_dispatch", cancel_owner)
    runtime.launch(pending)
    if reason != "cancel-before-admission":
        await reached(pending.issued)
    if reason == "cancel-queued":
        assert runtime.arbiter.pending_count == 1
        pending.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending.task, 10)
    elif reason == "changed-on-wake":
        pending.recheck = lambda: "b"
    elif reason == "cancel-after-lease":
        def cancel_child():
            asyncio.current_task().cancel()
            return "a"

        pending.recheck = cancel_child
    await finish(holder)
    if reason.startswith("cancel") and reason != "cancel-queued":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending.task, 10)
    elif not reason.startswith("cancel"):
        chunks = await asyncio.wait_for(pending.task, 10)
        expected = ("No qualified fixture resource descriptor" if reason == "unqualified"
                    else "Fixture resource descriptor changed while waiting")
        assert any(expected in chunk for chunk in chunks)

    assert not pending.entered.is_set()
    assert runtime.cleanup_queries == ["blocker"]
    assert runtime.arbiter.pending_count == 0 and runtime.arbiter.unresolved_leases == ()


@pytest.mark.parametrize("cleanup", ["UNKNOWN", "raise"])
async def test_running_cancellation_and_cleanup_uncertainty_keep_the_conflict(runtime, cleanup):
    running = runtime.add("running", "a", cleanup=cleanup)
    conflict = runtime.add("conflict", "a")
    runtime.launch(running)
    await reached(running.entered)
    runtime.launch(conflict)
    await reached(conflict.issued)
    running.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running.task, 10)
    assert running.quiesced and "fixture_dispatch_cleanup_unresolved" in running.holder.hazards
    lease, = runtime.arbiter.unresolved_leases
    assert lease.owner.attempt_id == running.holder.attachment.attempt_id and lease.task.done()
    assert runtime.arbiter.pending_count == 1 and not conflict.entered.is_set()
    conflict.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(conflict.task, 10)
    assert runtime.arbiter.pending_count == 0 and runtime.arbiter.unresolved_leases == (lease,)


async def test_queued_admission_does_not_open_existing_held_gate08_selector(runtime, monkeypatch):
    from src.agent_tools import TOOL_HANDLERS

    calls = []

    async def tripwire(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("Unenrolled held producer was invoked")

    monkeypatch.setitem(TOOL_HANDLERS, "get_workspace", tripwire)
    blocker, denied = runtime.add("blocker", "a"), runtime.add("gate08", "a", real_dispatch=True)
    runtime.launch(blocker)
    await reached(blocker.entered)
    runtime.launch(denied)
    await reached(denied.issued)
    assert runtime.arbiter.pending_count == 1 and calls == []
    await finish(blocker)
    chunks = await asyncio.wait_for(denied.task, 10)
    result = output(chunks)
    assert result["failure_kind"] == "durable_dispatch_unavailable"
    assert calls == [] and denied.selections == 2 and not denied.holder.completion_decision.can_complete
    assert runtime.arbiter.unresolved_leases == ()


async def test_fixture_rechecks_real_project_scope_after_admission_wait(runtime):
    from src.agent_runtime.project_authority import (
        Conflict as ProjectConflict,
        add_project_member, bind_session_project, create_project, revoke_project_member, verify_project_membership,
    )

    project = "fixture-project"
    with runtime.database.engine.begin() as connection:
        raw = connection.connection.driver_connection
        create_project(raw, project, "project-owner", "fixture")
        add_project_member(raw, project, "alice")
        bind_session_project(raw, "s1", project, "project-owner")
    blocker = runtime.add("blocker", "a", project_id=project)
    revoked = runtime.add("revoked", "a", project_id=project)

    def recheck():
        authority = revoked.holder.authority
        with runtime.store.inspect_snapshot() as connection:
            try:
                verify_project_membership(connection, authority.owner, project, authority.session_id)
            except ProjectConflict:
                return None
        return "a"

    assert recheck() == "a"
    revoked.recheck = recheck
    runtime.launch(blocker)
    await reached(blocker.entered)
    runtime.launch(revoked)
    await reached(revoked.issued)
    assert runtime.arbiter.pending_count == 1
    with runtime.database.engine.begin() as connection:
        revoke_project_member(connection.connection.driver_connection, project, "alice")
    await finish(blocker)
    chunks = await asyncio.wait_for(revoked.task, 10)
    assert any("Fixture resource descriptor changed while waiting" in chunk for chunk in chunks)
    assert not revoked.entered.is_set() and runtime.cleanup_queries == ["blocker"]
    assert runtime.arbiter.unresolved_leases == () and runtime.arbiter.pending_count == 0


async def test_fixture_binding_cannot_enroll_native_document_holder(runtime, monkeypatch):
    native, _, source = native_document_turn(runtime.env, monkeypatch, submit_key="native-control")
    authority = native.authority
    admission = runtime.store.admit(authority, "different-native", PreparedRequestV1("b5-b", "0" * 64, "main"))
    invocation = ExecutionInvocation(ActionJournal(), authority)
    with pytest.raises(Conflict, match="requires its exact Store and a fixture invocation"):
        ExecutionInvocationHolder(runtime.store, admission, invocation, document_source=source,
                                  _fixture_arbitration=runtime.fixture)
