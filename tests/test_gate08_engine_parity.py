"""Main and compact engine parity for ordinary exact operation approval."""

import hashlib
import json
import os
import socket
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority, active_request_authority, bind_request_authority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal, bind_journal, mark_dispatch, record_dispatch_result
from src.agent_runtime.journal import current_action_receipt
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation, current_invocation
from src.agent_runtime.resource_binding import resolve_filesystem_operation
from src.agent_runtime.resource_binding import active_resource_operation
from src.agent_runtime.resources import FilesystemRoot, NativeBackendResource, ResourceIdentityError
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_capabilities import tool_result_is_successful
from tests.runtime_evidence_helpers import server_authorized_executor
from src.workspace_broker.authority import (
    WorkspaceScope, broker_outcome, record_broker_outcome,
    record_verified_broker_commit,
)
from src.workspace_broker.protocol import RevisionBarrier
from src.workspace_broker.server import BrokerScope, BrokerServer
from src.workspace_broker.transactions import WorkspaceTransactions


SCENARIOS = [
    pytest.param(
        "Send an email to Bob saying hello, with subject hi.", "send_email",
        {"to": "bob@example.invalid", "subject": "hi", "body": "hello"}, id="send-now",
    ),
    pytest.param(
        "Reply to email UID 42 saying hello, and send it.", "reply_to_email",
        {"uid": "42", "body": "hello"}, id="reply",
    ),
    pytest.param(
        "Delete email UID 42.", "delete_email", {"uid": "42"}, id="delete",
    ),
]


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's strict authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("result, expected", [
    ({"output": "saved"}, True),
    ({"output": "failed", "exit_code": False}, False),
    ({"error": "failed", "exit_code": 1}, False),
])
async def test_gate08_classifies_only_entered_application_dispatch(monkeypatch, result, expected):
    async def inert_dispatch(_block, **_kwargs):
        mark_dispatch()
        return "todowrite: synthetic", result

    monkeypatch.setattr("src.tool_execution._execute_tool_block_impl", inert_dispatch)
    authority = replace(
        RequestAuthority.empty(owner="alice", session_id="session-1"),
        grants=(OperationGrant("todowrite"),),
        backend_resources=(NativeBackendResource("todowrite"),),
    )
    journal = ActionJournal()
    with bind_journal(journal), bind_request_authority(authority):
        await execute_tool_block(
            ToolBlock("todowrite", "synthetic"), owner="alice", session_id="session-1",
            request_authority=authority, security_context=ToolRunSecurityContext(),
        )
    assert len(journal.actions) == 1
    assert journal.actions[0].dispatch_classified
    assert journal.actions[0].outcome["success"] is expected
    assert journal.actions[0].outcome["subprocess_exit_code"] is None


@pytest.mark.asyncio
async def test_gate08_preserves_producer_attested_process_status(monkeypatch):
    async def inert_dispatch(_block, **_kwargs):
        mark_dispatch()
        record_dispatch_result(succeeded=False, subprocess_exit_code=7)
        return "todowrite: synthetic", {"output": "failed", "exit_code": 1}

    monkeypatch.setattr("src.tool_execution._execute_tool_block_impl", inert_dispatch)
    authority = replace(
        RequestAuthority.empty(owner="alice", session_id="session-1"),
        grants=(OperationGrant("todowrite"),),
        backend_resources=(NativeBackendResource("todowrite"),),
    )
    journal = ActionJournal()
    with bind_journal(journal), bind_request_authority(authority):
        await execute_tool_block(
            ToolBlock("todowrite", "synthetic"), owner="alice", session_id="session-1",
            request_authority=authority, security_context=ToolRunSecurityContext(),
        )
    assert journal.actions[0].outcome["subprocess_exit_code"] == 7
    assert journal.actions[0].outcome["success"] is False


def test_boolean_exit_status_cannot_claim_success():
    assert not tool_result_is_successful({"output": "synthetic", "exit_code": False})


@pytest.mark.asyncio
async def test_patch_without_recorded_post_state_does_not_claim_verified_success(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda _owner: True)
    monkeypatch.setattr("src.agent_runtime.journal.record_local_patch_post_state", lambda: None)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_text("old\n")
    journal = ActionJournal(workspace=str(workspace))
    patch = "*** Begin Patch\n*** Update File: target.txt\n@@\n-old\n+new\n*** End Patch"
    with bind_journal(journal):
        _, result = await server_authorized_executor(execute_tool_block)(
            ToolBlock("apply_patch", patch), workspace=str(workspace), owner="alice",
            security_context=ToolRunSecurityContext(),
        )
    assert target.read_text() == "new\n"
    assert result["backend_reported_exit_code"] == 0
    assert result["exit_code"] == 0
    assert result["operation_settlement"] == "unverified"
    assert result["effect_uncertain"] is True
    from backend.agent.compact_responses import preview_tool_result_text
    from src.agent_runtime.canonical_results import result_projection
    from src.tool_execution import format_tool_result

    block = ToolBlock("apply_patch", patch)
    message = result["settlement_message"]
    assert preview_tool_result_text(result, "apply_patch", {}) == message
    assert result_projection(block, result, "call1")[0] == message
    assert format_tool_result("apply_patch: EXECUTED", result) == message

    from backend.agent.evidence import EvidenceLedger
    from src.agent_runtime.completion import completion_answer

    ledger = EvidenceLedger.from_tool_events(journal.evidence_events())
    answer, _ = completion_answer("Done.", ledger, ledger.evaluate())
    assert message in answer
    assert "Done." not in answer
    assert result.get("error") is None
    assert journal.actions[0].execution_attempted is True
    assert journal.actions[0].operation_succeeded is False
    assert journal.actions[0].outcome["exit_code"] == 0
    assert journal.actions[0].outcome["subprocess_exit_code"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_case", ["commit", "tamper", "rollback", "refused", "uncertain", "disk_failure"])
async def test_gate08_credits_only_matching_private_broker_commit(tmp_path, monkeypatch,
                                                                   broker_case):
    workspace = tmp_path / "workspace"
    state = tmp_path / "broker_state"
    workspace.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    for name in ("journal", "stage", "backup"):
        (state / name).mkdir(mode=0o700)
    target = workspace / "target.txt"
    target.write_bytes(b"old\n")
    transactions = WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                                         expected_application_uid=os.geteuid() + 1)
    broker_end, client_end = socket.socketpair(type=socket.SOCK_SEQPACKET)
    broker = BrokerServer(connection=broker_end, transactions=transactions,
                          scope=BrokerScope("alice", None, "workspace-test", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    authority = RequestAuthority(
        "broker-test-request", "alice", "session-1", str(workspace),
        grants=(OperationGrant("apply_patch"),),
        resource_roots=(FilesystemRoot.seal(workspace, owner="alice"),),
        backend_resources=(NativeBackendResource("apply_patch"),),
        owned_scopes=(), launch_scopes=(), job_resources=(),
        browser_sessions=(), browser_pages=(),
    )
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=tmp_path / "effects")
    invocation = ExecutionInvocation(journal, authority)
    patch = "*** Begin Patch\n*** Update File: target.txt\n@@\n-old\n+new\n*** End Patch"

    async def broker_dispatch(_block, **_kwargs):
        mark_dispatch()
        action = current_action_receipt()
        dispatch_authority = active_request_authority()
        operation = active_resource_operation().operation
        from src.workspace_broker.producer import prepare_patch
        # Broker core is real; AF_UNIX framing has its own integration tests.
        class Channel:
            async def seal_targets(self, query):
                return broker.dispatch(query)

            async def read_target(self, query):
                return broker.dispatch(query)

        if broker_case == "disk_failure":
            write = journal.effects._write
            def fail_reservation(kind, record):
                if kind == "pending_patch":
                    raise OSError("synthetic pre-send fsync failure")
                write(kind, record)
            monkeypatch.setattr(journal.effects, "_write", fail_reservation)
        admission = await prepare_patch(
            Channel(), authority=dispatch_authority, operation=operation, action=action, invocation=current_invocation(),
            scope=WorkspaceScope(str(workspace), "workspace-test", "alice", None),
            policy_revision="revision1", expires_at_ms=int(time.time() * 1000) + 60_000,
        )
        # The exact status key must already be on disk before the mutation leaves Gate08.
        reopened = EffectLog.load(journal.run_id, directory=tmp_path / "effects")
        pending, = reopened.pending_patches()
        assert pending.query.operation_digest == admission.digest
        assert pending.query.dispatch_id == admission.dispatch_id
        assert not reopened.recover_interrupted()
        assert target.read_bytes() == b"old\n"
        if broker_case in {"rollback", "uncertain"}:
            original_execute = transactions.execute

            def rollback_after_publication(*args, **kwargs):
                def interrupt(point):
                    if point == "mutated:target.txt":
                        raise OSError("synthetic interruption")
                return original_execute(*args, checkpoint=interrupt, **kwargs)

            monkeypatch.setattr(transactions, "execute", rollback_after_publication)
            if broker_case == "uncertain":
                monkeypatch.setattr(transactions, "_rollback",
                                    lambda _record: (_ for _ in ()).throw(OSError("restore unavailable")))
        if broker_case == "refused":
            broker.dispatch(RevisionBarrier("barrier-revoked", "revision2"))
        settlement = broker.dispatch(admission)
        if broker_case == "tamper":
            settlement = replace(settlement, operation_digest="0" * 64)
            with pytest.raises(ValueError, match="matching verified disposition"):
                record_verified_broker_commit(admission=admission, settlement=settlement,
                                              authority=dispatch_authority, operation=operation,
                                              action=action, invocation=invocation)
        elif broker_case in {"rollback", "refused", "uncertain"}:
            assert settlement.kind == {"rollback": "verified_rollback",
                                       "refused": "refused_before_entry",
                                       "uncertain": "uncertain_partial"}[broker_case]
            outcome = record_broker_outcome(admission=admission, settlement=settlement,
                                            authority=dispatch_authority, operation=operation,
                                            action=action, invocation=invocation)
            assert outcome.mutation_attempted is (broker_case != "refused")
            if broker_case == "rollback":
                assert outcome.post_state[0].sha256 == hashlib.sha256(b"old\n").hexdigest()
            return "apply_patch: FAILED", {"error": "broker did not commit", "exit_code": 1}
        else:
            record_verified_broker_commit(admission=admission, settlement=settlement,
                                          authority=dispatch_authority, operation=operation,
                                          action=action, invocation=invocation)
        return "apply_patch: EXECUTED", {"output": "broker commit", "exit_code": 0}

    monkeypatch.setattr("src.tool_execution._execute_tool_block_impl", broker_dispatch)
    with bind_invocation(invocation), bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("apply_patch", patch), workspace=str(workspace), owner="alice",
            session_id="session-1", request_authority=authority,
            security_context=ToolRunSecurityContext(),
        )
    if broker_case == "disk_failure":
        assert not journal.actions[0].operation_succeeded
        assert target.read_bytes() == b"old\n"
        assert not list((state / "journal").iterdir())
        broker_end.close()
        client_end.close()
        transactions.close()
        return
    assert result["exit_code"] == (0 if broker_case in {"commit", "tamper"} else 1)
    assert result["operation_settlement"] == {
        "commit": "verified_commit", "rollback": "verified_rollback",
        "refused": "refused_before_entry", "uncertain": "uncertain_partial", "tamper": "unverified",
    }[broker_case]
    assert result["success"] is (broker_case == "commit")
    assert target.read_bytes() == (b"old\n" if broker_case in {"rollback", "refused"} else b"new\n")
    assert journal.actions[0].operation_succeeded is (broker_case == "commit")
    assert (broker_outcome(journal.actions[0]) is None) is (broker_case == "tamper")
    if broker_case != "tamper":
        projected = broker_outcome(journal.actions[0]).to_dict()
        assert projected["kind"] == {"commit": "verified_commit", "rollback": "verified_rollback",
                                     "refused": "refused_before_entry", "uncertain": "uncertain_partial"}[broker_case]
        assert projected["dispatch_id"] == str(journal.actions[0].dispatch_id)
        assert "normalized_input" not in projected
        if broker_case in {"commit", "rollback"}:
            assert projected["post_state"][0]["path"] == "target.txt"
        else:
            assert projected["post_state"] == []
    assert journal.actions[0].outcome["subprocess_exit_code"] is None
    broker_end.close()
    client_end.close()
    transactions.close()


@pytest.mark.asyncio
async def test_gate08_dispatches_the_authorized_structured_input(monkeypatch):
    received = []

    async def inert_dispatch(block, **_kwargs):
        received.append(block)
        return "todowrite: recorded", {"output": "recorded", "exit_code": 0}

    monkeypatch.setattr("src.tool_execution._execute_tool_block_impl", inert_dispatch)
    authority = replace(
        RequestAuthority.empty(owner="alice", session_id="session-1"),
        grants=(OperationGrant("todowrite"),),
        backend_resources=(NativeBackendResource("todowrite"),),
    )
    raw = '{ "todos" : [ { "content" : "synthetic", "status" : "pending" } ] }'
    with bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("todowrite", raw), owner="alice", session_id="session-1",
            request_authority=authority, security_context=ToolRunSecurityContext(),
        )
    assert result["exit_code"] == 0
    assert len(received) == 1
    assert received[0].content == json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))

    received.clear()
    with bind_request_authority(authority):
        _, denied = await execute_tool_block(
            ToolBlock("todowrite", '{"todos":[],"todos":[{"content":"changed"}]}'),
            owner="alice", session_id="session-1", request_authority=authority,
            security_context=ToolRunSecurityContext(),
        )
    assert denied["blocked"] is True
    assert received == []


def test_sealed_file_descriptor_survives_path_substitution(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_text("old")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "target.txt", "content": "new"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")

    with bound.open_file(str(target)) as fd:
        target.rename(workspace / "detached.txt")
        target.symlink_to(outside)
        os.ftruncate(fd, 0)
        os.write(fd, b"new")
    assert outside.read_text() == "outside"
    assert (workspace / "detached.txt").read_text() == "new"
    with pytest.raises((ResourceIdentityError, ValueError, OSError)):
        with bound.open_file(str(target)):
            pass


def test_sealed_file_descriptor_refuses_incomplete_new_target(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "new" / "nested" / "target.txt"
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "new/nested/target.txt", "content": "ok"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    with pytest.raises((ResourceIdentityError, ValueError)):
        with bound.open_file(str(target), create_parents=True):
            pass
    assert not target.parent.exists()


def test_sealed_read_descriptor_survives_source_substitution(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source.txt"
    source.write_text("sealed")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    operation = ExactOperation.normalize("read_file", json.dumps({"path": "source.txt"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    with bound.open_file(str(source), read_only=True) as fd:
        source.rename(workspace / "detached.txt")
        source.symlink_to(outside)
        assert os.read(fd, 100) == b"sealed"
    with pytest.raises((ResourceIdentityError, ValueError, OSError)):
        with bound.open_file(str(source), read_only=True):
            pass


def test_sealed_write_only_descriptor_preserves_target_identity(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_text("old")
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "target.txt", "content": "new"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    with bound.open_file(str(target), write_only=True) as fd:
        with pytest.raises(OSError):
            os.read(fd, 1)
        os.ftruncate(fd, 0)
        os.write(fd, b"new")
    assert target.read_text() == "new"
    with pytest.raises(ValueError):
        with bound.open_file(str(target), read_only=True, write_only=True):
            pass


def test_sealed_missing_target_publishes_complete_bytes_exclusively(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "new" / "draft.txt"
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "new/draft.txt", "content": "complete"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    actual_link = os.link

    def observe_publication(source, destination, **kwargs):
        assert destination == target.name
        assert not target.exists()
        assert source.startswith("/proc/self/fd/")
        with open(source, "rb") as staged:
            assert staged.read() == b"complete"
        return actual_link(source, destination, **kwargs)

    monkeypatch.setattr("src.agent_runtime.resource_binding.os.link", observe_publication)
    published = bound.publish_new_file(str(target), b"complete", create_parents=True)
    assert target.read_bytes() == b"complete"
    info = target.stat()
    assert (published.device, published.inode) == (info.st_dev, info.st_ino)
    assert list(target.parent.glob(".odysseus-stage-*")) == []


def test_sealed_missing_target_refuses_substituted_leaf(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "draft.txt"
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "draft.txt", "content": "complete"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    actual_link = os.link

    def substitute_before_publication(source, destination, **kwargs):
        target.symlink_to(outside)
        return actual_link(source, destination, **kwargs)

    monkeypatch.setattr("src.agent_runtime.resource_binding.os.link", substitute_before_publication)
    with pytest.raises(FileExistsError):
        bound.publish_new_file(str(target), b"complete")
    assert outside.read_text() == "outside"
    assert target.is_symlink()
    assert list(workspace.glob(".odysseus-stage-*")) == []


def test_sealed_publication_detects_detached_parent_without_outside_effect(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    parent = workspace / "parent"
    parent.mkdir(parents=True)
    target = parent / "draft.txt"
    outside = tmp_path / "outside"
    outside.mkdir()
    operation = ExactOperation.normalize("write_file", json.dumps({"path": "parent/draft.txt", "content": "complete"}))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(str(workspace)),),
                                         workspace=str(workspace), request_id="synthetic")
    actual_link = os.link

    def substitute_parent(source, destination, **kwargs):
        parent.rename(workspace / "detached")
        parent.symlink_to(outside, target_is_directory=True)
        return actual_link(source, destination, **kwargs)

    monkeypatch.setattr("src.agent_runtime.resource_binding.os.link", substitute_parent)
    with pytest.raises((ResourceIdentityError, ValueError, OSError)):
        bound.publish_new_file(str(target), b"complete")
    assert not (outside / "draft.txt").exists()
    assert (workspace / "detached" / "draft.txt").read_bytes() == b"complete"


@pytest.fixture
def inert_email_backend(monkeypatch):
    """Resolve email to a stable inert resource; no executor or network call."""
    from unittest.mock import AsyncMock

    from src import tool_execution, tool_utils
    from src import tool_security
    from src.agent_runtime.resources import ExternalResource
    from src.turn_contract import canonical_tool

    def resource_identity(name):
        return ExternalResource(
            "mcp", "stdio:inert-email", "email", canonical_tool(name),
            "gate08-parity", owner="alice",
        )

    manager = SimpleNamespace(
        resource_identity=resource_identity,
        get_all_openai_schemas=lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(tool_utils, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda _owner: True)
    executor = AsyncMock(return_value=("email: inert", {"output": "inert", "exit_code": 0}))
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", executor)
    from src.tool_approvals import tool_approval_store
    before = set(tool_approval_store._pending)
    yield executor
    for approval_id in set(tool_approval_store._pending) - before:
        pending = tool_approval_store.peek(approval_id)
        if pending is not None:
            tool_approval_store.consume(approval_id, decision='deny', owner=pending.owner,
                                        session_id=pending.session_id)


def _capture_proposals(monkeypatch):
    from backend.agent import approval_flow

    captured = []
    real = approval_flow.propose_exact_operation

    def record(**kwargs):
        card = real(**kwargs)
        captured.append((kwargs["operation"], card))
        return card

    monkeypatch.setattr(approval_flow, "propose_exact_operation", record)
    return captured


def _assert_card(captured, *, tool, args):
    assert len(captured) == 1, captured
    operation, card = captured[0]
    assert operation.tool == tool
    assert json.loads(operation.input) == args
    pending = tool_approval_store.peek(card["approval_id"])
    assert pending is not None and pending.exact_only
    assert pending.tool_name.rsplit("__", 1)[-1] == tool
    assert json.loads(pending.content) == args
    assert card["action"]["tool"].rsplit("__", 1)[-1] == tool
    assert len(card["options"]) == 2
    return pending


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_text", "tool", "args"), SCENARIOS)
async def test_main_engine_proposes_then_executes_only_the_sealed_email_once(
    monkeypatch, inert_email_backend, user_text, tool, args,
):
    from tests.hv2_g07_route_harness import observe_loop, run_route

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    captured = _capture_proposals(monkeypatch)
    obs = await run_route(
        monkeypatch, case_id="ordinary-email-approval", message=user_text,
        session_model="gpt-4o", endpoint_url="http://127.0.0.1:9/v1",
    )
    assert obs.contract_present
    # The route harness intentionally records a short loop user message for
    # broad characterization; this parity test exercises the real request.
    obs.loop_args = (*obs.loop_args[:2], [{"role": "user", "content": user_text}], *obs.loop_args[3:])

    proposed = await observe_loop(monkeypatch, obs, [[(tool, args)]])
    assert tool in proposed.provider_tools_by_round[0]
    assert proposed.dispatched == []
    pending = _assert_card(captured, tool=tool, args=args)

    exact = tool_approval_store.consume(
        pending.approval_id, decision="approve", owner="alice", session_id="session-1",
    )
    assert exact is not None and not exact.allow_remaining_actions
    continuation = dict(obs.loop_kwargs)
    continuation.update(
        exact_approval=exact,
        turn_contract=None,
        relevant_tools=set(pending.selected_tools),
    )
    approved_obs = type(obs)(**{**obs.__dict__, "loop_kwargs": continuation})
    executed = await observe_loop(monkeypatch, approved_obs, [])
    assert executed.dispatched == [(pending.tool_name, pending.content)]

    replayed = await observe_loop(monkeypatch, approved_obs, [])
    assert replayed.dispatched == []


@pytest.mark.asyncio
async def test_bulk_email_shortcut_surfaces_first_exact_approval_and_stops(monkeypatch, inert_email_backend):
    from tests.hv2_g07_route_harness import observe_loop, run_route
    from src.turn_contract import canonical_tool
    text = 'delete all my traffic monitor emails'
    obs = await run_route(monkeypatch, case_id='bulk-shortcut', message=text,
        session_model='gpt-4o', endpoint_url='http://127.0.0.1:9/v1')
    obs.loop_args = (*obs.loop_args[:2], [{'role': 'user', 'content': text}], *obs.loop_args[3:])
    obs.loop_kwargs['relevant_tools'] = {'mcp__email__search_emails', 'mcp__email__bulk_email'}
    # Two backend-selected accounts prove the first card stops the shortcut:
    # a second unapproved chunk must neither execute nor supersede its card.
    found = '''Found 2 email(s):
1. **Traffic monitor stale**
   UID: 101
   Account: Primary Inbox <alice@example.invalid>
2. **Traffic monitor active**
   UID: 202
   Account: Research Mail <research@example.invalid>
'''
    before = set(tool_approval_store._pending)
    # Canonical execution lets the model choose the lookup and proposal;
    # it must stop at the first card before a later account proposal.
    lookup, mutation = 'search_emails', 'bulk_email'
    loop = await observe_loop(monkeypatch, obs, [
        [(lookup, {'query': 'traffic monitor'})],
        [(mutation, {'action': 'delete', 'uids': ['101'], 'account': 'alice@example.invalid'})],
        [(mutation, {'action': 'delete', 'uids': ['202'], 'account': 'research@example.invalid'})],
    ], results={'search_emails': found})
    assert [canonical_tool(tool) for tool, _ in loop.dispatched] == ['search_emails']
    cards = [event['data'] for event in loop.events if event.get('type') == 'ask_user']
    assert len(cards) == 1, loop.events
    created = set(tool_approval_store._pending) - before
    assert created == {cards[0]['approval_id']}
    pending = tool_approval_store.peek(cards[0]['approval_id'])
    assert pending.exact_only and canonical_tool(pending.tool_name) == 'bulk_email'
    assert json.loads(pending.content)['uids'] == ['101']
