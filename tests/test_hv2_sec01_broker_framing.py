"""Broker framing over real Unix sockets with disposable backing storage."""
import asyncio
from dataclasses import replace
import hashlib
import os
import socket
import time

import pytest

from src.workspace_broker.client import WorkspaceBrokerClient
from src.workspace_broker.framing import frame_packets
from src.workspace_broker.protocol import (
    MAX_FRAME_BYTES, MAX_TARGET_READ_BYTES, PatchAdmission, ProtocolError, RevisionBarrier,
    StatusQuery, TargetReadQuery, TargetReference, TargetSealQuery, encode,
)
from src.workspace_broker.server import BrokerScope, BrokerServer
from src.workspace_broker.transactions import WorkspaceTransactions


@pytest.mark.skipif(not hasattr(socket, "SOCK_SEQPACKET"), reason="Unix packet transport required")
@pytest.mark.parametrize("transfer", ["complete", "interrupted", "invalid_segment", "oversized", "revoked", "replaced"])
async def test_near_limit_broker_frame_reaches_storage_only_when_complete(tmp_path, transfer):
    workspace, state = tmp_path / "workspace", tmp_path / "broker"
    workspace.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    for name in ("journal", "stage", "backup"):
        (state / name).mkdir(mode=0o700)
    target = workspace / "document.txt"
    body = b"fixture line\n" * 60_400
    old, new = b"old\n" + body, b"new\n" + body
    target.write_bytes(old)
    credentials = {"expected_broker_uid": os.geteuid(), "expected_application_uid": os.geteuid() + 1}
    app, connection = socket.socketpair(type=socket.SOCK_SEQPACKET)
    connection.settimeout(3)
    transactions = WorkspaceTransactions(workspace, state, **credentials)
    client = WorkspaceBrokerClient(app, max_frame_bytes=MAX_FRAME_BYTES, timeout=3)
    try:
        server = BrokerServer(connection=connection, transactions=transactions, **credentials,
                              scope=BrokerScope("alice", None, "workspace", "revision"))
        patch = "*** Begin Patch\n*** Update File: document.txt\n@@\n-old\n+new\n*** End Patch"
        query = TargetSealQuery(
            "query", "request", "invocation", "action", "dispatch", "alice", "session",
            None, "workspace", "revision", patch, ("document.txt",),
        )
        seal, _ = await asyncio.gather(client.seal_targets(query), asyncio.to_thread(server.serve_once))
        read = TargetReadQuery("read", seal.seal_id, seal.namespace_generation,
                               seal.operation_digest, "document.txt", 0, MAX_TARGET_READ_BYTES)
        if transfer == "complete":
            initial, _ = await asyncio.gather(client.read_target(read), asyncio.to_thread(server.serve_once))
            assert initial.content == old[:MAX_TARGET_READ_BYTES] and not initial.eof
            tail_read = replace(read, query_id="tail", offset=len(old) - 16)
            tail, _ = await asyncio.gather(client.read_target(tail_read), asyncio.to_thread(server.serve_once))
            assert tail.content == old[-16:] and tail.eof
            for denied in (
                replace(read, path="different.txt"),
                replace(read, seal_operation_digest="0" * 64),
                replace(read, offset=len(old) + 1),
            ):
                reply, _ = await asyncio.gather(client.read_target(denied), asyncio.to_thread(server.serve_once))
                assert reply.content is None and not reply.eof
        admission = PatchAdmission(
            "operation", "dispatch", "request", "invocation", "action", "alice", "session",
            None, "workspace", None, "revision", int(time.time() * 1000) + 60_000,
            seal.seal_id, seal.namespace_generation, patch,
            (TargetReference("document.txt", "update", hashlib.sha256(old).hexdigest(), new),),
        )
        frame = encode(admission)
        assert MAX_FRAME_BYTES - 2048 < len(frame) <= MAX_FRAME_BYTES
        if transfer == "complete":
            result, _ = await asyncio.gather(client.submit_patch(admission), asyncio.to_thread(server.serve_once))
            assert result.kind == "verified_commit"
            assert result.witness[0].sha256 == hashlib.sha256(new).hexdigest()
            check = StatusQuery(admission.operation_id, admission.digest, admission.dispatch_id)
            status, _ = await asyncio.gather(client.patch_status(check), asyncio.to_thread(server.serve_once))
            assert status == result
            assert target.read_bytes() == new
            assert sorted(p.name for p in (state / "journal").iterdir()) == ["operation.json"]
            expired, _ = await asyncio.gather(client.read_target(read), asyncio.to_thread(server.serve_once))
            assert expired.content is None
        elif transfer == "revoked":
            await asyncio.gather(client.acknowledge_revision(RevisionBarrier("barrier", "revision2")),
                                 asyncio.to_thread(server.serve_once))
            reply, _ = await asyncio.gather(client.read_target(read), asyncio.to_thread(server.serve_once))
            assert reply.content is None
            assert target.read_bytes() == old
        elif transfer == "replaced":
            replacement = workspace / "other.txt"
            replacement.write_bytes(old)
            replacement.replace(target)
            reply, _ = await asyncio.gather(client.read_target(read), asyncio.to_thread(server.serve_once))
            assert reply.content is None
            result, _ = await asyncio.gather(client.submit_patch(admission), asyncio.to_thread(server.serve_once))
            assert result.kind == "refused_before_entry"
            assert target.read_bytes() == old
        else:
            packets = iter(frame_packets(frame))
            header = next(packets)
            if transfer == "oversized":
                app.send(header[:-4] + (MAX_FRAME_BYTES + 1).to_bytes(4, "big"))
            elif transfer == "invalid_segment":
                app.send(header)
                app.send(b"short data")
            else:
                app.send(header)
                app.send(next(packets))
                client.close()
            with pytest.raises(ProtocolError):
                await asyncio.to_thread(server.serve_once)
            assert target.read_bytes() == old
            assert list((state / "journal").iterdir()) == []
    finally:
        client.close()
        connection.close()
        transactions.close()
