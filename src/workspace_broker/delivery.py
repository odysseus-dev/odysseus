"""Linux supervisor delivery for *already sealed* app and broker services.

Private control socketpairs are created by the trusted launcher. They carry no
workspace requests. The launcher owns the process handles until both children
exit (no PID reuse); no sibling retains another child's control endpoint. Its
immutable service definitions, isolated control-plane storage, process domains
and lack of untrusted pre-seal code are prerequisites, not established here.
No filesystem listener, environment token, request option or reconnect path.
"""
from __future__ import annotations

from array import array
from contextlib import ExitStack
from dataclasses import dataclass
import os
import socket
import struct

from .bootstrap import adopt_private_channel

_CRED = struct.Struct('=iII')
_PREFIX = b'ODY-WS-BOOT-1:'


@dataclass(frozen=True)
class Principal:
    pid: int
    uid: int
    gid: int

    def __post_init__(self):
        if (type(self.pid) is not int or self.pid <= 0 or
                any(type(x) is not int or x < 0 for x in (self.uid, self.gid))):
            raise ValueError('Invalid launch principal')

    @classmethod
    def current(cls):
        return cls(os.getpid(), os.geteuid(), os.getegid())

    def wire(self):
        return _CRED.pack(self.pid, self.uid, self.gid)


def control_pair():
    """Create private, single-owner packet endpoints before starting either child."""
    pair = socket.socketpair(type=socket.SOCK_SEQPACKET)
    try:
        for channel in pair:
            channel.settimeout(10)
        return pair
    except BaseException:
        for channel in pair:
            channel.close()
        raise


def _send(sock, data, fd=None):
    # Send explicit kernel-checked credentials; the peer need not already
    # be in recvmsg. Never send with PASSCRED enabled (Linux autobinds).
    ancillary = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS, Principal.current().wire())]
    if fd is not None:
        ancillary.append((socket.SOL_SOCKET, socket.SCM_RIGHTS, array('i', [fd])))
    if sock.sendmsg([_PREFIX + data], ancillary) != len(_PREFIX) + len(data):
        raise RuntimeError('Incomplete broker bootstrap packet')


def _receive(sock, peer, *, endpoint=False):
    """Take ownership of at most one received descriptor; close all on error."""
    ints = array('i')
    room = socket.CMSG_SPACE(_CRED.size) + socket.CMSG_SPACE(ints.itemsize)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    try:
        data, messages, flags, _ = sock.recvmsg(128, room, socket.MSG_CMSG_CLOEXEC)
    finally:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 0)
    credentials = []
    unexpected = False
    try:
        for level, kind, value in messages:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                ints.frombytes(value)
            elif level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS:
                credentials.append(value)
            else:
                unexpected = True
        if (flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or unexpected or credentials != [peer.wire()]
                or len(ints) != int(endpoint) or not data.startswith(_PREFIX)):
            raise ValueError('Invalid broker bootstrap sender or packet')
        channel = None
        if endpoint:
            channel = socket.socket(fileno=ints[0])
            ints.pop()  # ownership transferred
        return data[len(_PREFIX):], channel
    finally:
        for fd in ints:
            os.close(fd)


def deliver_channels(app_control, app: Principal, broker_control, broker: Principal):
    """Supervisor only. Create the data endpoints *after* both sealed-ready messages."""
    if os.geteuid() != 0 or not app.uid or not broker.uid or app.uid == broker.uid or app.pid == broker.pid:
        raise ValueError('Distinct supervised service principals required')
    if (_receive(app_control, app)[0] != b'ready:app' or
            _receive(broker_control, broker)[0] != b'ready:broker'):
        raise ValueError('Incorrect service startup role')
    left, right = control_pair()
    with left, right:
        _send(app_control, b'app:' + broker.wire(), left.fileno())
        _send(broker_control, b'broker:' + app.wire(), right.fileno())


def receive_channel(control, *, role, expected_uid, peer_uid, supervisor: Principal):
    """Sealed child only. Authenticate the supervisor and other launched process.

    A caller starting the broker must have completed storage recovery before
    calling this. The app must finish status reconciliation before serving.
    Caller owns ``control`` and closes it immediately after this exchange.
    """
    if (role not in {'app', 'broker'} or os.getuid() != os.geteuid() or os.geteuid() != expected_uid
            or not expected_uid or not peer_uid or peer_uid == expected_uid or supervisor.uid != 0):
        raise ValueError('Invalid service role or credential')
    adopt_private_channel(control)
    name = role.encode('ascii')
    _send(control, b'ready:' + name)
    data, channel = _receive(control, supervisor, endpoint=True)
    with ExitStack() as cleanup:
        cleanup.callback(channel.close)
        if not data.startswith(name + b':') or len(data) != len(name) + 1 + _CRED.size:
            raise ValueError('Supervisor delivered wrong role')
        peer = Principal(*_CRED.unpack(data[len(name)+1:]))
        if peer.uid != peer_uid or peer.pid == os.getpid():
            raise ValueError('Supervisor delivered unexpected peer')
        adopt_private_channel(channel)
        channel.settimeout(10)
        _send(channel, b'peer:' + name)
        expected = b'peer:broker' if role == 'app' else b'peer:app'
        if _receive(channel, peer)[0] != expected:
            raise ValueError('Incorrect workspace endpoint role')
        channel.settimeout(None)
        cleanup.pop_all()
        return channel
