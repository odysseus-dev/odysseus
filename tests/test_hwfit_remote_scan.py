"""Scanning the hardware of other servers, with real commands and a stand-in for SSH."""
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from services.hwfit import hardware

LOGIN_SHELL = Path(__file__).parent / "helpers/login_shell.py"


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """``servers(name, tool=script)`` adds a server; its login shell is not POSIX."""
    connections = tmp_path / "connections"
    connections.write_text("")
    monkeypatch.setattr(hardware, "_cache_by_host", {})

    def tool(folder, name, body):
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(f"#!/bin/sh\n{body}\n")
        (folder / name).chmod(0o755)

    def add(host, **tools):
        for name, body in tools.items():
            tool(tmp_path / host, name.replace("nvidia_smi", "nvidia-smi"), body)

    tool(tmp_path / "bin", "ssh", f"""
        while [ $# -gt 2 ]; do shift; done
        echo "$1" >> {connections}
        [ -d "{tmp_path}/$1" ] || exit 255
        PATH="{tmp_path}/$1:$PATH" exec {sys.executable} {LOGIN_SHELL} "$2" """)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    add.connections = lambda: connections.read_text().split()
    return add


def card(name, memory=24564, wait=0):
    return f'sleep {wait}; case "$*" in *compute_cap*) echo 8.9 ;; *) echo "{memory}, {name}" ;; esac'


def test_a_scan_needs_one_connection(servers):
    servers("gpu-box", nvidia_smi=card("RTX 4090"), nproc="echo 48",
            sed="exit 1", system_profiler="exit 1")
    for platform in ("", "linux"):
        found = hardware.detect_system("gpu-box", platform=platform)
        assert (found["gpu_name"], found["gpu_count"], found["compute_capability"]) == ("RTX 4090", 1, 8.9)
        assert found["cpu_cores"] == 48
        assert found["total_ram_gb"] > 0
    assert servers.connections() == ["gpu-box", "gpu-box"]


def test_a_mac(servers):
    servers("mac", uname='[ "$1" = -s ] && echo Darwin || echo arm64', nvidia_smi="exit 1", cat="exit 1", nproc="exit 1",
            sysctl='case "$2" in hw.memsize) echo 68719476736 ;; hw.ncpu) echo 14 ;; machdep*) echo "Apple M4 Max" ;; *) exit 1 ;; esac',
            system_profiler='echo "Total Number of Cores: 32"')
    found = hardware.detect_system("mac")
    assert (found["backend"], found["gpu_name"], found["gpu_cores"], found["cpu_cores"], found["total_ram_gb"]) == (
        "metal", "Apple M4 Max", 32, 14, 64.0)
    assert len(servers.connections()) == 1


def test_scans_at_the_same_time_do_not_mix(servers):
    """The server was a global variable, so one scan could finish on another server."""
    servers("box-a", nvidia_smi=card("Card A", wait=0.2))
    servers("box-b", nvidia_smi=card("Card B", wait=0.1))
    with ThreadPoolExecutor(3) as pool:
        a, b, here = pool.map(hardware.detect_system, ("box-a", "box-b", ""))
    assert (a["gpu_name"], b["gpu_name"]) == ("Card A", "Card B")
    assert here["probe_scope"] != "remote"


def test_requests_at_the_same_time_share_one_scan(servers):
    """The page asks for the hardware and for the models at once."""
    servers("gpu-box", nvidia_smi=card("RTX 4090", wait=0.2))
    start = threading.Barrier(3)

    def scan(_):
        start.wait()
        return hardware.detect_system("gpu-box", platform="linux", fresh=True)["gpu_name"]

    with ThreadPoolExecutor(3) as pool:
        assert set(pool.map(scan, range(3))) == {"RTX 4090"}
    assert len(servers.connections()) == 1
    hardware.detect_system("gpu-box", platform="linux", fresh=True)
    assert len(servers.connections()) == 2, "Rescan asks again"


def test_a_server_that_was_off_is_asked_again(servers, monkeypatch):
    """The error was kept for a day, although the server was only switched off."""
    assert "Cannot connect" in hardware.detect_system("gpu-box")["error"]
    assert "Cannot connect" in hardware.detect_system("gpu-box")["error"]
    assert len(servers.connections()) == 1
    servers("gpu-box", nvidia_smi=card("RTX 4090"))
    now = time.time()
    monkeypatch.setattr(hardware.time, "time", lambda: now + 60)
    assert hardware.detect_system("gpu-box")["gpu_name"] == "RTX 4090"


def test_a_windows_server_without_a_posix_shell(servers, monkeypatch):
    servers("win-box", sh="exit 1", uname="exit 1", echo="echo Windows_NT")
    monkeypatch.setattr(hardware, "_detect_windows", lambda: {"platform": "windows", "gpu_name": "RTX 4070"})
    assert hardware.detect_system("win-box")["gpu_name"] == "RTX 4070"
