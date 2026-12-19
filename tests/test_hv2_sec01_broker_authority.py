"""Operation identity and replay authority checks for the broker journal."""

import hashlib
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from src.workspace_broker.transactions import Mutation, TransactionError, WorkspaceTransactions
from src.workspace_broker.server import BrokerScope, BrokerServer, receive_frame, send_frame
from src.workspace_broker.authority import _apply_hunks, parse_patch
from src.workspace_broker.protocol import (
    PatchAdmission, ProtocolError, RevisionBarrier, Settlement, StatusQuery,
    TargetPoststate, TargetReference, TargetSealQuery, decode, encode,
)


def broker_dirs(tmp_path):
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    workspace.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    for name in ("journal", "stage", "backup"):
        (state / name).mkdir(mode=0o700)
    return workspace, state


def open_broker(workspace, state):
    return WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                                 expected_application_uid=os.geteuid() + 1)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_app_side_broker_authority_import_does_not_require_posix_fcntl():
    probe = subprocess.run(
        [sys.executable, "-c",
         "import builtins; original = builtins.__import__; "
         "builtins.__import__ = lambda name, *args, **kwargs: "
         "(_ for _ in ()).throw(ImportError('fcntl unavailable')) if name == 'fcntl' "
         "else original(name, *args, **kwargs); import src.workspace_broker.authority"],
        capture_output=True, text=True, check=False,
    )
    assert probe.returncode == 0, probe.stderr


@pytest.mark.parametrize("patch", [
    "*** Begin Patch\n*** Add File: nested/new.txt\n+hello\n+world\n*** End Patch",
    "*** Begin Patch\n*** Add File: empty.txt\n*** End Patch",
    "*** Begin Patch\n*** Delete File: old.txt\n*** End Patch",
    "*** Begin Patch\n*** Update File: old.txt\n@@\n-old\n+new\n*** End Patch",
    "*** Begin Patch\n*** Add File: new.txt\n+new\n*** Delete File: old.txt\n*** End Patch",
])
def test_broker_patch_grammar_matches_existing_producer(patch):
    from src.agent_tools.filesystem_tools import _apply_patch_hunks, _parse_agent_patch

    assert list(parse_patch(patch)) == _parse_agent_patch(patch)
    for operation in parse_patch(patch):
        if operation["kind"] == "update":
            assert _apply_hunks("old\n", operation["hunks"], operation["path"]) == _apply_patch_hunks(
                "old\n", operation["hunks"], operation["path"])


def test_identical_operation_replay_returns_record_without_reentry(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    mutation = (Mutation("result", "add", None, b"committed"),)
    first = tx.execute("operation", "1" * 64, mutation)
    replay = tx.execute("operation", "1" * 64, mutation)
    assert replay == first
    assert (workspace / "result").read_bytes() == b"committed"
    tx.close()


def test_reused_operation_id_with_altered_material_is_rejected(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    tx.execute("operation", "2" * 64, (Mutation("result", "add", None, b"approved material"),))
    with pytest.raises(TransactionError, match="altered material"):
        tx.execute("operation", "3" * 64, (Mutation("result", "add", None, b"different material"),))
    assert (workspace / "result").read_bytes() == b"approved material"
    tx.close()


def test_replayed_update_cannot_apply_to_changed_target(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "result").write_bytes(b"initial")
    tx = open_broker(workspace, state)
    mutation = (Mutation("result", "update", sha(b"initial"), b"approved"),)
    tx.execute("update", "4" * 64, mutation)
    (workspace / "result").write_bytes(b"outside change")
    replay = tx.execute("update", "4" * 64, mutation)
    assert replay["phase"] == "verified_commit"
    assert (workspace / "result").read_bytes() == b"outside change"
    tx.close()


def test_wire_digest_binds_exact_operation_and_target_bytes():
    base = dict(operation_id="op1", dispatch_id="dispatch1", request_id="request1",
                invocation_id="invocation1", action_id="action1", owner="alice",
                session="session1", project="project1", workspace="workspace1",
                approval_id=None, policy_revision="revision1", expires_at_ms=2000000000000,
                seal_id="seal1", namespace_generation="generation1",
                patch_text="*** Begin Patch\n*** Add File: result\n+one\n*** End Patch")
    first = PatchAdmission(**base, targets=(TargetReference("result", "add", None, b"one\n"),))
    altered = PatchAdmission(**base, targets=(TargetReference("result", "add", None, b"two\n"),))
    assert decode(encode(first)) == first
    assert first.digest != altered.digest
    with pytest.raises(ProtocolError, match="encoding"):
        decode(encode(first).replace(b"b25lCg==", b"%%%%"))
    assert decode(encode(StatusQuery("op1", first.digest, "dispatch1"))) == StatusQuery("op1", first.digest, "dispatch1")
    assert decode(encode(RevisionBarrier("barrier1", "revision2"))) == RevisionBarrier("barrier1", "revision2")


def test_wire_rejects_duplicate_keys_and_invalid_resource_paths():
    with pytest.raises(ProtocolError):
        TargetReference("../outside", "add", None, b"x")
    with pytest.raises(ProtocolError, match="duplicate key"):
        decode(b'{"type":"status_query","type":"status_query","version":1}')
    with pytest.raises(ProtocolError, match="inconsistent settlement"):
        Settlement("verified_rollback", "tx1", "a" * 64, "dispatch1", False,
                   (TargetPoststate("file", True, "b" * 64),))


def test_server_binds_exact_patch_and_durable_status(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", "project1", "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    patch = "*** Begin Patch\n*** Add File: result\n+one\n*** End Patch"
    query = TargetSealQuery("query1", "request1", "invocation1", "action1", "dispatch1",
                            "alice", "session1", "project1", "workspace1", "revision1",
                            patch, ("result",))
    seal = server.dispatch(query)
    assert decode(encode(seal)) == seal
    base = dict(operation_id="op1", dispatch_id="dispatch1", request_id="request1",
                invocation_id="invocation1", action_id="action1", owner="alice",
                session="session1", project="project1", workspace="workspace1",
                approval_id=None, policy_revision="revision1",
                expires_at_ms=int(time.time() * 1000) + 60000,
                seal_id=seal.seal_id, namespace_generation=seal.namespace_generation,
                patch_text=patch)
    admission = PatchAdmission(**base, targets=(TargetReference("result", "add", None, b"one\n"),))
    send_frame(right, admission)
    response = server.serve_once()
    assert decode(receive_frame(right)) == response
    assert response.kind == "verified_commit"
    assert (workspace / "result").read_bytes() == b"one\n"
    send_frame(right, StatusQuery("op1", admission.digest, "dispatch1"))
    assert server.serve_once() == response
    assert decode(receive_frame(right)) == response
    altered = PatchAdmission(**base, targets=(TargetReference("result", "add", None, b"two\n"),))
    with pytest.raises(TransactionError, match="altered material"):
        server.dispatch(altered)
    assert (workspace / "result").read_bytes() == b"one\n"
    left.close()
    right.close()
    tx.close()


def test_server_refuses_modified_patch_and_consumes_dispatch(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", None, "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    patch = "*** Begin Patch\n*** Add File: result\n+one\n*** End Patch"
    seal = server.dispatch(TargetSealQuery("query2", "request2", "invocation2", "action2", "dispatch2",
                                           "alice", "session2", None, "workspace1", "revision1",
                                           patch, ("result",)))
    admission = PatchAdmission("op2", "dispatch2", "request2", "invocation2", "action2",
                               "alice", "session2", None, "workspace1", None,
                               "revision1", int(time.time() * 1000) + 60000,
                               seal.seal_id, seal.namespace_generation,
                               patch, (TargetReference("result", "add", None, b"two\n"),))
    result = server.dispatch(admission)
    assert result.kind == "refused_before_entry"
    assert not (workspace / "result").exists()
    assert tx.status("op2", admission.digest, "dispatch2")["phase"] == "refused_before_entry"
    barrier = RevisionBarrier("barrier2", "revision2")
    assert server.dispatch(barrier).revision == "revision2"
    assert server.dispatch(PatchAdmission("op3", "dispatch3", "request3", "invocation3", "action3",
                                          "alice", "session2", None, "workspace1", None,
                                          "revision1", int(time.time() * 1000) + 60000,
                                          seal.seal_id, seal.namespace_generation,
                                          patch, (TargetReference("result", "add", None, b"one\n"),))).kind == "refused_before_entry"
    left.close()
    right.close()
    tx.close()


def test_revision_barrier_waits_for_entered_patch_commit(tmp_path, monkeypatch):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", None, "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    patch = "*** Begin Patch\n*** Add File: result\n+one\n*** End Patch"
    seal = server.dispatch(TargetSealQuery("query4", "request4", "invocation4", "action4", "dispatch4",
                                           "alice", "session4", None, "workspace1", "revision1",
                                           patch, ("result",)))
    admission = PatchAdmission("op4", "dispatch4", "request4", "invocation4", "action4",
                               "alice", "session4", None, "workspace1", None,
                               "revision1", int(time.time() * 1000) + 60000,
                               seal.seal_id, seal.namespace_generation,
                               patch, (TargetReference("result", "add", None, b"one\n"),))
    import src.workspace_broker.server as server_module
    original = server_module.validate_patch_targets
    validating = threading.Event()
    release = threading.Event()
    barrier_started = threading.Event()
    barrier_done = threading.Event()
    results = {}

    def held_validate(*args):
        validating.set()
        assert release.wait(2)
        return original(*args)

    monkeypatch.setattr(server_module, "validate_patch_targets", held_validate)

    def apply():
        results["patch"] = server.dispatch(admission)

    def revoke():
        barrier_started.set()
        results["barrier"] = server.dispatch(RevisionBarrier("barrier4", "revision2"))
        barrier_done.set()

    writer = threading.Thread(target=apply)
    barrier = threading.Thread(target=revoke)
    writer.start()
    assert validating.wait(2)
    barrier.start()
    assert barrier_started.wait(2)
    assert not barrier_done.wait(0.05)
    release.set()
    writer.join(2)
    barrier.join(2)
    assert results["patch"].kind == "verified_commit"
    assert results["barrier"].revision == "revision2"
    assert (workspace / "result").read_bytes() == b"one\n"
    left.close()
    right.close()
    tx.close()


def test_same_content_inode_replacement_invalidates_earlier_seal(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "target").write_bytes(b"old\n")
    original_inode = os.stat(workspace / "target").st_ino
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", None, "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)

    def admitted_update(suffix, replacement):
        patch = f"*** Begin Patch\n*** Update File: target\n@@\n-old\n+{replacement}\n*** End Patch"
        query = TargetSealQuery("query" + suffix, "request" + suffix,
                                "invocation" + suffix, "action" + suffix,
                                "dispatch" + suffix, "alice", "session1", None,
                                "workspace1", "revision1", patch, ("target",))
        seal = server.dispatch(query)
        return PatchAdmission("op" + suffix, "dispatch" + suffix, "request" + suffix,
                              "invocation" + suffix, "action" + suffix,
                              "alice", "session1", None, "workspace1", None,
                              "revision1", int(time.time() * 1000) + 60000,
                              seal.seal_id, seal.namespace_generation, patch,
                              (TargetReference("target", "update", sha(b"old\n"),
                                               (replacement + "\n").encode()),))

    earlier = admitted_update("early", "new")
    replacement = admitted_update("replace", "old")
    assert server.dispatch(replacement).kind == "verified_commit"
    assert (workspace / "target").read_bytes() == b"old\n"
    assert os.stat(workspace / "target").st_ino != original_inode
    assert server.dispatch(earlier).kind == "refused_before_entry"
    assert (workspace / "target").read_bytes() == b"old\n"
    left.close()
    right.close()
    tx.close()


def test_forged_broker_seal_cannot_publish(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", None, "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    patch = "*** Begin Patch\n*** Add File: result\n+one\n*** End Patch"
    forged = PatchAdmission("opfake", "dispatchfake", "requestfake", "invocationfake",
                            "actionfake", "alice", "session1", None, "workspace1", None,
                            "revision1", int(time.time() * 1000) + 60000,
                            "invented", server.namespace_generation, patch,
                            (TargetReference("result", "add", None, b"one\n"),))
    result = server.dispatch(forged)
    assert result.kind == "refused_before_entry"
    assert not (workspace / "result").exists()
    assert tx.status("opfake", forged.digest, "dispatchfake")["mutation_attempted"] is False
    left.close()
    right.close()
    tx.close()


@pytest.mark.parametrize("prior,kind,patch,new_bytes,expected_kind,expected_bytes", [
    (b"old\r\n", "update", "*** Begin Patch\n*** Update File: target\n@@\n-old\n+new\n*** End Patch",
     b"new\n", "refused_before_entry", b"old\r\n"),
    (b"\xff", "delete", "*** Begin Patch\n*** Delete File: target\n*** End Patch",
     None, "refused_before_entry", b"\xff"),
])
def test_broker_rejects_unsupported_text_without_mutation(tmp_path, prior, kind, patch,
                                                         new_bytes, expected_kind, expected_bytes):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "target").write_bytes(prior)
    tx = open_broker(workspace, state)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=left, transactions=tx,
                          scope=BrokerScope("alice", None, "workspace1", "revision1"),
                          expected_broker_uid=os.geteuid(),
                          expected_application_uid=os.geteuid() + 1)
    query = TargetSealQuery("querytext", "requesttext", "invocationtext", "actiontext",
                            "dispatchtext", "alice", "session1", None, "workspace1",
                            "revision1", patch, ("target",))
    seal = server.dispatch(query)
    admission = PatchAdmission("optext", "dispatchtext", "requesttext", "invocationtext",
                               "actiontext", "alice", "session1", None, "workspace1", None,
                               "revision1", int(time.time() * 1000) + 60000,
                               seal.seal_id, seal.namespace_generation, patch,
                               (TargetReference("target", kind, sha(prior), new_bytes),))
    assert server.dispatch(admission).kind == expected_kind
    assert (workspace / "target").read_bytes() == expected_bytes
    left.close()
    right.close()
    tx.close()


def test_absent_status_requires_original_quiescent_generation(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    scope = BrokerScope('alice', None, 'selected', 'r1')
    credentials = dict(expected_broker_uid=os.geteuid(), expected_application_uid=os.geteuid()+1)
    patch = '*** Begin Patch\n*** Add File: result\n+draft\n*** End Patch'
    def open_server(connection):
        return BrokerServer(connection=connection, transactions=open_broker(workspace, state),
                            scope=scope, **credentials)
    left, right = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with left, right:
        server = open_server(left)
        try:
            seal = server.dispatch(TargetSealQuery('seal', 'req', 'inv', 'action', 'dispatch', 'alice',
                                                   'session', None, 'selected', 'r1', patch, ('result',)))
            query = StatusQuery('unsent', 'a'*64, 'dispatch', seal.namespace_generation)
            assert decode(encode(query)) == query
            with pytest.raises(ProtocolError, match='non-entry'):
                server.dispatch(query)
        finally:
            server.transactions.close()
        server = open_server(left)
        try:
            assert server.dispatch(query).kind == 'refused_before_entry'
            for generation in (None, 'other-backing'):
                with pytest.raises(ProtocolError, match='non-entry'):
                    server.dispatch(StatusQuery('unsent', 'a'*64, 'dispatch', generation))
            assert not list((state / 'journal').iterdir()) and not (workspace / 'result').exists()
        finally:
            server.transactions.close()
