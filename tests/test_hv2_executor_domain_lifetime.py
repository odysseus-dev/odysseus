"""Executor-domain ownership across process exit (F-2 regression).

Two real processes use the production ``LocalDomainOwnership``. Process A owns
the domain and runs a daemon writer inside ``BEGIN IMMEDIATE`` while its main
thread exits, as a B5-L-S worker does after an incomplete drain. Ordering is
proven with explicit handshakes, not elapsed time: B's acquisition attempt is
made while A is provably alive with its writer inside the transaction, and the
successful acquisition happens only after A has been reaped.
"""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROCESS_A = r'''
import atexit, json, os, sys, threading, time
work, mode = sys.argv[1], sys.argv[2]
p = lambda name: os.path.join(work, name)
def wait_for(name, timeout=20):
    deadline = time.monotonic() + timeout
    while not os.path.exists(p(name)):
        if time.monotonic() > deadline:
            raise SystemExit(f"timeout waiting for {name}")
        time.sleep(0.005)

def exiting():
    # Runs during interpreter finalization while the daemon writer is alive.
    open(p("a_exiting"), "w").close()
    wait_for("b_attempted")
    if mode == "commit-after-attempt":
        open(p("gate"), "w").close()
        writer.join(5)
atexit.register(exiting)

sys.path.insert(0, os.environ["REPO_ROOT"])
from src.agent_runtime.durability.ownership import LocalDomainOwnership
import sqlite3
own = LocalDomainOwnership.acquire(p("domain/app.db"), p("domain/effects"), enabled=True)
result = {}
def write():
    conn = sqlite3.connect(p("domain/app.db"), isolation_level=None, check_same_thread=False)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO effects(owner) VALUES ('A')")
    own.check()
    open(p("writer_inside"), "w").close()
    while not os.path.exists(p("gate")):
        time.sleep(0.005)
    conn.execute("COMMIT")
    open(p("a_committed"), "w").close()
writer = threading.Thread(target=write, daemon=True, name="hv2-native-caller-0")
writer.start()
wait_for("writer_inside")
if mode == "sigkill":
    open(p("a_ready_for_kill"), "w").close()
    time.sleep(60)
'''

PROCESS_B = r'''
import json, os, sys
work = sys.argv[1]
sys.path.insert(0, os.environ["REPO_ROOT"])
from src.agent_runtime.durability.contracts import Conflict
from src.agent_runtime.durability.ownership import LocalDomainOwnership
import sqlite3
try:
    LocalDomainOwnership.acquire(os.path.join(work, "domain/app.db"), os.path.join(work, "domain/effects"),
                                 enabled=True)
except (Conflict, BlockingIOError) as error:
    print(json.dumps({"acquired": False, "error": type(error).__name__}))
    raise SystemExit(0)
conn = sqlite3.connect(os.path.join(work, "domain/app.db"), isolation_level=None, timeout=5)
conn.execute("BEGIN IMMEDIATE")
rows = [row[0] for row in conn.execute("SELECT owner FROM effects ORDER BY rowid")]
conn.execute("INSERT INTO effects(owner) VALUES ('B')")
conn.execute("COMMIT")
print(json.dumps({"acquired": True, "rows_seen": rows}))
'''


@pytest.fixture
def domain(tmp_path):
    work = tmp_path / "work"
    (work / "domain" / "effects").mkdir(parents=True)
    with sqlite3.connect(work / "domain" / "app.db") as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE effects(owner TEXT)")
    (tmp_path / "a.py").write_text(PROCESS_A)
    (tmp_path / "b.py").write_text(PROCESS_B)
    return tmp_path, work


def env():
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "REPO_ROOT": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}


def wait_for(path: Path, process=None, timeout=20):
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert process is None or process.poll() is None, f"process ended before {path.name}"
        assert time.monotonic() < deadline, f"timeout waiting for {path.name}"
        time.sleep(0.005)


def attempt_b(root, work):
    out = subprocess.run([sys.executable, "-I", str(root / "b.py"), str(work)], env=env(),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def rows(work):
    with sqlite3.connect(work / "domain" / "app.db") as conn:
        return [row[0] for row in conn.execute("SELECT owner FROM effects ORDER BY rowid")]


def start_a(root, work, mode):
    return subprocess.Popen([sys.executable, "-I", str(root / "a.py"), str(work), mode], env=env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@pytest.mark.parametrize("mode", ["commit-after-attempt", "writer-abandoned"])
def test_domain_is_not_handed_over_while_a_daemon_writer_lives(domain, mode):
    root, work = domain
    a = start_a(root, work, mode)
    try:
        wait_for(work / "writer_inside", a)
        wait_for(work / "a_exiting", a)  # A's main thread finished; finalization is running
        assert a.poll() is None and (work / "writer_inside").exists()
        during = attempt_b(root, work)  # A alive, its writer inside BEGIN IMMEDIATE past check()
        (work / "b_attempted").touch()
        assert during == {"acquired": False, "error": "Conflict"} or during["acquired"] is False
        assert a.wait(30) == 0, a.stderr.read()
    finally:
        if a.poll() is None:
            a.kill()
            a.wait()
    after = attempt_b(root, work)  # only after A has been reaped
    assert after["acquired"] is True
    if mode == "commit-after-attempt":
        # A's in-flight commit landed before the handover, never after it.
        assert (work / "a_committed").exists()
        assert after["rows_seen"] == ["A"] and rows(work) == ["A", "B"]
    else:
        # The abandoned writer died with its process: crash-equivalent, rolled back.
        assert not (work / "a_committed").exists()
        assert after["rows_seen"] == [] and rows(work) == ["B"]


def test_process_kill_mid_transaction_rolls_back_and_releases(domain):
    root, work = domain
    a = start_a(root, work, "sigkill")
    try:
        wait_for(work / "a_ready_for_kill", a)
        assert attempt_b(root, work)["acquired"] is False
        a.send_signal(signal.SIGKILL)
        assert a.wait(10) == -signal.SIGKILL
    finally:
        if a.poll() is None:
            a.kill()
            a.wait()
    after = attempt_b(root, work)
    assert after == {"acquired": True, "rows_seen": []}
    assert rows(work) == ["B"]


def test_ownership_module_registers_no_atexit_release():
    source = (ROOT / "src/agent_runtime/durability/ownership.py").read_text()
    assert "atexit.register" not in source
