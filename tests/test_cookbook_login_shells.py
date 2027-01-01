"""Cookbook commands work on servers whose login shell is not POSIX (#5689)."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from core.platform_compat import posix_shell_command
from routes import cookbook_routes

ROOT = Path(__file__).resolve().parents[1]
STAND_IN = [sys.executable, str(ROOT / "tests/helpers/login_shell.py")]
LOGIN_SHELLS = {"stand-in": STAND_IN} | {
    name: [path, "-c"] for name in ("sh", "bash", "zsh", "fish") if (path := shutil.which(name))}
SCRIPTS = [
    'A="$(echo hi)"; if [ -n "$A" ]; then echo "$A there"; fi',
    r"""printf '%s\n' 'one \ two \\ three' "it's" | sed 's/\(o\)ne/[\1]/'""",
    "for i in 1 2; do echo \"$i\"; done\necho last \\\nline; exit 3",
]


@pytest.fixture
def server(tmp_path, monkeypatch):
    """`ssh` that hands its command to a login shell on this machine, where tmux writes down what it was asked."""
    tools = tmp_path / "bin"
    tools.mkdir()
    asked = tmp_path / "asked"
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)

    def use(login_shell):
        tool("ssh", 'while [ $# -gt 1 ]; do shift; done\nexec ' + " ".join(LOGIN_SHELLS[login_shell]) + ' "$1"')

    tool("tmux", f'printf "%s|" "$@" >> {asked}; echo >> {asked}')
    use("stand-in")
    use.asked = lambda: asked.read_text().splitlines() if asked.exists() else []
    return use


@pytest.mark.parametrize("login_shell", LOGIN_SHELLS)
@pytest.mark.parametrize("script", SCRIPTS)
def test_a_script_means_the_same_in_every_login_shell(login_shell, script):
    expected = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    result = subprocess.run([*LOGIN_SHELLS[login_shell], posix_shell_command(script)], capture_output=True, text=True)
    assert (result.stdout, result.returncode) == (expected.stdout, expected.returncode)


def test_the_stand_in_refuses_what_fish_refuses():
    for line in SCRIPTS:
        assert subprocess.run([*STAND_IN, line], capture_output=True).returncode != 0


@pytest.mark.parametrize("login_shell", LOGIN_SHELLS)
def test_a_task_is_started_and_read(server, tmp_path, login_shell):
    server(login_shell)
    (tmp_path / "run.sh").write_text("#!/bin/sh\n")
    for command in (cookbook_routes._remote_tmux_launch_command("serve-1", "run.sh"),
                    cookbook_routes._remote_tmux_command("capture-pane", "-t", "serve-1", "-p")):
        subprocess.run(["ssh", "gpu-box", command], check=True, cwd=tmp_path)
    assert server.asked()[1:] == ["new-session|-d|-s|serve-1|./run.sh|", "capture-pane|-t|serve-1|-p|"]


@pytest.mark.parametrize("login_shell", LOGIN_SHELLS)
def test_commands_of_the_page(server, login_shell):
    """The page builds a command for the shell of Odysseus, which passes it to SSH."""
    server(login_shell)
    module = (ROOT / "static/js/cookbook/domain/server/remoteCommand.js").as_uri()
    code = f"""
        import {{ sshCommand, sshScript }} from {json.dumps(module)};
        const scripts = {json.dumps(SCRIPTS)};
        console.log(JSON.stringify([
            ...scripts.map(script => sshScript('gpu-box', script, {{ port: 2222, options: '-o ConnectTimeout=4' }})),
            sshCommand('win-box', `powershell -Command "$p = 'a'; $p"`, {{ port: '22' }}),
        ]));"""
    built = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, check=True)
    *commands, windows = json.loads(built.stdout)
    for script, command in zip(SCRIPTS, commands):
        assert command.startswith("ssh -o ConnectTimeout=4 -p 2222 gpu-box ")
        expected = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        result = subprocess.run(command, shell=True, capture_output=True, text=True)
        assert (result.stdout, result.returncode) == (expected.stdout, expected.returncode)
    # Windows has no `sh`: its command line arrives exactly as written.
    assert windows == """ssh win-box 'powershell -Command "$p = '\\''a'\\''; $p"'"""


@pytest.mark.parametrize("host,folder", [("win-box", "odysseus-sessions"), ("", "odysseus-tmux")])
def test_windows_session_files(host, folder):
    """PowerShell does not expand ``$env:TEMP`` between single quotes, so Stop never found its process."""
    asked = {"kind": "windows-commands", "task": {"sessionId": "serve-1", "remoteHost": host}}
    output = subprocess.run(
        ["node", "--experimental-vm-modules", "tests/helpers/cookbook_queued_placeholders.mjs"],
        input=json.dumps(asked), cwd=ROOT, capture_output=True, text=True, check=True).stdout
    for command, name in zip(json.loads(output), ["log", "pid", "pid", "pid"], strict=True):
        if host:
            *_, target, command = shlex.split(command)
            assert target == host
        assert command.startswith('powershell -Command "')
        assert f"(Join-Path $env:TEMP '{folder}\\serve-1.{name}')" in command
