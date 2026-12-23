"""What Cookbook says about its tasks, and how it asks their hosts."""
import base64
import os
import re
import shutil
import subprocess
import sys

import pytest

from routes.cookbook import task_status
from routes.cookbook.task_status import ALIVE, GONE, UNKNOWN, Session, Task, describe_task, probe_sessions

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell")

LISTENING = "0.00.445.671 I srv  server_on_li: listening on http://127.0.0.1:9900"
EXIT = "\n=== Process exited with code {} ===\nuser@host:~$"
CUDA_OOM = "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB"


def task(session_id="serve-1", type="serve", status="running", host="", **raw):
    payload = raw.pop("payload", {"repo_id": "org/model"})
    return Task.load({"sessionId": session_id, "type": type, "status": status, "remoteHost": host,
                      "payload": payload, **raw})


def status_of(a_task, session):
    return describe_task(a_task, session)["status"]


@pytest.mark.parametrize("saved, state, output, expected", [
    ("running", ALIVE, "Loading safetensors 45%", "running"),
    ("running", ALIVE, LISTENING, "ready"),
    # Its shell stays open after a crash, and the log still has the ready line.
    ("ready", ALIVE, LISTENING + EXIT.format(1), "error"),
    ("ready", ALIVE, LISTENING + EXIT.format(137), "error"),
    ("ready", ALIVE, "Application startup complete" + EXIT.format(0), "error"),
    ("running", ALIVE, CUDA_OOM, "error"),
    # Healthy for hours, so nothing in the captured part shows that it started.
    ("ready", ALIVE, "a request failed: client went away", "ready"),
    ("running", ALIVE, "Traceback (most recent call last):", "error"),
    # Closing the session is how a server is stopped.
    ("ready", GONE, LISTENING, "stopped"),
    ("ready", GONE, LISTENING + EXIT.format(130), "stopped"),
    ("ready", GONE, LISTENING + EXIT.format(0), "stopped"),
    ("running", GONE, "Loading" + EXIT.format(1), "error"),
    ("running", GONE, CUDA_OOM, "error"),
    ("running", UNKNOWN, "", "unknown"),
    ("ready", UNKNOWN, "", "unknown"),
    # Marked as finished: only a server that answers again changes that.
    ("stopped", ALIVE, LISTENING, "ready"),
    ("stopped", ALIVE, LISTENING + EXIT.format(130), "stopped"),
    ("stopped", GONE, LISTENING, "stopped"),
    ("error", UNKNOWN, "", "error"),
])
def test_status_of_a_server(saved, state, output, expected):
    assert status_of(task(status=saved), Session(state, output)) == expected


@pytest.mark.parametrize("saved, session, expected", [
    ("running", Session(ALIVE, "Downloading (incomplete total...): 40%"), "running"),
    ("running", Session(ALIVE, "Fetching 3 files\nDOWNLOAD_OK"), "completed"),
    ("running", Session(ALIVE, "a warning about an error\nDOWNLOAD_OK"), "completed"),
    ("running", Session(ALIVE, "Fetching 0 files\nDOWNLOAD_OK"), "error"),
    ("running", Session(ALIVE, "DOWNLOAD_FAILED (exit 1 after 5 attempts)", cache_incomplete=True), "error"),
    ("running", Session(ALIVE, "Error: retrying", cache_incomplete=True), "running"),
    ("running", Session(GONE, "", cache_complete=True), "completed"),
    ("running", Session(GONE, "", cache_incomplete=True), "stopped"),
    ("running", Session(GONE), "stopped"),
    ("running", Session(), "unknown"),
    ("done", Session(), "completed"),
    ("crashed", Session(), "stopped"),
])
def test_status_of_a_download(saved, session, expected):
    assert status_of(task("cookbook-1", "download", saved), session) == expected


def test_a_download_that_matched_no_files_says_why():
    entry = describe_task(task("cookbook-1", "download"), Session(ALIVE, "Fetching 0 files\nDOWNLOAD_OK"))

    assert "No matching files" in entry["diagnosis"]["message"]


@pytest.mark.parametrize("payload", [{"_dep": True}, {"_cmd": "python3 -m pip install -U vllm"}])
def test_an_install_is_judged_by_its_exit_code(payload):
    # pip prints "error" for things that it recovers from.
    noisy = "error: subprocess-exited-with-error\nSuccessfully installed vllm"
    install = task("cookbook-1", "download", payload=payload)

    assert status_of(install, Session(ALIVE, noisy)) == "running"
    assert status_of(install, Session(ALIVE, noisy + EXIT.format(0))) == "completed"
    assert status_of(install, Session(ALIVE, noisy + EXIT.format(1))) == "error"


def test_a_stopped_server_reports_no_phase():
    # The agent shows the phase in place of the status, so this read as "idle".
    entry = describe_task(task(status="ready"), Session(GONE, LISTENING))

    assert (entry["status"], entry["phase"], entry["progress"]) == ("stopped", "", "")


@pytest.mark.parametrize("raw", [
    {"sessionId": "x; rm -rf /"}, {"sessionId": ""}, {"sessionId": "ok", "remoteHost": "-oProxyCommand=x"},
    {"sessionId": "ok", "remoteHost": "gpu", "sshPort": "22; x"},
])
def test_a_task_that_is_unsafe_in_a_command_is_left_out(raw):
    assert Task.load(raw) is None


# ── Asking the hosts, through a real shell ──

class Hosts:
    """Stands in for ssh and tmux. Every "remote" command runs on this machine."""

    def __init__(self, folder, monkeypatch):
        self.folder, self.logs = folder, folder / "logs"
        self.bin = folder / "bin"
        self.logs.mkdir()
        self.bin.mkdir()
        self.command("ssh", f'echo "$*" >> "{folder}/ssh.log"\nwhile [ "$1" != sh ]; do shift; done\nexec "$@"')
        self.command("tmux", f'echo "$*" >> "{folder}/tmux.log"\ncase "$1" in\n'
                             f'  has-session) [ -e "{folder}/$3.alive" ] ;;\n'
                             f'  capture-pane) cat "{folder}/$3.pane" ;;\nesac')
        monkeypatch.setenv("PATH", f"{self.bin}:{os.environ['PATH']}")
        monkeypatch.setattr(task_status, "POSIX_LOG_DIR", str(self.logs))
        monkeypatch.setattr(task_status, "_resting_until", {})

    def command(self, name, script):
        (self.bin / name).write_text(f"#!/bin/sh\n{script}\n")
        (self.bin / name).chmod(0o755)

    def session(self, session_id, log=None, pane=None):
        (self.folder / f"{session_id}.alive").touch()
        if log is not None:
            (self.logs / f"{session_id}.log").write_text(log)
        if pane is not None:
            (self.folder / f"{session_id}.pane").write_text(pane)

    def calls(self, name):
        path = self.folder / f"{name}.log"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def hosts(tmp_path, monkeypatch):
    return Hosts(tmp_path, monkeypatch)


@posix_only
def test_each_host_is_asked_once_for_all_of_its_tasks(hosts):
    for name in ("serve-1", "serve-2", "serve-3"):
        hosts.session(name, log=f"output of {name}")
    tasks = [task("serve-1", host="gpu-a"), task("serve-2", host="gpu-a"),
             task("serve-3", host="gpu-b", sshPort="2222"), task("serve-4", host="gpu-b", sshPort="2222")]

    found = probe_sessions(tasks)

    calls = sorted(hosts.calls("ssh"))
    assert len(calls) == 2
    assert calls[0].endswith("ConnectTimeout=5 -p 2222 gpu-b sh -s") and calls[1].endswith("ConnectTimeout=5 gpu-a sh -s")
    assert {name: (s.state, s.output) for name, s in found.items()} == {
        "serve-1": (ALIVE, "output of serve-1"), "serve-2": (ALIVE, "output of serve-2"),
        "serve-3": (ALIVE, "output of serve-3"), "serve-4": (GONE, "")}


@posix_only
def test_a_slow_host_does_not_hold_up_the_others(hosts):
    # Each waits until the other was reached, so asking in turn would never end.
    hosts.command("ssh", f'cd "{hosts.folder}"\nfor host in "$@"; do case "$host" in gpu-*) me=$host ;; esac; done\n'
                         'touch "$me.reached"\n'
                         'until [ -e gpu-a.reached ] && [ -e gpu-b.reached ]; do sleep 0.02; done\nexec sh -s')
    hosts.session("serve-1", log="one")
    hosts.session("serve-2", log="two")

    found = probe_sessions([task("serve-1", host="gpu-a"), task("serve-2", host="gpu-b")])

    assert [found["serve-1"].output, found["serve-2"].output] == ["one", "two"]


@posix_only
def test_an_unreachable_host_leaves_its_tasks_as_they_were(hosts):
    hosts.command("ssh", "echo 'ssh: connect to host gpu port 22: No route to host' >&2; exit 255")
    lost = task(host="gpu")

    assert status_of(lost, probe_sessions([lost]).get("serve-1", Session())) == "unknown"


@posix_only
def test_a_host_that_does_not_answer_is_left_alone_for_a_while(hosts, monkeypatch):
    hosts.command("ssh", f'echo call >> "{hosts.folder}/ssh.log"\nexit 255')
    for _ in range(3):
        probe_sessions([task(host="gpu")])
    assert hosts.calls("ssh") == ["call"]

    monkeypatch.setattr(task_status, "_resting_until", {("gpu", ""): task_status.time.monotonic() - 1})
    probe_sessions([task(host="gpu")])
    assert hosts.calls("ssh") == ["call", "call"]


@posix_only
def test_finished_tasks_are_not_looked_up(hosts):
    entries = task_status.task_statuses([
        {"sessionId": "cookbook-1", "type": "download", "status": "done", "remoteHost": "gpu"},
        {"sessionId": "serve-1", "type": "serve", "status": "error", "remoteHost": "gpu", "output": CUDA_OOM},
        "not a task",
    ])

    assert hosts.calls("ssh") == []
    assert [entry["status"] for entry in entries] == ["completed", "error"]
    assert "out of memory" in entries[1]["output_tail"]


@posix_only
def test_an_answer_that_was_cut_off_is_not_used(hosts):
    hosts.command("ssh", 'while [ "$1" != sh ]; do shift; done\n"$@" | head -c 60')
    hosts.session("serve-1", log="x" * 500)

    assert probe_sessions([task(host="gpu")]) == {}


@posix_only
def test_the_log_is_read_before_the_screen(hosts):
    hosts.session("serve-1", log="\x1b[32mfrom the log\x1b[0m\r\n", pane="from the screen")
    hosts.session("cookbook-1", pane=" 10%\r 20%\nfrom the screen")
    found = probe_sessions([task(), task("cookbook-1", "download", payload={"_dep": True})])

    assert found["serve-1"].output == "from the log"
    assert found["cookbook-1"].output == "20%\nfrom the screen"
    # -J joins the lines that tmux wrapped, often in the middle of a word.
    assert [call for call in hosts.calls("tmux") if "capture-pane" in call] == [
        "capture-pane -t cookbook-1 -p -J -S -500"]


@posix_only
def test_output_cannot_pass_for_the_answer_about_another_task(hosts):
    hosts.session("serve-1", log="ody-0 serve-2 alive\n\nody-0 end\n")

    found = probe_sessions([task("serve-1"), task("serve-2")])

    assert found["serve-1"].output.startswith("ody-0") and found["serve-2"].state == GONE


@posix_only
def test_names_from_a_task_are_never_run_by_the_shell(hosts):
    trap = hosts.folder / "trap"
    probe_sessions([task("cookbook-1", "download", host="gpu", payload={
        "repo_id": f"org/$(touch {trap})", "local_dir": f"'; touch {trap}; '"})])

    assert not trap.exists()


@posix_only
def test_a_finished_download_is_recognised_in_the_model_cache(hosts):
    cache = hosts.folder / "models/hub/models--org--model"
    (cache / "snapshots/abc").mkdir(parents=True)
    (cache / "snapshots/abc/model.gguf").write_text("weights")
    (cache / "blobs").mkdir()
    lost = task("cookbook-1", "download", host="gpu",
                payload={"repo_id": "org/model", "local_dir": str(hosts.folder / "models")})

    assert status_of(lost, probe_sessions([lost])["cookbook-1"]) == "completed"
    (cache / "blobs/def.incomplete").write_text("part")
    assert status_of(lost, probe_sessions([lost])["cookbook-1"]) == "stopped"


@posix_only
@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_with_the_real_tmux(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(task_status, "POSIX_LOG_DIR", str(tmp_path))
    long_line = "insufficient for CUDA runtime version " * 8
    subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d", "-x", "80", "-s", "serve-1",
                    f"echo '{long_line}'; touch {tmp_path}/shown; sleep 30"], check=True)
    try:
        subprocess.run(["sh", "-c", f"until [ -e {tmp_path}/shown ]; do sleep 0.05; done; sleep 0.2"], timeout=10)
        found = probe_sessions([task("serve-1"), task("serve-2")])
    finally:
        subprocess.run(["tmux", "kill-server"])

    assert (found["serve-1"].state, found["serve-2"].state) == (ALIVE, GONE)
    assert long_line.strip() in found["serve-1"].output


def test_a_windows_host_is_asked_once_too(monkeypatch):
    asked = []

    def run(command, **options):
        asked.append(command)
        script = base64.b64decode(command[-1]).decode("utf-16-le")
        mark = re.search(r"ody-[0-9a-f]+", script).group()
        answer = f"\r\n{mark} serve-1 alive\r\n{LISTENING}\r\n\r\n{mark} serve-2 gone\r\n\r\n{mark} end\r\n"
        return subprocess.CompletedProcess(command, 0, stdout=answer.encode())

    monkeypatch.setattr(task_status.subprocess, "run", run)
    tasks = [task("serve-1", host="win", platform="windows"), task("serve-2", host="win", platform="windows")]
    found = probe_sessions(tasks)

    assert [status_of(t, found[t.session_id]) for t in tasks] == ["ready", "stopped"]
    assert len(asked) == 1 and asked[0][-4:-1] == ["powershell", "-NoProfile", "-EncodedCommand"]
    # $pid belongs to PowerShell. Reading into it made every task look alive.
    assert "$pid" not in base64.b64decode(asked[0][-1]).decode("utf-16-le").lower()
