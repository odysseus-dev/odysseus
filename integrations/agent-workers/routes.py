"""Private Tailscale Serve ports for the owner-authenticated app proxy."""

import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from connect import run


SOCKET = "/run/agent-worker-apps/apps.sock"
TARGET = "unix:" + SOCKET
PORTS = tuple(str(p) for p in range(8700, 8900))
ID = re.compile(r"[a-f0-9]{24}")
SLUG = re.compile(r"[a-z][a-z0-9-]{0,55}")


def slug(state, wid):
    if not ID.fullmatch(wid):
        raise ValueError("Invalid worker ID.")
    try:
        value = (state / (wid + ".slug")).read_text().strip()
    except FileNotFoundError:
        return None
    if not SLUG.fullmatch(value):
        raise ValueError("Invalid app path.")
    return value


def resolve(state, value):
    registry = _read(state)
    if registry.get(value):
        return value
    found = [port for port, wid in registry.items() if wid and slug(state, wid) == value]
    return found[0] if len(found) == 1 else None


def _hostname(state):
    host = json.loads((state / "portal.conf").read_text())["host"]
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\.ts\.net:[0-9]{1,5}", host):
        raise ValueError("Invalid private portal hostname.")
    return host.split(":")[0]


def _read(state):
    path = state / "standalone.conf"
    if path.is_symlink():
        raise ValueError("Refusing a linked app port registry.")
    try:
        ports = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(ports, dict) or not ports.keys() <= set(PORTS):
        raise ValueError("Invalid app port registry.")
    active = [wid for wid in ports.values() if wid is not None]
    if (not all(isinstance(wid, str) and ID.fullmatch(wid) for wid in active)
            or len(set(active)) != len(active)):
        raise ValueError("Invalid app port assignment.")
    return ports


def _save(state, ports):
    temp = NamedTemporaryFile(mode="w", dir=state, delete=False)
    try:
        with temp:
            json.dump(ports, temp, sort_keys=True)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, state / "standalone.conf")
    finally:
        Path(temp.name).unlink(missing_ok=True)


def origin():
    from portable_config import public_origin
    return public_origin()


def link(state: Path, wid: str) -> str | None:
    """Local lookup only. Worker listing must also work without a portal."""
    if not ID.fullmatch(wid):
        raise ValueError("Invalid workspace ID")
    port = next((p for p, owner in _read(state).items() if owner == wid), None)
    if port and os.environ.get("AW_STATE_VOLUME"):
        return f"{origin()}/apps/{slug(state,wid) or port}/"
    return f"https://{_hostname(state)}:{port}/" if port else None


def _serve(*args):
    try:
        return run("tailscale", "serve", *args)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Tailscale Serve timed out. Check the private app routes.") from None


def _entries(cfg, port):
    """Account for all hosts and foreground/service listeners on this port."""
    if not isinstance(cfg, dict):
        raise ValueError("Unexpected Tailscale Serve status.")
    entries = {}
    for kind in ("TCP", "UDP", "Web", "AllowFunnel", "Foreground", "Services"):
        group = cfg.get(kind, {})
        if not isinstance(group, dict):
            raise ValueError("Unexpected Tailscale Serve status.")
        for name, value in group.items():
            if kind in ("Foreground", "Services"):
                if _entries(value, port):
                    entries[kind] = True
            elif name.rsplit(":", 1)[-1] == port:
                entries.setdefault(kind, {})[name] = value
    return entries


def _owned(entries, host, port):
    return entries == {
        "TCP": {port: {"HTTPS": True}},
        "Web": {f"{host}:{port}": {"Handlers": {"/": {"Proxy": TARGET}}}},
    }


def set_published(state: Path, wid: str, enabled: bool) -> str | None:
    """Called under the worker lock. Serialize shared port allocation separately."""
    if not ID.fullmatch(wid) or type(enabled) is not bool:
        raise ValueError("Invalid app publishing request.")
    fd = os.open(state / "standalone.lock", os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w"):
        if os.name == "posix":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        ports = _read(state)
        port = next((p for p, owner in ports.items() if owner == wid), None)
        if not enabled and port is None:
            return None
        if os.environ.get("AW_STATE_VOLUME"):
            # Route IDs are internal session keys. No host listener is created.
            if enabled:
                if port is None:
                    port = next((p for p in PORTS if not ports.get(p)), None)
                    if port is None:
                        raise RuntimeError("All app links are in use.")
                    ports[port] = wid
                    _save(state, ports)
                return link(state, wid)
            del ports[port]
            _save(state, ports)
            return None
        if enabled and not Path(SOCKET).is_socket():
            raise RuntimeError("Start the private app proxy before publishing.")
        host = _hostname(state)
        cfg = json.loads(_serve("status", "--json"))
        if cfg is None:
            cfg = {}
        if port is None:
            port = next((p for p in PORTS if p not in ports and not _entries(cfg, p)), None)
            if port is None:
                raise RuntimeError("No unused private app ports remain in 8700–8899.")
        entries = _entries(cfg, port)
        if entries and not _owned(entries, host, port):
            raise RuntimeError(f"Serve port {port} has changed. Existing routes were left intact.")
        if enabled:
            if not entries:
                _serve("--bg", f"--https={port}", TARGET)
            if port not in ports:
                ports[port] = wid
                _save(state, ports)
            return f"https://{host}:{port}/"
        if entries:
            _serve(f"--https={port}", "off")
        # Never give a former browser origin to a different app.
        ports[port] = None
        _save(state, ports)
        return None
