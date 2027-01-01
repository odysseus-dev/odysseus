"""Gate 08 validation pytest plugin: refuse every non-loopback network operation, and log attempts.

The inherited suite uses https://api.openai.com/v1 as a dummy endpoint; unguarded, the loop
performs real unauthenticated requests to it. This plugin makes a run hermetic: DNS lookups
of non-local names fail and connects to non-loopback addresses fail. Attempts are appended to
the file named by $G07_NET_LOG. Loopback and unix sockets are untouched.
"""
import ipaddress
import os
import socket

_LOG = os.environ.get("G07_NET_LOG")


def _note(kind, target):
    if _LOG:
        with open(_LOG, "a") as fh:
            fh.write(f"{kind}\t{target}\n")


def _preexisting_listeners():
    """Ports that already had a TCP listener when the guard was installed (Ollama, a docker proxy,
    another app...). Tests may start and use their own servers later; they must never reach these."""
    ports = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as fh:
                next(fh)
                for line in fh:
                    fields = line.split()
                    if len(fields) > 3 and fields[3] == "0A":      # LISTEN
                        ports.add(int(fields[1].rsplit(":", 1)[1], 16))
        except (OSError, ValueError, StopIteration):
            pass
    return ports


_FOREIGN = _preexisting_listeners()


def _foreign_port(address):
    return isinstance(address, tuple) and len(address) > 1 and isinstance(address[1], int) and address[1] in _FOREIGN


def _is_local(host):
    if host in (None, "", "localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def pytest_configure(config):
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_create_connection = socket.create_connection

    def _target(address):
        return address[0] if isinstance(address, tuple) and address else address

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(_target(address)):
            _note("connect", address)
            raise OSError("Gate 08 offline plugin: outbound connect refused")
        if self.family in (socket.AF_INET, socket.AF_INET6):
            if _foreign_port(address):
                _note("foreign_loopback_refused", address)
                raise ConnectionRefusedError("Gate 08 offline plugin: pre-existing local service refused")
            _note("loopback_connect", address)        # a test's own server; logged for review
        return real_connect(self, address)

    def connect_ex(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(_target(address)):
            _note("connect_ex", address)
            return 101
        if self.family in (socket.AF_INET, socket.AF_INET6):
            if _foreign_port(address):
                _note("foreign_loopback_refused", address)
                return 111
            _note("loopback_connect_ex", address)
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if not _is_local(host):
            _note("getaddrinfo", host)
            raise socket.gaierror(socket.EAI_NONAME, "Gate 08 offline plugin: lookup refused")
        return real_getaddrinfo(host, *args, **kwargs)

    def create_connection(address, *args, **kwargs):
        if not _is_local(_target(address)):
            _note("create_connection", address)
            raise OSError("Gate 08 offline plugin: outbound connection refused")
        if _foreign_port(address):
            _note("foreign_loopback_refused", address)
            raise ConnectionRefusedError("Gate 08 offline plugin: pre-existing local service refused")
        return real_create_connection(address, *args, **kwargs)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.getaddrinfo = getaddrinfo
    socket.create_connection = create_connection
