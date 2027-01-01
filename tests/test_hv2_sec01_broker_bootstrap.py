"""Transport checks for isolated, inactive protected-workspace bootstrap."""
import socket
import subprocess
import sys

import pytest

from src.workspace_broker import bootstrap

if sys.platform != "linux":
    pytest.skip("Linux broker preactivation", allow_module_level=True)


@pytest.mark.parametrize("kind", [socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_SEQPACKET])
def test_refuse_non_packet_or_unconnected_socket(monkeypatch, kind):
    monkeypatch.setattr(bootstrap, "_process_is_non_dumpable", lambda: True)
    with socket.socket(socket.AF_UNIX, kind) as channel:
        with pytest.raises((ValueError, OSError)):
            bootstrap.adopt_private_channel(channel)
        assert channel.fileno() >= 0


def test_refuse_dumpable_process_without_taking_ownership(monkeypatch):
    monkeypatch.setattr(bootstrap, "_process_is_non_dumpable", lambda: False)
    first, second = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with first, second:
        with pytest.raises(RuntimeError, match="non-dumpable"):
            bootstrap.adopt_private_channel(first)
        first.sendall(b"still caller-owned")
        assert second.recv(32) == b"still caller-owned"


def test_refuse_listening_and_connected_named_socket(monkeypatch, tmp_path):
    monkeypatch.setattr(bootstrap, "_process_is_non_dumpable", lambda: True)
    # Use an abstract Unix name to avoid platform filesystem path limits.
    address = f"\0odysseus-bootstrap-{tmp_path.name}-{id(tmp_path)}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(address)
        listener.listen(1)
        with pytest.raises(ValueError, match="non-listening"):
            bootstrap.adopt_private_channel(listener)
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.connect(address)
            server, _ = listener.accept()
            with server, pytest.raises(ValueError, match="anonymous"):
                bootstrap.adopt_private_channel(server)


def test_real_adoption_closes_channel_in_fork_and_exec():
    result = subprocess.run(
        [sys.executable, "-c", """
import ctypes
import os
import socket
import subprocess
import sys
from src.workspace_broker.bootstrap import adopt_private_channel

assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0
channel, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
channel.set_inheritable(True)
assert adopt_private_channel(channel) is channel
descriptor = channel.fileno()
assert not channel.get_inheritable()
child = os.fork()
if child == 0:
    os._exit(0 if channel.fileno() == -1 else 1)
assert os.waitpid(child, 0)[1] == 0
inode = os.fstat(descriptor).st_ino
result = subprocess.run(
    [sys.executable, "-c", f'''
import os
try:
    present = os.fstat({descriptor}).st_ino == {inode}
except OSError:
    present = False
raise SystemExit(present)
'''],
    close_fds=False,
)
assert result.returncode == 0
channel.sendall(b"parent request")
assert peer.recv(32) == b"parent request"
channel.close()
channel.close()
peer.close()
"""],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_adopted_channel_composes_with_broker_codec_and_client(monkeypatch):
    import asyncio

    from src.workspace_broker.client import WorkspaceBrokerClient
    from src.workspace_broker.protocol import BarrierAcknowledgment, RevisionBarrier, decode, encode

    monkeypatch.setattr(bootstrap, "_process_is_non_dumpable", lambda: True)
    first, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with first, peer:
        broker = WorkspaceBrokerClient(
            bootstrap.adopt_private_channel(first), max_frame_bytes=4096, timeout=1,
        )
        barrier = RevisionBarrier("synthetic-barrier", "revision")
        reply = BarrierAcknowledgment(barrier.barrier_id, barrier.revision)
        peer.setblocking(False)
        loop = asyncio.get_running_loop()
        async with asyncio.TaskGroup() as group:
            group.create_task(broker.acknowledge_revision(barrier))
            assert decode(await loop.sock_recv(peer, 4096)) == barrier
            await loop.sock_sendall(peer, encode(reply))

        assert broker.uncertain_exchange_id is None
        broker.close()


def test_bootstrap_credential_packets_bind_exact_live_process_and_bound_rights():
    from dataclasses import replace
    from src.workspace_broker.delivery import Principal, _receive, _send, control_pair
    import os

    peer = Principal.current()
    a, b = control_pair()
    left, right = control_pair()
    with a, b, left, right:
        _send(a, b'role', left.fileno())
        data, passed = _receive(b, peer, endpoint=True)
        with passed:
            assert data == b'role' and not passed.get_inheritable()
            assert os.fstat(passed.fileno()).st_ino == os.fstat(left.fileno()).st_ino
        for other in (replace(peer, uid=peer.uid+1), replace(peer, pid=peer.pid+1)):
            _send(a, b'role', left.fileno())
            with pytest.raises(ValueError, match='sender'):
                _receive(b, other, endpoint=True)
        assert not a.getsockname() and not b.getsockname()
        _send(a, b'unexpected', left.fileno())
        with pytest.raises(ValueError):
            _receive(b, peer)
