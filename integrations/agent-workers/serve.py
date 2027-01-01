"""Activate the private Odysseus UI on a new Tailscale Serve port."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

from connect import (ROOT, UNITS, MARKER, run, open_directory, existing, write_managed,
                     require_trusted, check_service_install, service_path)
from portal import local_options
from workers import STATE, approval_code

PORT = 8444
SERVICE = "agent-workers-portal.service"
SOCKET = "/run/agent-workers/portal.sock"


def portal_unit(root):
    directory = service_path(root)
    return MARKER + f"""[Unit]
Description=Agent Workers private Odysseus portal
After=docker.service tailscaled.service

[Service]
ExecStart={directory}/worker portal
WorkingDirectory={directory}
Restart=on-failure
RestartSec=4
RuntimeDirectory=agent-workers
RuntimeDirectoryMode=0700
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths={directory}/.workers
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def install(*, native=False, upstream_port=None):
    check_service_install(ROOT, "portal.py")
    unit = portal_unit(ROOT)
    settings = {"native": native}
    if upstream_port is not None:
        settings["upstream_port"] = upstream_port
    local_options(settings)
    status = json.loads(run("tailscale", "status", "--json"))
    node = status["Self"]
    login = status["User"].get(str(node["UserID"]), {}).get("LoginName")
    dns = node["DNSName"].rstrip(".")
    if not login or not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", dns):
        raise ValueError("This setup requires a user-owned Tailscale machine with HTTPS and MagicDNS.")
    host = f"{dns}:{PORT}"
    cfg = json.loads(run("tailscale", "serve", "status", "--json") or "{}") or {}
    target = "unix:" + SOCKET
    route = cfg.get("Web", {}).get(host, {}).get("Handlers", {})
    ours = route.get("/", {}).get("Proxy") == target
    if (cfg.get("AllowFunnel", {}).get(host) or
            (not ours and (route or str(PORT) in cfg.get("TCP", {})))):
        raise ValueError("Serve port 8444 is occupied or public. Existing routes were left intact.")
    STATE.mkdir(exist_ok=True, mode=0o700)
    require_trusted(STATE.lstat(), STATE)
    approval_code()
    (STATE / "portal.conf").write_text(json.dumps(dict(host=host, login=login, **settings)))
    fd = open_directory(UNITS)
    try:
        if existing(fd, SERVICE, MARKER) != unit:
            write_managed(fd, SERVICE, unit)
    finally:
        os.close(fd)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", SERVICE)
    run("systemctl", "restart", SERVICE)
    for _ in range(60):
        if Path(SOCKET).is_socket():
            break
        time.sleep(.25)
    else:
        raise RuntimeError("Portal startup failed. Check journalctl -u " + SERVICE)
    if not ours:
        run("tailscale", "serve", "--bg", f"--https={PORT}", target)
    print("Private portal: https://" + host + "/")
    print("Open Workers and click Connect agent. For internet access, run sudo ./worker approval-code.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="Use the relay installed by worker connect --native")
    parser.add_argument("--upstream-port", type=int, help="Local Odysseus HTTP port (Docker 7011, native 7000)")
    try:
        install(**vars(parser.parse_args()))
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(str(exc))
