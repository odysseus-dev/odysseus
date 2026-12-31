"""Opening web pages must work without Docker and for the container's non-root user."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import install_agent_browser  # noqa: E402


@pytest.mark.parametrize("system, machine, name", [
    ("Windows", "AMD64", "agent-browser-win32-x64.exe"), ("Windows", "ARM64", "agent-browser-win32-x64.exe"),
    ("Darwin", "arm64", "agent-browser-darwin-arm64"), ("Linux", "x86_64", "agent-browser-linux-x64"),
])
def test_program_for_each_computer(system, machine, name):
    assert install_agent_browser.binary_name(system, machine) == name


def test_a_changed_download_is_refused(monkeypatch, tmp_path):
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self): return b"not the package"
    monkeypatch.setattr(install_agent_browser.urllib.request, "urlopen", lambda *a, **k: Response())
    with pytest.raises(RuntimeError, match="checksum"):
        install_agent_browser.install(tmp_path)
    assert not list(tmp_path.rglob("agent-browser*"))


def test_same_version_everywhere_and_a_writable_home_in_docker():
    assert f"agent-browser@{install_agent_browser.VERSION} " in (ROOT / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = (ROOT / "docker/entrypoint.sh").read_text(encoding="utf-8")
    assert entrypoint.index("/app/.agent-browser") < entrypoint.index('exec "$GOSU_BIN"')
    for launcher in ("start-macos.sh", "launch-windows.ps1"):
        assert "AGENT_BROWSER_BIN" in (ROOT / launcher).read_text(encoding="utf-8")


def test_browser_tools_load_without_posix_only_modules():
    code = ("import sys, os, signal\nsys.modules['pwd'] = None\ndel signal.SIGKILL, os.getuid\n"
            "from src.agent_tools import web_tools, web_tools_prewave3 as old\nold._user_runtime_dir(); web_tools._user_runtime_dir(); print('ok')")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip().endswith("ok"), done.stderr[-1500:]
