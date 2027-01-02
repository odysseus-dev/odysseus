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
    code = ("import sys, os, signal\nsys.modules['pwd'] = None\nfor module, name in ((signal, 'SIGKILL'), (os, 'getuid')):\n    if hasattr(module, name): delattr(module, name)\n"
            "from src.agent_tools import web_tools, web_tools_prewave3 as old\nold._user_runtime_dir(); web_tools._user_runtime_dir(); print('ok')")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip().endswith("ok"), done.stderr[-1500:]


def test_a_stuck_browser_is_stopped_where_there_are_no_process_groups(monkeypatch):
    from src import process_lifecycle as lifecycle
    killed = []
    monkeypatch.setattr(lifecycle, "IS_WINDOWS", True)
    monkeypatch.delattr(lifecycle.os, "killpg", raising=False)
    monkeypatch.delattr(lifecycle.signal, "SIGKILL", raising=False)
    monkeypatch.setattr(lifecycle.os, "kill", lambda pid, sig: killed.append(pid))
    assert len(lifecycle.term_kill_steps(1)) == 2
    assert lifecycle.signal_group(4321, 4321, lifecycle.signal.SIGTERM) and killed == [4321]


def test_the_browser_starts_on_a_page_that_exists(monkeypatch):
    import socket
    from src import live_browser
    with socket.create_server(("127.0.0.1", 0)) as server:
        local = f"http://127.0.0.1:{server.getsockname()[1]}"
        monkeypatch.setenv("SEARXNG_INSTANCE", local)
        assert live_browser._search_url("a b") == local + "/search?q=a+b"
    assert live_browser._default_url() == "https://duckduckgo.com"
    assert live_browser._search_url("a b") == "https://duckduckgo.com/?q=a+b"
    monkeypatch.setenv("SEARXNG_INSTANCE", "https://search.example.org")
    assert live_browser._default_url() == "https://search.example.org"


def test_interrupted_chrome_install_keeps_part_marker_and_retries(monkeypatch, tmp_path):
    import base64
    import hashlib
    import io
    import tarfile

    name = install_agent_browser.binary_name()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        payload = b"#!/bin/sh\n"
        info = tarfile.TarInfo(f"package/bin/{name}")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    tgz = buf.getvalue()

    fetches = 0

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self): return tgz

    def fake_urlopen(*_a, **_k):
        nonlocal fetches
        fetches += 1
        return Response()

    monkeypatch.setattr(install_agent_browser, "SHA512", base64.b64encode(hashlib.sha512(tgz).digest()).decode())
    monkeypatch.setattr(install_agent_browser.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(install_agent_browser.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(install_agent_browser, "CHROMIUM_FILES", {})  # a computer there is no build for

    install_calls = 0

    def fake_run(cmd, **_kwargs):
        nonlocal install_calls
        install_calls += 1
        if install_calls == 1:
            # Simulate a partial Chrome download before failing.
            partial = tmp_path / ".agent-browser" / "browsers" / "chromium-partial"
            partial.mkdir(parents=True, exist_ok=True)
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(install_agent_browser.subprocess, "run", fake_run)

    folder = tmp_path / "data-agent-browser"
    target = folder / install_agent_browser.VERSION / name
    part = target.with_name(name + ".part")

    with pytest.raises(subprocess.CalledProcessError):
        install_agent_browser.install(folder)

    assert target.is_file()
    assert part.exists()
    assert fetches == 1

    # Retrying skips re-downloading the tarball, re-runs Chrome install, and clears .part.
    assert install_agent_browser.install(folder) == target
    assert fetches == 1
    assert install_calls == 2
    assert not part.exists()
