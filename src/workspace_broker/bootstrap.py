"""Validate a supervisor-delivered local transport before broker startup."""
from __future__ import annotations

import ctypes
import os
import socket
import sys
import weakref


def _process_is_non_dumpable() -> bool:
    if sys.platform != "linux":
        return False
    pr_get_dumpable = 3
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(pr_get_dumpable, 0, 0, 0, 0) == 0


def adopt_private_channel(channel: socket.socket) -> socket.socket:
    """Take ownership of a supervisor-delivered endpoint on successful return.

    The supervisor must already have protected this process and delivered the
    endpoint without retaining untrusted aliases. The caller retains ownership
    on failure. This validates transport properties only. A startup protocol
    must independently authenticate the peer and verify storage and recovery.
    """
    if not _process_is_non_dumpable():
        raise RuntimeError("Broker transport requires a non-dumpable Linux process")
    if (channel.family != socket.AF_UNIX
            or channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
            or channel.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
        raise ValueError("Broker transport must be a non-listening Unix packet socket")
    if channel.getsockname() or channel.getpeername():
        raise ValueError("Broker transport must have anonymous connected endpoints")

    channel.set_inheritable(False)
    if channel.get_inheritable():
        raise RuntimeError("Could not prevent broker transport exec inheritance")

    # Retain no socket through the lifetime of the at-fork callback. This is
    # the controlled Python fork boundary. Native raw forks are unsupported.
    endpoint = weakref.ref(channel)

    def close_in_child() -> None:
        inherited = endpoint()
        if inherited is not None:
            inherited.close()

    os.register_at_fork(after_in_child=close_in_child)
    return channel
