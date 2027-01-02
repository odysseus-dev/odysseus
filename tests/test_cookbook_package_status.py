"""Which packages Cookbook says are installed, here and on another server.

The packages are small stand-ins on the Python path. The other server is a
shell on this machine in place of SSH, so the real check runs in both cases.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from routes import shell_routes
from routes.cookbook import package_status
from routes.cookbook.package_probe import PACKAGES, command_version, probe

LOGIN_SHELL = Path(__file__).parent / "helpers/login_shell.py"


@pytest.fixture
def packages(tmp_path, monkeypatch):
    """Install stand-ins with ``install(module, code, dist)`` and ask with ``ask()``."""
    folder = tmp_path / "site"
    folder.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(folder))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(shell_routes, "_require_admin", lambda request: None)
    monkeypatch.setattr(shell_routes, "_reject_cross_site", lambda request: None)
    monkeypatch.setattr(shell_routes, "_ssh_base_argv", lambda host, port: [sys.executable, str(LOGIN_SHELL)])
    monkeypatch.setattr(shell_routes, "_PACKAGE_STATUS_CACHE", {})
    monkeypatch.setattr(package_status, "_loaded", {})
    endpoint = next(route.endpoint for route in shell_routes.setup_shell_routes().routes
                    if route.path == "/api/cookbook/packages")

    class Packages:
        marks = tmp_path / "imported"

        def install(self, name, code="", dist=None, version="1.0"):
            (folder / f"{name}.py").write_text(
                f"open({str(self.marks)!r}, 'a').write({name + ' '!r})\n{code}\n")
            info = folder / f"{(dist or name).replace('-', '_')}-{version}.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist or name}\nVersion: {version}\n")

        def imported(self):
            return self.marks.read_text().split() if self.marks.exists() else []

        async def ask(self, **query):
            shell_routes._PACKAGE_STATUS_CACHE.clear()
            answer = await endpoint(object(), **query)
            return {row["name"]: row for row in answer["packages"]}

    return Packages()


@pytest.mark.asyncio
async def test_bundles_are_found_by_what_they_install(packages):
    before = await packages.ask()
    assert not any(before[name]["installed"] for name in ("sam_mask", "diffusers"))
    packages.install("markitdown")
    for name in ("transformers", "torch", "diffusers"):
        packages.install(name)
    after = await packages.ask()
    assert all(after[name]["installed"] for name in ("office_docs", "sam_mask", "diffusers", "transformers"))
    assert after["office_docs"]["status_note"] == "Office document extraction: markitdown 1.0"


@pytest.mark.asyncio
async def test_packages_are_never_imported_into_the_server(packages):
    packages.install("transformers")
    packages.install("torch")
    rows = await packages.ask(only="sam_mask")
    assert list(rows) == ["sam_mask"] and rows["sam_mask"]["installed"] is True
    assert packages.imported() == ["transformers", "torch"]
    assert not {"transformers", "torch"} & {name for name, module in sys.modules.items()
                                             if str(getattr(module, "__file__", "")).startswith(os.environ["PYTHONPATH"])}


@pytest.mark.asyncio
@pytest.mark.parametrize("code, reason", [
    ("raise FileNotFoundError('no CUDA folder')", "FileNotFoundError: no CUDA folder"),
    ("raise SystemExit(1)", "SystemExit: 1"),
    ("import os; os._exit(3)", "the import ended the Python process"),
])
async def test_a_package_that_cannot_load_says_why(packages, code, reason):
    packages.install("rembg", code)
    packages.install("transformers")
    rows = await packages.ask()
    assert rows["rembg"]["installed"] is False
    assert rows["rembg"]["status_note"] == f"Installed, but it cannot be loaded: {reason}"
    assert rows["transformers"]["installed"] is True


@pytest.mark.asyncio
async def test_a_working_package_is_loaded_once_per_version(packages):
    packages.install("rembg")
    for _ in range(3):
        assert (await packages.ask(only="rembg"))["rembg"]["installed"] is True
    assert packages.imported() == ["rembg"]
    package_status.forget_local_checks()
    await packages.ask(only="rembg")
    assert packages.imported() == ["rembg", "rembg"]


@pytest.mark.asyncio
async def test_a_failure_is_tried_again(packages):
    packages.install("rembg", "raise ImportError('libGL is missing')")
    assert (await packages.ask(only="rembg"))["rembg"]["installed"] is False
    packages.install("rembg")
    assert (await packages.ask(only="rembg"))["rembg"]["installed"] is True


@pytest.mark.asyncio
async def test_another_server_reports_its_packages(packages, tmp_path):
    commands = tmp_path / "home" / ".local" / "bin"
    commands.mkdir(parents=True)
    (commands / "vllm").write_text("#!/bin/sh\n")
    (commands / "vllm").chmod(0o755)
    packages.install("vllm", version="0.9.2")
    packages.install("sglang")
    rows = await packages.ask(host="gpu-box")
    assert rows["vllm"]["installed"] is True
    assert "vllm 0.9.2" in rows["vllm"]["status_note"]
    assert rows["sglang"]["installed"] is True
    assert rows["diffusers"]["installed"] is False
    # Nothing is imported there.
    assert packages.imported() == []


_POWERSHELL_COMMAND_PREFIX = "powershell -NoProfile -EncodedCommand "


def _decode_powershell_command(command: str) -> str:
    assert command.startswith(_POWERSHELL_COMMAND_PREFIX)
    encoded = command[len(_POWERSHELL_COMMAND_PREFIX):]
    return base64.b64decode(encoded).decode("utf-16-le")


@pytest.mark.asyncio
async def test_windows_server_runs_probes_in_powershell(packages, monkeypatch, tmp_path):
    """Windows probes use one encoded PowerShell command, whatever the login shell is."""
    log = tmp_path / "ssh-calls.jsonl"
    fake_ssh = tmp_path / "windows_ssh.py"
    fake_ssh.write_text(
        "import base64, json, os, re, sys\n"
        f"LOG = {str(log)!r}\n"
        "PREFIX = 'powershell -NoProfile -EncodedCommand '\n"
        "command = sys.argv[1]\n"
        "script = base64.b64decode(command[len(PREFIX):]).decode('utf-16-le') if command.startswith(PREFIX) else ''\n"
        "open(LOG, 'a', encoding='utf-8').write(json.dumps({'command': command, 'script': script}) + '\\n')\n"
        "if 'python -X utf8 -' in script:\n"
        "    python_part = script.split('python -X utf8 - ', 1)[1].split(';', 1)[0]\n"
        "    names = re.findall(r\"'([^']+)'\", python_part)\n"
        "    os.execv(sys.executable, [sys.executable, '-', *names])\n"
        "elif 'Get-Command' in script:\n"
        "    found = {'docker', 'git'}\n"
        "    for name in re.findall(r\"Get-Command '([^']+)'\", script):\n"
        "        print(f'{name}={int(name in found)}')\n"
        "else:\n"
        "    raise SystemExit('unexpected remote command')\n"
    )
    monkeypatch.setattr(
        shell_routes,
        "_ssh_base_argv",
        lambda host, port: [sys.executable, str(fake_ssh)],
    )
    packages.install("sglang")
    rows = await packages.ask(host="windows-pc", platform="windows")
    assert rows["sglang"]["installed"] is True
    assert rows["diffusers"]["installed"] is False
    assert "probe_error" not in rows["sglang"]
    assert rows["docker"]["installed"] is True
    assert rows["tmux"]["installed"] is False
    assert rows["tmux"]["applicable"] is False
    assert "not used on Windows" in rows["tmux"]["status_note"]
    # Windows uses ready-made llama-server builds, so missing cmake/g++ is not a warning
    assert "build_deps_missing" not in rows["llama_cpp"]
    assert "build deps" not in (rows["llama_cpp"].get("status_note") or "")
    # Nothing is imported on the Windows target either.
    assert packages.imported() == []
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    # One package probe and one system probe, no POSIX `sh -c` or extra llama-server probe
    assert len(calls) == 2
    package_call, system_call = calls
    assert all(call["command"].startswith(_POWERSHELL_COMMAND_PREFIX) for call in calls)
    assert "python -X utf8 -" in package_call["script"]
    assert "'sglang'" in package_call["script"]
    assert "Get-Command 'docker'" in system_call["script"]
    assert all("sh -c" not in call["script"] for call in calls)
    assert all("command -v llama-server" not in call["script"] for call in calls)


def test_windows_package_probe_script_uses_env_interpreter():
    script = shell_routes._windows_package_probe_script(
        r"C:\Users\me\My Env", ["llama_cpp", "sglang"]
    )
    assert "Activate.ps1" not in script
    assert r"'C:\Users\me\My Env\Scripts\python.exe'" in script
    assert r"'C:\Users\me\My Env\python.exe'" in script
    assert "Test-Path -LiteralPath" in script
    assert "& $python -X utf8 - 'llama_cpp' 'sglang'" in script
    script = shell_routes._windows_package_probe_script("~\\venv", ["vllm"])
    assert "(Join-Path $HOME 'venv\\Scripts\\python.exe')" in script
    assert "(Join-Path $HOME 'venv\\python.exe')" in script
    script = shell_routes._windows_package_probe_script(
        r"C:\venv\Scripts\Activate.ps1", ["vllm"]
    )
    assert r"'C:\venv\Scripts\python.exe'" in script
    assert "Activate.ps1" not in script
    script = shell_routes._windows_package_probe_script(
        r"C:\Users\O'Brien\Zoë\venv", ["vllm"]
    )
    assert r"'C:\Users\O''Brien\Zoë\venv\Scripts\python.exe'" in script


def test_windows_probe_helpers_reject_untrusted_tokens():
    with pytest.raises(ValueError):
        shell_routes._windows_package_probe_script(None, ["vllm; calc"])
    with pytest.raises(ValueError):
        shell_routes._windows_package_probe_script("C:\\venv\ncalc", ["vllm"])
    with pytest.raises(ValueError):
        shell_routes._ssh_powershell_argv("user@host", None, "")
    with pytest.raises(ValueError):
        shell_routes._ssh_powershell_argv("-oProxyCommand=calc", None, "Write-Output 1")


def test_windows_system_probe_script_checks_each_command():
    script = shell_routes._windows_system_probe_script(["tmux", "docker"])
    assert "Get-Command 'tmux'" in script
    assert "Write-Output 'tmux=1'" in script
    assert "Get-Command 'docker'" in script
    assert "$ProgressPreference = 'SilentlyContinue'" in script
    argv = shell_routes._ssh_powershell_argv("user@host", None, script)
    assert _decode_powershell_command(argv[-1]) == script


def test_windows_system_probe_script_runs_in_powershell_when_available():
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell is not installed")
    script = shell_routes._windows_system_probe_script(["odysseus-missing-command"])
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        [shell, "-NoProfile", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert "odysseus-missing-command=0" in result.stdout


@pytest.mark.asyncio
async def test_a_failed_check_does_not_call_packages_missing(packages, monkeypatch):
    monkeypatch.setattr(package_status, "_PROBE", "raise SystemExit('python is broken')")
    rows = await packages.ask(host="gpu-box")
    assert rows["vllm"]["installed"] is None
    assert "python is broken" in rows["vllm"]["probe_error"]
    # A package of this server, checked with the same broken script.
    assert rows["rembg"]["installed"] is None


@pytest.mark.asyncio
async def test_each_package_is_looked_up_under_the_name_pip_uses(packages):
    for row in (await packages.ask()).values():
        named = re.split(r"[\[<>=!~;\s]", row["pip"].strip())[0]
        if row.get("kind") == "system" or not named or "+" in named or "/" in named:
            continue
        known = PACKAGES.get(row["name"], (None, [row["name"], row["name"].replace("_", "-")]))[1]
        assert named in known, row["name"]


def test_a_folder_with_the_same_name_is_not_a_package(tmp_path, monkeypatch):
    (tmp_path / "sglang").mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    found = probe("sglang")
    assert found["modules"]["sglang"]["found"] is True
    assert package_status.is_installed("sglang", found) is False


def test_a_report_may_follow_other_output():
    assert package_status.read_report('Welcome {name}\n{"vllm": {"dists": {}}, "x": 1}\nbye') == {"vllm": {"dists": {}}}
    with pytest.raises(ValueError):
        package_status.read_report("Traceback")


def test_command_version_reads_windows_layout(tmp_path):
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    command = scripts / "vllm.exe"
    command.write_text("")
    dist_info = tmp_path / "venv" / "Lib" / "site-packages" / "vllm-0.9.2.dist-info"
    dist_info.mkdir(parents=True)
    assert command_version(str(command), "vllm") == "0.9.2"


def test_the_check_runs_on_older_pythons():
    import ast
    from pathlib import Path
    source = Path(package_status.__file__).with_name("package_probe.py").read_text()
    ast.parse(source, feature_version=(3, 8))
    # Windows `python -` decodes stdin with its ANSI code page (UTF-8 mode is
    # requested, but keeping the probe ASCII makes older/slower setups safe too).
    assert package_status.probe_source_bytes().decode("ascii")
    assert len(package_status.probe_command(["vllm"])) < 32_000
    json.dumps(probe("vllm"))


@pytest.mark.asyncio
async def test_packages_installed_while_running_can_be_used(packages, tmp_path, monkeypatch):
    """The folder of ``pip install --user`` may appear after the server started (#4810)."""
    folder = tmp_path / "user-site"
    monkeypatch.setattr("site.getusersitepackages", lambda: str(folder))
    monkeypatch.setattr(sys, "path", list(sys.path))
    await packages.ask()
    assert str(folder) not in sys.path
    folder.mkdir()
    (folder / "shim.pth").write_text("import sys; sys.ody_shim_ran = True\n")
    try:
        await packages.ask()
        assert str(folder) in sys.path and sys.ody_shim_ran
    finally:
        del sys.ody_shim_ran
