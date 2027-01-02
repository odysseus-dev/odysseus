"""Install private app routing and, by explicit request only, the public sign-in service."""
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import time

from connect import (ROOT, UNITS, MARKER, run, open_directory, existing, write_managed,
                     check_service_install, service_path)
from workers import STATE
from gate import generate_password
import routes


def install(public, *, workers=False):
    module = "public_gateway" if public else "app_gateway"
    check_service_install(ROOT, module + ".py", ".workers")
    host = routes._hostname(STATE)
    service = "agent-worker-public" if public else "agent-worker-apps"
    socket = f"/run/{service}/" + ("public.sock" if public else "apps.sock")
    if public:
        mode = STATE / "funnel-workers"
        if workers:
            from portal import ACTION_SOCKET
            if not Path(ACTION_SOCKET).is_socket():
                raise ValueError("Restart agent-workers-portal.service first to enable its local action socket.")
            with NamedTemporaryFile(dir=STATE, delete=False) as f:
                f.write(b"admin\n")
            os.replace(f.name, mode)
            print("Odysseus admin sign-in protects the portal, Workers and catalog.")
        else:
            password = generate_password(STATE)
            mode.unlink(missing_ok=True)
            print("Owner sign-in password file", password)
    else:
        cfg = json.loads(run("tailscale", "serve", "status", "--json")) or {}
        entries = routes._entries(cfg, "8699")
        if entries and not routes._owned(entries, host, "8699"):
            raise RuntimeError("Port 8699 is occupied. Existing routes were left alone.")
    unit = gateway_unit(ROOT, public)
    name = service + ".service"
    fd = open_directory(UNITS)
    try:
        if existing(fd, name, MARKER) != unit:
            write_managed(fd, name, unit)
    finally:
        os.close(fd)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", name)
    run("systemctl", "restart", name)
    for _ in range(60):
        if Path(socket).is_socket():
            break
        time.sleep(.25)
    else:
        raise RuntimeError(f"Check journalctl -u {name}")
    if not public:
        if not entries:
            run("tailscale", "serve", "--bg", "--https=8699", routes.TARGET)
        print(f"Private catalog https://{host}:8699/")
    else:
        print("Public gateway ready on", socket)


def gateway_unit(root, public):
    directory = service_path(root)
    module = "public_gateway" if public else "app_gateway"
    service = "agent-worker-public" if public else "agent-worker-apps"
    return MARKER + f"""[Unit]
Description=Agent Workers {module}
After=docker.service tailscaled.service network-online.target

[Service]
WorkingDirectory={directory}
ExecStart={directory}/.venv/bin/python -B {directory}/{module}.py
Restart=on-failure
RestartSec=3
RuntimeDirectory={service}
RuntimeDirectoryMode=0700
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
UMask=0077

[Install]
WantedBy=multi-user.target
"""


if __name__ == "__main__":
    if sys.argv[1:] not in (["apps-serve"], ["public-gateway"], ["public-gateway", "--workers"]):
        sys.exit("Use apps-serve or public-gateway [--workers].")
    try:
        install(sys.argv[1] == "public-gateway", workers="--workers" in sys.argv)
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(str(exc))
