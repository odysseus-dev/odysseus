"""The Landlock boundary, used where bubblewrap cannot create namespaces (Docker)."""
import asyncio
import os
import signal
import sys
import time

import pytest

from src import containment
from src.agent_tools import subprocess_tools

pytestmark = pytest.mark.skipif(not containment._landlock_available(), reason="needs a Linux kernel with Landlock")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "control" / "grants.json")
    monkeypatch.setattr(containment, "MECHANISMS", tuple(m for m in containment.MECHANISMS if m.name != "bubblewrap"))
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def run(workspace, command, *, argv=False, seconds=20):
    async def go():
        prefixes = [p for p in {os.path.realpath(sys.prefix), os.path.realpath(sys.base_prefix)} if not p.startswith("/usr")]
        env = {"PATH": os.environ["PATH"], "HOME": "/nonexistent"}
        spec = containment.agent_spec(str(workspace), env, seconds, readonly_extra=tuple(prefixes))
        grant = containment.acquire(spec, owner="test")
        assert grant.mechanism == "landlock" and grant.contained
        return await containment.run(grant, command, argv=argv)
    result = asyncio.run(go())
    assert result.release.dead
    return result


def python(workspace, source, **options):
    return run(workspace, [sys.executable, "-I", "-c", source], argv=True, **options)


def test_ordinary_shell_work_runs(workspace):
    result = run(workspace, "mkdir a && echo hi > a/b && mv a/b c && chmod +x c && cat < c | tr h H; echo err >&2; exit 7")
    assert (result.stdout, result.stderr, result.exit_code) == ("Hi\n", "err\n", 7)
    assert (workspace / "c").read_text() == "hi\n"


def test_python_has_temp_files_subprocesses_and_a_home(workspace):
    result = python(workspace, "import os,subprocess,tempfile\n"
                    "with tempfile.NamedTemporaryFile() as f: f.write(b'x')\n"
                    "open(os.path.expanduser('~/note'), 'w').write('x')\n"
                    "print(subprocess.run(['echo', 'child'], capture_output=True, text=True, start_new_session=True).stdout)")
    assert result.stdout.strip() == "child", result.stderr


def test_files_outside_the_workspace_are_out_of_reach(workspace, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("app data")
    (workspace / "link").symlink_to(secret)
    result = run(workspace, f"cat {secret}; cat link; echo x > {secret}; echo x > {tmp_path}/new; rm {secret}; mv {secret} s; "
                            f"ln {secret} s; truncate -s 0 {secret}; ls {tmp_path}; cat /proc/{os.getpid()}/environ; "
                            f"cat /proc/{os.getpid()}/cmdline; chmod 0 {secret}")
    assert result.stdout == "" and secret.read_text() == "app data"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["control", "secret", "work"]


def test_the_app_and_its_sockets_cannot_be_reached(workspace, tmp_path):
    result = python(workspace, f"""
import ctypes, os, resource, signal, socket
app, supervisor = {os.getpid()}, os.getppid()
def blocked(name, attempt):
    try: attempt()
    except OSError: return
    print("REACHED", name)
for pid in (app, -app, supervisor, -supervisor, 1, -1):
    blocked(f"kill {{pid}}", lambda: os.kill(pid, 0))
blocked("pidfd", lambda: os.pidfd_open(app))
blocked("limits", lambda: resource.prlimit(app, resource.RLIMIT_NOFILE))
blocked("unix socket", lambda: socket.socket(socket.AF_UNIX))
libc = ctypes.CDLL(None, use_errno=True)
if libc.unshare(0x10000000) == 0: print("REACHED namespace")
if libc.ptrace(16, app, None, None) == 0: print("REACHED ptrace")
socket.socketpair(); socket.socket().close(); os.kill(os.getpid(), 0); resource.prlimit(0, resource.RLIMIT_NOFILE)
print("done")
""")
    assert result.stdout == "done\n", result.stdout + result.stderr


def alive(marker):
    found = []
    for name in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{name}/cmdline", "rb") as line:
                if marker in line.read().split(b"\0"):
                    found.append(int(name))
        except OSError:
            pass
    return found


def test_daemons_end_with_the_command(workspace):
    result = run(workspace, "(setsid setsid sleep 7131 >/dev/null 2>&1 &); sleep 0.3; echo ok")
    assert result.stdout == "ok\n" and not alive(b"7131")


def test_timeout_ends_the_whole_tree(workspace):
    started = time.monotonic()
    result = run(workspace, "trap '' TERM; (setsid sleep 7132 &); sleep 7132", seconds=1)
    assert result.timed_out and time.monotonic() - started < 6 and not alive(b"7132")


def test_a_command_ending_its_own_group_is_still_cleaned_up(workspace):
    result = run(workspace, "(setsid sleep 7133 &); sleep 0.2; kill -9 0")
    assert result.exit_code == 128 + signal.SIGKILL and not alive(b"7133")


def test_supervisor_ends_when_the_app_dies(workspace):
    source = ("import asyncio, sys; from src import containment as c; from pathlib import Path\n"
              f"c._store_path = lambda: Path({str(workspace / 'g.json')!r}); c.MECHANISMS = c.MECHANISMS[1:]\n"
              f"g = c.acquire(c.agent_spec({str(workspace)!r}, {{'PATH': '/usr/bin:/bin'}}, 60), owner='x')\n"
              "asyncio.run(c.run(g, '(setsid sleep 7134 &); sleep 7134'))")
    import subprocess
    app = subprocess.Popen([sys.executable, "-c", source], cwd=os.path.dirname(os.path.dirname(containment.__file__)))
    deadline = time.monotonic() + 15
    while not alive(b"7134") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert alive(b"7134")
    app.kill()
    app.wait()
    deadline = time.monotonic() + 5
    while alive(b"7134") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(b"7134")


def test_a_killed_supervisor_is_not_reported_as_a_clean_end(workspace):
    async def go():
        spec = containment.agent_spec(str(workspace), {"PATH": os.environ["PATH"]}, 20)
        grant = containment.acquire(spec, owner="test")
        task = asyncio.create_task(containment.run(grant, "sleep 3"))
        while not task.done() and not containment._load_records().get(grant.id, {}).get("execution_started"):
            await asyncio.sleep(0.02)
        os.kill(containment._load_records()[grant.id]["pid"], signal.SIGKILL)
        return await task
    assert not asyncio.run(go()).release.dead


def test_network_isolation_is_not_claimed(workspace):
    spec = containment.agent_spec(str(workspace), {}, 5, network=containment.NETWORK_NONE)
    assert containment.NETWORK in containment.probe(spec).degraded


def test_workspace_alias_inside_a_real_workspace_folder():
    rewrite = subprocess_tools._replace_workspace_alias
    assert rewrite("cat /workspace/a", "/data/w") == "cat /data/w/a"
    assert rewrite("cat /workspace/project/a /workspace/b", "/workspace/project") == "cat /workspace/project/a /workspace/project/b"
