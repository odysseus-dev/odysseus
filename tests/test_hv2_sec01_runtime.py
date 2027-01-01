"""Synthetic regressions for workspace mutation settlement and recovery."""
import asyncio
import hashlib
from pathlib import Path
import sys

import pytest

from src.agent_runtime.completion import _ledger
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.effects import ExecutionOutcome, Impact
from src.agent_runtime.journal import (
    ActionJournal, bind_journal, dispatched, record_action, record_dispatch_result,
)
from src.agent_tools import filesystem_tools
from src.tool_types import ToolBlock
from src.workspace_broker.client import BrokerOutcomeUnknown, BrokerUnavailable, WorkspaceBrokerClient


PATCH = """*** Begin Patch
*** Update File: first.txt
@@
-first
+changed first
*** Update File: second.txt
@@
-second
+changed second
*** End Patch"""


@record_action
async def run_patch(block):
    return "patch", await dispatched(filesystem_tools.ApplyPatchTool().execute(block.content, {}))


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_fails", [False, True])
async def test_failed_patch_preserves_recovery_material_and_receipt(tmp_path, monkeypatch, restore_fails):
    from src import tool_execution

    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first\n")
    second.write_text("second\n")
    monkeypatch.setattr(tool_execution, "_resolve_tool_path", lambda name: str(tmp_path / name))
    replace = filesystem_tools.os.replace

    def faulty_replace(source, dest):
        source_name, dest_name = Path(source).name, Path(dest).name
        if dest_name == "second.txt" and ".odysseus-backup-" not in source_name:
            raise OSError("second install failed")
        if restore_fails and dest_name == "first.txt" and ".odysseus-backup-" in source_name:
            raise OSError("first restore failed")
        return replace(source, dest)

    monkeypatch.setattr(filesystem_tools.os, "replace", faulty_replace)
    journal = ActionJournal()
    directory = tmp_path / "effects"
    journal.effects = EffectLog(journal.run_id, directory=directory)
    with bind_journal(journal):
        _, result = await run_patch(ToolBlock("apply_patch", PATCH))

    backups = list(tmp_path.glob(".*.odysseus-backup-*"))
    assert second.read_text() == "second\n"
    if restore_fails:
        assert first.read_text() == "changed first\n"
        assert len(backups) == 1
        assert backups[0].read_text() == "first\n"
    else:
        assert first.read_text() == "first\n"
        assert backups == []
    receipt = journal.actions[0].outcome
    assert receipt["failed"] and not receipt["durable_effect_verified"]
    assert receipt["mutation_attempted"]
    assert result["effect_uncertain"] is receipt["effect_uncertain"] is restore_fails
    assert result["patch_rollback"] == receipt["patch_rollback"] == (
        "uncertain" if restore_fails else "restored_locally"
    )
    journal.effects = None
    history = EffectLog(journal.run_id, directory=directory).history()
    effect = history.latest_outcome(history.claims[0].effect_id)
    assert effect.execution is ExecutionOutcome.FAILED
    assert effect.impact is Impact.POSSIBLE
    assert effect.facts.mutation_attempted
    assert effect.facts.failure_kind == (
        "patch_recovery_unresolved" if restore_fails else "patch_restored_locally"
    )


@pytest.mark.asyncio
async def test_patch_backend_zero_cannot_credit_required_execution(tmp_path, monkeypatch):
    from src import tool_execution

    (tmp_path / "first.txt").write_text("first\n")
    (tmp_path / "second.txt").write_text("second\n")
    monkeypatch.setattr(tool_execution, "_resolve_tool_path", lambda name: str(tmp_path / name))
    journal = ActionJournal()
    with bind_journal(journal):
        _, result = await run_patch(ToolBlock("apply_patch", PATCH))

    assert result["exit_code"] == 0
    assert (tmp_path / "second.txt").read_text() == "changed second\n"
    outcome = journal.actions[0].outcome
    assert outcome["exit_code"] == 0 and outcome["subprocess_exit_code"] is None
    assert outcome["failed"] and not outcome["durable_effect_verified"]
    assert outcome["mutation_attempted"] and outcome["effect_uncertain"]
    assert outcome["backend_reported_success"]
    assert not any(event.success for event in _ledger(journal, None).events)


@pytest.mark.asyncio
async def test_patch_interruption_keeps_possible_directory_effect(tmp_path, monkeypatch):
    from src import tool_execution

    monkeypatch.setattr(tool_execution, "_resolve_tool_path", lambda name: str(tmp_path / name))

    def interrupt_staging(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(filesystem_tools.tempfile, "mkstemp", interrupt_staging)
    journal = ActionJournal()
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / "effects")
    with bind_journal(journal), pytest.raises(asyncio.CancelledError):
        await run_patch(ToolBlock(
            "apply_patch", "*** Begin Patch\n*** Add File: nested/new.txt\n+draft\n*** End Patch",
        ))

    assert (tmp_path / "nested").is_dir()
    assert not (tmp_path / "nested" / "new.txt").exists()
    assert journal.actions[0].outcome["effect_uncertain"]
    history = journal.effects.history()
    effect = history.latest_outcome(history.claims[0].effect_id)
    assert effect.execution is ExecutionOutcome.CANCELLED
    assert effect.impact is Impact.POSSIBLE
    assert effect.facts.mutation_attempted


@pytest.mark.asyncio
async def test_patch_pre_entry_outcomes_and_other_tools_remain_distinct():
    @record_action
    async def dispatch_fixture(block, reply, enter=False):
        async def execute():
            record_dispatch_result(succeeded=True)
            return reply

        return "fixture", await dispatched(execute()) if enter else reply

    journal = ActionJournal()
    with bind_journal(journal):
        patch = ToolBlock("apply_patch", PATCH)
        await dispatch_fixture(patch, {"blocked": True})
        await dispatch_fixture(patch, {"approval_required": True})
        await dispatch_fixture(ToolBlock("read_file", "file.txt"), {"output": "contents"}, enter=True)

    blocked, pending, read = journal.actions
    assert blocked.outcome["blocked"] and not blocked.execution_attempted
    assert pending.outcome["approval_pending"] and not pending.execution_attempted
    assert read.operation_succeeded and read.outcome["subprocess_exit_code"] is None


@pytest.fixture
def broker_channel():
    import socket
    from contextlib import contextmanager

    if sys.platform != "linux":
        pytest.skip("SEC-01 broker uses Linux Unix packet transport")

    @contextmanager
    def open_channel(timeout=1, max_frame_bytes=32, send_buffer=None, saturate=False):
        client_socket, broker_socket = socket.socketpair(type=socket.SOCK_SEQPACKET)
        broker_socket.setblocking(False)
        if send_buffer is not None:
            client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)
        if saturate:
            client_socket.setblocking(False)
            try:
                while True:
                    client_socket.send(b"queued")
            except BlockingIOError:
                pass
        client = WorkspaceBrokerClient(client_socket, max_frame_bytes=max_frame_bytes, timeout=timeout)
        try:
            yield client, broker_socket
        finally:
            client.close()
            broker_socket.close()

    return open_channel


def decode_synthetic_reply(reply):
    # The fixture stands in for security's eventual canonical bound decoder.
    if reply != b"one":
        raise ValueError("unmatched response")
    return "bound reply"


@pytest.mark.asyncio
async def test_broker_client_uses_one_private_channel_and_refuses_parallel_send(broker_channel):
    loop = asyncio.get_running_loop()
    with broker_channel() as (client, broker):
        with pytest.raises(ValueError):
            await client.exchange(b"x" * 33, decode_synthetic_reply, exchange_id="oversized")
        operation = asyncio.create_task(client.exchange(b"request", decode_synthetic_reply, exchange_id="one"))
        assert await loop.sock_recv(broker, 32) == b"request"
        with pytest.raises(BrokerUnavailable):
            await client.exchange(b"other", decode_synthetic_reply, exchange_id="unsent")
        await loop.sock_sendall(broker, b"one")
        assert await operation == "bound reply"
        assert client.uncertain_exchange_id is None


@pytest.mark.asyncio
async def test_broker_client_distinguishes_kernel_size_refusal_from_unknown(broker_channel):
    loop = asyncio.get_running_loop()
    with broker_channel(max_frame_bytes=8192, send_buffer=2048) as (client, broker):
        with pytest.raises(BrokerUnavailable, match="capacity"):
            await client.exchange(b"x" * 8192, decode_synthetic_reply, exchange_id="unsent")
        assert client.uncertain_exchange_id is None
        operation = asyncio.create_task(client.exchange(b"request", decode_synthetic_reply, exchange_id="one"))
        assert await loop.sock_recv(broker, 32) == b"request"
        await loop.sock_sendall(broker, b"one")
        assert await operation == "bound reply"


@pytest.mark.asyncio
async def test_broker_client_cleans_up_send_watch_when_cancelled(broker_channel):
    loop = asyncio.get_running_loop()
    with broker_channel(send_buffer=2048, saturate=True) as (client, broker):
        operation = asyncio.create_task(client.exchange(b"request", decode_synthetic_reply, exchange_id="one"))
        await asyncio.sleep(0)
        assert not operation.done()
        client.close()
        client.close()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert client.uncertain_exchange_id == "one"
        while packet := await loop.sock_recv(broker, 32):
            assert packet == b"queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "timeout", "wrong_binding", "oversize", "disconnect", "close"])
async def test_broker_client_poison_after_possible_send(broker_channel, failure):
    loop = asyncio.get_running_loop()
    with broker_channel(timeout=0.1 if failure == "timeout" else 1) as (client, broker):
        operation = asyncio.create_task(client.exchange(b"request", decode_synthetic_reply, exchange_id="one"))
        assert await loop.sock_recv(broker, 32) == b"request"
        if failure == "cancel":
            operation.cancel()
        elif failure == "close":
            client.close()
        elif failure == "wrong_binding":
            await loop.sock_sendall(broker, b"two")
        elif failure == "oversize":
            await loop.sock_sendall(broker, b"x" * 64)
        elif failure == "disconnect":
            broker.close()
        expected = asyncio.CancelledError if failure in ("cancel", "close") else BrokerOutcomeUnknown
        with pytest.raises(expected):
            await operation
        assert client.uncertain_exchange_id == "one"
        with pytest.raises(BrokerUnavailable):
            await client.exchange(b"other", decode_synthetic_reply, exchange_id="unsent")
        if failure != "disconnect":
            assert await loop.sock_recv(broker, 32) == b""


@pytest.mark.asyncio
async def test_typed_broker_client_round_trips_admission_status_and_revision_barrier(broker_channel):
    from src.workspace_broker.protocol import (
        BarrierAcknowledgment, PatchAdmission, RevisionBarrier, Settlement,
        StatusQuery, TargetReference, decode, encode,
    )

    admission = PatchAdmission(
        "operation", "dispatch", "request", "invocation", "action", "alice", "session",
        "project", "workspace", None, "revision", 5000, "seal", "generation", "patch",
        (TargetReference("new.txt", "add", new_bytes=b"draft"),),
    )
    witness = Settlement("uncertain_partial", "operation", admission.digest, admission.dispatch_id, True, ())
    query = StatusQuery(admission.operation_id, admission.digest, admission.dispatch_id)
    loop = asyncio.get_running_loop()
    with broker_channel(max_frame_bytes=4096) as (client, broker):
        for request, reply, call in (
            (admission, witness, client.submit_patch(admission)),
            (query, witness, client.patch_status(query)),
            (RevisionBarrier("barrier", "revised"), BarrierAcknowledgment("barrier", "revised"),
             client.acknowledge_revision(RevisionBarrier("barrier", "revised"))),
        ):
            operation = asyncio.create_task(call)
            assert decode(await loop.sock_recv(broker, 4096)) == request
            await loop.sock_sendall(broker, encode(reply))
            assert await operation == (None if isinstance(reply, BarrierAcknowledgment) else witness)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["dispatch", "transaction", "digest"])
async def test_typed_broker_client_rejects_mismatched_settlement(broker_channel, mismatch):
    from dataclasses import replace

    from src.workspace_broker.protocol import PatchAdmission, Settlement, TargetReference, encode

    admission = PatchAdmission(
        "operation", "dispatch", "request", "invocation", "action", "alice", "session",
        "project", "workspace", None, "revision", 5000, "seal", "generation", "patch",
        (TargetReference("new.txt", "add", new_bytes=b"draft"),),
    )
    loop = asyncio.get_running_loop()
    with broker_channel(max_frame_bytes=4096) as (client, broker):
        task = asyncio.create_task(client.submit_patch(admission))
        assert await loop.sock_recv(broker, 4096) == encode(admission)
        reply = Settlement("refused_before_entry", "operation", admission.digest, admission.dispatch_id, False, ())
        altered = {
            "dispatch": {"dispatch_id": "other-dispatch"},
            "transaction": {"transaction_id": "other-transaction"},
            "digest": {"operation_digest": "0" * 64},
        }[mismatch]
        other_reply = replace(reply, **altered)
        await loop.sock_sendall(broker, encode(other_reply))
        with pytest.raises(BrokerOutcomeUnknown):
            await task
        assert client.uncertain_exchange_id == admission.dispatch_id


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "query", "digest", "order", "missing"])
async def test_typed_broker_client_binds_target_seal(broker_channel, mismatch):
    from dataclasses import replace

    from src.workspace_broker.protocol import (
        SealedTarget, TargetSealQuery, TargetSealReply, decode, encode, seal_query_digest,
    )

    query = TargetSealQuery(
        "query", "request", "invocation", "action", "dispatch", "alice", "session",
        "project", "workspace", "revision", "patch", ("first.txt", "second.txt"),
    )
    targets = (SealedTarget("first.txt", True, "1" * 64), SealedTarget("second.txt", False, None))
    reply = TargetSealReply(query.query_id, "seal", "generation", seal_query_digest(query), targets)
    if mismatch:
        reply = replace(reply, **{
            "query": {"query_id": "other"},
            "digest": {"operation_digest": "0" * 64},
            "order": {"targets": targets[::-1]},
            "missing": {"targets": targets[:1]},
        }[mismatch])
    loop = asyncio.get_running_loop()
    with broker_channel(max_frame_bytes=4096) as (client, broker):
        task = asyncio.create_task(client.seal_targets(query))
        assert decode(await loop.sock_recv(broker, 4096)) == query
        await loop.sock_sendall(broker, encode(reply))
        if mismatch is None:
            assert await task == reply
        else:
            with pytest.raises(BrokerOutcomeUnknown):
                await task
            assert client.uncertain_exchange_id == query.query_id


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group fixture")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,command,scenario,expected_status,success",
    [
        ("bash", "printf ok", "normal", 0, True),
        ("bash", "exit 7", "normal", 7, False),
        ("bash", "printf ok", "teardown_uncertain", 1, False),
        ("bash", "sleep 30", "timeout", 124, False),
        ("bash", "printf never", "refused", 1, False),
        ("python", "print('output')", "child_failure", 1, False),
    ],
)
async def test_native_receipt_preserves_actual_process_exit(
    tmp_path, monkeypatch, tool, command, scenario, expected_status, success,
):
    from dataclasses import replace

    from src import containment, tool_execution
    from src.agent_runtime import process_resources
    from src.agent_tools import subprocess_tools
    from tests.process_resource_helpers import authorized_handler

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(tool_execution, "agent_cwd", lambda: str(workspace))
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "private" / "grants.json")
    monkeypatch.setattr(process_resources, "_LAUNCH_DIR", tmp_path / "private" / "launches")
    monkeypatch.setattr(containment, "CONTAINMENT_MODE", (
        containment.MODE_ENFORCING if scenario == "refused" else containment.MODE_REPORT_ONLY
    ))
    monkeypatch.setattr(containment, "MECHANISMS", tuple(
        mechanism for mechanism in containment.MECHANISMS if mechanism.name == "process_group"
    ))
    if scenario == "timeout":
        monkeypatch.setattr(subprocess_tools, "DEFAULT_BASH_TIMEOUT", 1)
    if scenario == "child_failure":
        monkeypatch.setattr(subprocess_tools, "_python_child_runtime_failure", lambda *_: "controlled failure")

    actual = []
    run = containment.run

    async def record_process(*args, **kwargs):
        result = await run(*args, **kwargs)
        actual.append(result.exit_code)
        if scenario == "teardown_uncertain":
            return replace(result, release=replace(result.release, dead=False))
        return result

    monkeypatch.setattr(containment, "run", record_process)
    handler = subprocess_tools.BashTool() if tool == "bash" else subprocess_tools.PythonTool()

    @record_action
    async def invoke(block):
        admitted = authorized_handler(handler.execute, workspace)
        return "native process", await dispatched(admitted(block.content, {"session_id": "test"}))

    journal = ActionJournal()
    with bind_journal(journal):
        _, result = await invoke(ToolBlock(tool, command))

    receipt = journal.actions[0].outcome
    assert receipt["success"] is success
    assert receipt["exit_code"] == result["exit_code"] == expected_status
    assert receipt["subprocess_exit_code"] == (actual[0] if actual else None)
    if scenario in ("teardown_uncertain", "child_failure"):
        assert receipt["subprocess_exit_code"] == 0
    if scenario == "timeout":
        assert result["timed_out"] is True
    if scenario == "refused":
        assert not actual


@pytest.mark.asyncio
async def test_broker_cancellation_after_commit_uses_status_after_restart(tmp_path, broker_channel):
    from src.workspace_broker.recovery import reconcile_patches
    from src.workspace_broker.authority import WorkspaceScope
    from src.agent_runtime.effects import OperationRef
    import os
    import time

    from src.workspace_broker.protocol import PatchAdmission, StatusQuery, TargetReference, TargetSealQuery, decode, encode
    from src.workspace_broker.server import BrokerScope, BrokerServer
    from src.workspace_broker.transactions import WorkspaceTransactions

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    for subdir in ("journal", "stage", "backup"):
        (state / subdir).mkdir(mode=0o700)
    seal_query = TargetSealQuery(
        "seal-query", "request", "invocation", "action", "action:execution:1", "alice", "session",
        "project", "workspace", "revision", "*** Begin Patch\n*** Add File: new.txt\n+draft\n*** End Patch",
        ("new.txt",),
    )
    created = workspace / "new.txt"
    loop = asyncio.get_running_loop()
    scope = BrokerScope("alice", "project", "workspace", "revision")
    # This fixture uses one OS process for the transport/storage composition.
    credentials = {"expected_broker_uid": os.geteuid(), "expected_application_uid": os.geteuid() + 1}

    def server_for(connection, transactions):
        return BrokerServer(connection=connection, transactions=transactions, scope=scope, **credentials)

    transactions = WorkspaceTransactions(workspace, state, **credentials)
    try:
        with broker_channel(max_frame_bytes=4096) as (client, broker):
            server = server_for(broker, transactions)
            operation = asyncio.create_task(client.seal_targets(seal_query))
            submitted_query = decode(await loop.sock_recv(broker, 4096))
            await loop.sock_sendall(broker, encode(server.dispatch(submitted_query)))
            seal = await operation
            assert not seal.targets[0].exists
            admission = PatchAdmission(
                "operation", seal_query.dispatch_id, seal_query.request_id, seal_query.invocation_id,
                seal_query.action_id, seal_query.owner, seal_query.session, seal_query.project,
                seal_query.workspace, None, seal_query.policy_revision, int(time.time() * 1000) + 60_000,
                seal.seal_id, seal.namespace_generation, seal_query.normalized_input,
                (TargetReference("new.txt", "add", new_bytes=b"draft\n"),),
            )
            log = EffectLog("a" * 32, directory=tmp_path / 'effects')
            claim = log.claim(effect_id="effect", action_id=admission.action_id,
                              operation=OperationRef("apply_patch", "", hashlib.sha256(admission.patch_text.encode()).hexdigest()))
            log.reserve_patch(claim, admission)
            assert 'draft' not in log.path.read_text()
            operation = asyncio.create_task(client.submit_patch(admission))
            submitted = decode(await loop.sock_recv(broker, 4096))
            assert submitted == admission
            recovery_key = StatusQuery(submitted.operation_id, submitted.digest, submitted.dispatch_id,
                                       submitted.namespace_generation)
            committed = server.dispatch(submitted)
            assert committed.kind == "verified_commit"
            original_inode = created.stat().st_ino
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
            assert client.uncertain_exchange_id == submitted.dispatch_id
    finally:
        transactions.close()

    reopened = WorkspaceTransactions(workspace, state, **credentials)
    try:
        with broker_channel(max_frame_bytes=4096) as (client, broker):
            log = EffectLog.load("a" * 32, directory=tmp_path / 'effects')
            assert not log.recover_interrupted()  # generic crash recovery must not consume this claim
            mounted = WorkspaceScope(str(workspace), "workspace", "alice", "project")
            operation = asyncio.create_task(reconcile_patches(log, client, mounted))
            query = decode(await loop.sock_recv(broker, 4096))
            assert query == recovery_key
            status = server_for(broker, reopened).dispatch(query)
            assert status == committed
            await loop.sock_sendall(broker, encode(status))
            await operation
            reopened_log = EffectLog.load(log.run_id, directory=log.path.parent)
            assert not reopened_log.pending_patches()
            assert reopened_log.history().latest_outcome("effect").broker_settlement.transaction_id == status.transaction_id
            # No second query or submission after a durable terminal record.
            await reconcile_patches(reopened_log, client, mounted)
    finally:
        reopened.close()
    assert created.read_bytes() == b"draft\n"
    assert created.stat().st_ino == original_inode
    assert list((state / "journal").iterdir()) == [state / "journal" / "operation.json"]


def _reserve_fixture_patch(journal, action, content):
    from src.workspace_broker.protocol import PatchAdmission, TargetReference

    admission = PatchAdmission("operation", str(action.dispatch_id), "request", "invocation", action.action_id,
                               "alice", "session", None, "workspace", None, "revision", 1, "seal", "generation",
                               content, (TargetReference("target.txt", "update", "1" * 64, b"next"),))
    journal.effects.reserve_patch(journal._dispatches[action.action_id].claim, admission)
    return admission


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,execution,impact",
    [
        ("refused_before_entry", ExecutionOutcome.NOT_EXECUTED, Impact.NONE),
        ("verified_commit", ExecutionOutcome.REPORTED_SUCCESS, Impact.POSSIBLE),
        ("verified_rollback", ExecutionOutcome.FAILED, Impact.POSSIBLE),
        ("uncertain_partial", ExecutionOutcome.INTERRUPTED, Impact.POSSIBLE),
    ],
)
async def test_broker_settlement_survives_effect_log_reopen(tmp_path, kind, execution, impact):
    from src.agent_runtime.journal import current_action_receipt, mark_dispatch
    from src.workspace_broker.authority import ValidatedBrokerOutcome
    from src.workspace_broker.protocol import TargetPoststate

    journal = ActionJournal()
    directory = tmp_path / "effects"
    journal.effects = EffectLog(journal.run_id, directory=directory)
    attempted = kind != "refused_before_entry"
    verified = kind in {"verified_commit", "verified_rollback"}
    digest = hashlib.sha256(b"next").hexdigest()
    witness = (TargetPoststate("target.txt", True, digest if kind == "verified_commit" else "1" * 64),) if verified else ()

    @record_action
    async def invoke(block):
        mark_dispatch()
        action = current_action_receipt()
        # This fixture supplies the in-process validated boundary type.
        # The security suites independently exercise construction in live Gate08.
        admission = _reserve_fixture_patch(journal, action, block.content)
        action._broker_outcome = ValidatedBrokerOutcome(
            kind, "operation", admission.digest, str(action.dispatch_id), "request", "invocation", action.action_id,
            "alice", "session", None, "workspace", None, "revision", "seal", "generation", block.content,
            attempted, (("target.txt", "update", "1" * 64, digest),), witness,
        )
        return "mock broker", {"output": "settlement", "exit_code": 0}

    with bind_journal(journal):
        _, result = await invoke(ToolBlock("apply_patch", PATCH))

    outcome = journal.actions[0].outcome
    assert outcome["broker_settlement"] == kind
    assert outcome["mutation_attempted"] is attempted
    assert outcome["success"] is outcome["durable_effect_verified"] is (kind == "verified_commit")
    assert outcome["effect_uncertain"] is (kind == "uncertain_partial")
    assert outcome["subprocess_exit_code"] is None
    assert result["exit_code"] == 0
    journal.effects = None
    history = EffectLog(journal.run_id, directory=directory).history()
    effect = history.latest_outcome(history.claims[0].effect_id)
    assert effect.execution is execution
    assert effect.impact is impact
    assert effect.broker_settlement.transaction_id == "operation"
    assert effect.broker_settlement.dispatch_id == str(journal.actions[0].dispatch_id)
    assert effect.broker_settlement.post_state == tuple((x.path, x.exists, x.sha256) for x in witness)


@pytest.mark.asyncio
async def test_broker_commit_without_durable_acknowledgement_stays_uncertain(tmp_path, monkeypatch):
    from src.agent_runtime.journal import current_action_receipt, mark_dispatch
    from src.workspace_broker.authority import ValidatedBrokerOutcome
    from src.workspace_broker.protocol import TargetPoststate

    journal = ActionJournal()
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / "effects")
    write = journal.effects._write

    def fail_outcome_write(kind, *args):
        if kind == "outcome":
            raise OSError("controlled effect append failure")
        return write(kind, *args)

    monkeypatch.setattr(journal.effects, "_write", fail_outcome_write)

    @record_action
    async def invoke(block):
        mark_dispatch()
        action = current_action_receipt()
        admission = _reserve_fixture_patch(journal, action, block.content)
        action._broker_outcome = ValidatedBrokerOutcome(
            "verified_commit", "operation", admission.digest, str(action.dispatch_id), "request", "invocation",
            action.action_id, "alice", "session", None, "workspace", None, "revision", "seal", "generation",
            block.content, True, (("target.txt", "update", "1" * 64, hashlib.sha256(b"next").hexdigest()),),
            (TargetPoststate("target.txt", True, hashlib.sha256(b"next").hexdigest()),),
        )
        return "mock broker", {"output": "committed", "exit_code": 0}

    with bind_journal(journal):
        _, result = await invoke(ToolBlock("apply_patch", PATCH))

    action = journal.actions[0]
    assert journal.effects.degraded
    assert not action.operation_succeeded and not action.outcome["durable_effect_verified"]
    assert result["effect_uncertain"] and result["success"] is False
    assert result["exit_code"] == 0
