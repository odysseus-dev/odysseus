"""Fixed commands and a network guard for the Gate 07 tests."""
from __future__ import annotations

VERIFY_CMD = "python3 -m unittest discover -s tests -v"
TEST_ARGS = {"command": VERIFY_CMD}


def forbid_network(monkeypatch) -> list:
    """Make every outbound socket operation fail and record the attempt.

    The Gate 07 harness must never reach a provider, the internet or a local
    inference server. Loopback socketpairs used by asyncio are unaffected
    (they do not call ``connect`` on an inet socket).
    """
    import socket

    attempts: list = []

    def _record(kind):
        def blocked(*args, **kwargs):
            attempts.append((kind, repr(args)[:160]))
            raise OSError(f"network access is forbidden in the Gate 07 harness ({kind})")
        return blocked

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        # A passive lookup with no host name resolves nothing remote; any name
        # (including localhost) is an outbound attempt.
        if host is None:
            return real_getaddrinfo(host, *args, **kwargs)
        return _record("getaddrinfo")(host)

    monkeypatch.setattr(socket.socket, "connect", _record("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", _record("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", _record("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return attempts
