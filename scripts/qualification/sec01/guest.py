"""Offline v2 client and server smoke under distinct guest credentials."""
import asyncio
import ctypes
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import time

from src.workspace_broker.delivery import control_pair, deliver_channels, receive_channel, Principal
from src.workspace_broker.recovery import reconcile_store
from src.workspace_broker.authority import WorkspaceScope
from src.agent_runtime.effects import OperationRef
from src.agent_runtime.effect_log import EffectLog
from src.workspace_broker.client import WorkspaceBrokerClient
from src.workspace_broker.protocol import (
    MAX_FRAME_BYTES, MAX_TARGET_READ_BYTES, PatchAdmission, StatusQuery, TargetReadQuery,
    TargetReference, TargetSealQuery, encode,
)
from src.workspace_broker.server import BrokerScope, BrokerServer
from src.workspace_broker.transactions import WorkspaceTransactions

APP_UID, BROKER_UID = 2000, 2001
PROJECT = "guest-project" if Path("/project-bound").exists() else None
SCOPE = BrokerScope("synthetic-owner", PROJECT, "workspace", "initial")
WORKSPACE, STATE = Path("/disk/backing/files"), Path("/disk/backing/state")
STORE_BACKING = Path("/disk/application/effects")
PRIVATE = Path("/run-private")
# What the application sees as its workspace: an empty, root-owned directory.
# The files exist only behind the broker.
APP_WORKSPACE = Path("/app-workspace")
APPLICATION = Path("/application.py").is_file()
STORE = PRIVATE / "effects"
RUN_ID = "a" * 32
BODY = b"fixture line\n" * 60_400
OLD, NEW, NEWER = b"old\n" + BODY, b"new\n" + BODY, b"newer\n" + BODY
CRASH_AFTER_COMMIT = 75
PATCH = "*** Begin Patch\n*** Update File: draft.txt\n@@\n-old\n+new\n*** End Patch"


def enter(uid):
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE")


def mount_application_store():
    # Trusted guest bootstrap. Make the bind private before dropping credentials.
    clone_newns = 0x00020000
    if ctypes.CDLL(None, use_errno=True).unshare(clone_newns) != 0:
        raise OSError(ctypes.get_errno(), "unshare mount namespace")
    subprocess.run(["/bin/busybox", "mount", "--make-rprivate", "/"], check=True)
    subprocess.run(["/bin/busybox", "mount", "--bind", STORE_BACKING, PRIVATE], check=True)


def child(uid, operation, *, private_store=False):
    pid = os.fork()
    if pid != 0:
        return pid
    try:
        if private_store:
            mount_application_store()
        enter(uid)
        operation()
    except BaseException:
        import traceback
        traceback.print_exc()
        os._exit(1)
    os._exit(0)


def wait(pid, expected=0):
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != expected:
        raise RuntimeError(f"Guest child {pid} failed with status {status}")


def serve(control, supervisor):
    tx = WorkspaceTransactions(WORKSPACE, STATE, expected_broker_uid=BROKER_UID, expected_application_uid=APP_UID)
    if tx._blocked:
        raise RuntimeError('Broker recovery unresolved')
    with control:
        sock = receive_channel(control, role='broker', expected_uid=BROKER_UID, peer_uid=APP_UID, supervisor=supervisor)
    with sock:
        server = BrokerServer(connection=sock, transactions=tx, scope=SCOPE,
                              expected_broker_uid=BROKER_UID, expected_application_uid=APP_UID)
        server.serve_forever()


def prove_raw_access_denied():
    for path in (WORKSPACE, STATE, STORE_BACKING):
        try:
            list(path.iterdir())
        except PermissionError:
            pass
        else:
            raise RuntimeError(f"Unexpected guest backing access: {path}")


async def application_turns(control, supervisor, *, recover):
    """Real application startup and authenticated turns; see application.py."""
    from src.workspace_broker.runtime import ProtectedLaunch
    prove_raw_access_denied()
    (PRIVATE / "tmp").mkdir(mode=0o700, exist_ok=True)
    os.environ["TMPDIR"] = str(PRIVATE / "tmp")
    from application import authenticated_turn
    launch = ProtectedLaunch(control, APP_UID, BROKER_UID, supervisor,
                             WorkspaceScope(str(APP_WORKSPACE), SCOPE.workspace, SCOPE.owner, SCOPE.project),
                             SCOPE.policy_revision)
    await authenticated_turn(recover, launch=launch, workspace=str(APP_WORKSPACE))


async def exercise(control, supervisor, *, recover):
    prove_raw_access_denied()
    with control:
        sock = receive_channel(control, role='app', expected_uid=APP_UID, peer_uid=BROKER_UID, supervisor=supervisor)
    print("HV2_GUEST_ROLE_DELIVERY_OK", flush=True)
    client = WorkspaceBrokerClient(sock, max_frame_bytes=MAX_FRAME_BYTES, timeout=5)
    try:
        scope = WorkspaceScope('/logical-workspace', SCOPE.workspace, SCOPE.owner, SCOPE.project)
        assert await reconcile_store(STORE, [(scope, client)]) == int(recover)
        if recover:
            log = EffectLog.load(RUN_ID, directory=STORE)
            result = log.history().latest_outcome('patch').broker_settlement
            assert result.kind == 'verified_commit' and result.post_state == (('draft.txt', True, hashlib.sha256(NEW).hexdigest()),)
            assert not log.pending_patches()
            assert await reconcile_store(STORE, [(scope, client)]) == 0
            print("HV2_GUEST_EFFECT_RECOVERY_OK", flush=True)
            return
        query = TargetSealQuery("seal-query", "request", "invocation", "action", "action:execution:1",
                                SCOPE.owner, "session", SCOPE.project, SCOPE.workspace,
                                SCOPE.policy_revision, PATCH, ("draft.txt",))
        seal = await client.seal_targets(query)
        assert seal.targets[0].exists and seal.targets[0].sha256 == hashlib.sha256(OLD).hexdigest()
        read = await client.read_target(TargetReadQuery(
            "read", seal.seal_id, seal.namespace_generation, seal.operation_digest,
            "draft.txt", 0, MAX_TARGET_READ_BYTES,
        ))
        assert read.content == OLD[:MAX_TARGET_READ_BYTES] and not read.eof
        admission = PatchAdmission(
            "operation", query.dispatch_id, query.request_id, query.invocation_id, query.action_id,
            query.owner, query.session, query.project, query.workspace, None, query.policy_revision,
            int(time.time() * 1000) + 60_000, seal.seal_id, seal.namespace_generation,
            query.normalized_input, (TargetReference("draft.txt", "update", seal.targets[0].sha256, NEW),),
        )
        size = len(encode(admission))
        assert MAX_FRAME_BYTES - 2048 < size <= MAX_FRAME_BYTES
        log = EffectLog(RUN_ID, directory=STORE)
        claim = log.claim(effect_id='patch', action_id=query.action_id,
                          operation=OperationRef('apply_patch', '', hashlib.sha256(PATCH.encode()).hexdigest()))
        log.reserve_patch(claim, admission)
        result = await client.submit_patch(admission)
        assert result.kind == "verified_commit" and result.witness[0].path == "draft.txt"
        assert await client.patch_status(StatusQuery(admission.operation_id, admission.digest, admission.dispatch_id)) == result
        print(f"HV2_GUEST_LARGE_FRAME_OK bytes={size}", flush=True)
    finally:
        client.close()


def prove_peer_store_denied():
    prove_raw_access_denied()
    try:
        list(PRIVATE.iterdir())
    except PermissionError:
        return
    raise RuntimeError("Independent process reached the application store mount")


def main():
    PRIVATE.mkdir(mode=0o700)
    recover = STORE_BACKING.exists()
    if not recover:
        for path in (WORKSPACE.parent, WORKSPACE, STATE, STATE / "journal", STATE / "stage", STATE / "backup"):
            path.mkdir(mode=0o700)
            os.chown(path, BROKER_UID, BROKER_UID)
        STORE_BACKING.parent.mkdir(mode=0o700)
        STORE_BACKING.mkdir(mode=0o700)
        os.chown(STORE_BACKING, APP_UID, APP_UID)
        (STORE_BACKING / "effects").mkdir(mode=0o700)
        os.chown(STORE_BACKING / "effects", APP_UID, APP_UID)
        draft = WORKSPACE / "draft.txt"
        draft.write_bytes(OLD)
        draft.chmod(0o600)
        os.chown(draft, BROKER_UID, BROKER_UID)
    wait(child(APP_UID, prove_peer_store_denied))
    print("HV2_GUEST_RAW_BACKING_DENIED", flush=True)
    APP_WORKSPACE.mkdir(mode=0o755, exist_ok=True)
    supervisor = Principal.current()
    def launch(uid, entry, unrelated=()):
        parent, control = control_pair()
        def sealed_child():
            parent.close()
            for fd in unrelated:
                fd.close()
            entry(control, supervisor)
        pid = child(uid, sealed_child, private_store=uid == APP_UID)
        control.close()
        return Principal(pid, uid, uid), parent
    broker, bc = launch(BROKER_UID, serve)
    entry = application_turns if APPLICATION else exercise
    app, ac = launch(APP_UID, lambda c, s: asyncio.run(entry(c, s, recover=recover)), unrelated=(bc,))
    with ac, bc:
        deliver_channels(ac, app, bc, broker)
    consumer, producer = app.pid, broker.pid
    # Provision crashes the application after the broker commit, before the
    # outcome is recorded; the restart boot must recover it by status.
    wait(consumer, CRASH_AFTER_COMMIT if APPLICATION and not recover else 0)
    if APPLICATION and not recover:
        print("HV2_GUEST_APP_CRASHED_AFTER_COMMIT", flush=True)
    wait(producer)
    wait(child(APP_UID, prove_peer_store_denied))
    print("HV2_GUEST_EFFECT_STORE_PEER_DENIED", flush=True)
    records = sorted((STATE / "journal").iterdir())
    if APPLICATION:
        # Restart recovers provision and commits one change under Ask, Auto and
        # YOLO, then applies the patch proposed by a contained shell command.
        expected = b"yolo\n" + BODY if recover else NEW
        shell_output = WORKSPACE / "shell-view.txt"
        if recover and shell_output.exists():
            assert len(records) == 5 and shell_output.read_bytes() == b"isolated\n"
        else:
            assert len(records) == (4 if recover else 1), records
    else:
        expected = NEW
        assert records == [STATE / "journal" / "operation.json"]
    assert (WORKSPACE / "draft.txt").read_bytes() == expected
    print("HV2_GUEST_PERSISTENT_POST_STATE_OK", flush=True)


if __name__ == "__main__":
    main()
