import socket
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import local_searxng  # noqa: E402


def test_same_version_as_docker_and_started_by_both_launchers():
    assert f"-{local_searxng.COMMIT[:9]}@" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for launcher in ("start-macos.sh", "launch-windows.ps1"):
        assert "local_searxng.py" in (ROOT / launcher).read_text(encoding="utf-8")


def test_settings_stay_on_this_computer_with_their_own_secret():
    first, second = (yaml.safe_load(local_searxng.settings_text(8080)) for _ in range(2))
    assert first["server"]["bind_address"] == "127.0.0.1" and first["server"]["port"] == 8080
    assert len(first["server"]["secret_key"]) > 40 and first["server"]["secret_key"] != second["server"]["secret_key"]
    assert "json" in first["search"]["formats"]


def test_installs_nothing_when_a_search_server_is_already_there(monkeypatch, tmp_path):
    monkeypatch.setattr(local_searxng, "install", lambda folder: (_ for _ in ()).throw(AssertionError("installed")))
    monkeypatch.setenv("SEARXNG_INSTANCE", "https://search.example.org")
    assert local_searxng.main(tmp_path) == 0
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv("SEARXNG_INSTANCE", f"http://127.0.0.1:{server.getsockname()[1]}")
        assert local_searxng.main(tmp_path) == 0


@pytest.mark.parametrize("system, machine, preloads", [
    ("darwin", "x86_64", True), ("darwin", "arm64", False), ("linux", "x86_64", False),
])
def test_only_intel_macs_preload_corefoundation(monkeypatch, tmp_path, system, machine, preloads):
    started = {}
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://127.0.0.1:8080")
    monkeypatch.delenv("DYLD_INSERT_LIBRARIES", raising=False)
    monkeypatch.setattr("src.local_server.answers", lambda instance: False)
    monkeypatch.setattr(local_searxng, "install", lambda folder: folder)
    monkeypatch.setattr(local_searxng.sys, "platform", system)
    monkeypatch.setattr(local_searxng.platform, "machine", lambda: machine)
    monkeypatch.setattr(local_searxng.os, "execve", lambda program, command, env: started.update(env))
    monkeypatch.setattr(
        local_searxng.subprocess,
        "call",
        lambda command, env=None, **kwargs: (started.update(env or {}), 0)[1],
    )
    local_searxng.main(tmp_path)
    assert started["SEARXNG_SETTINGS_PATH"] == str(tmp_path / "settings.yml")
    expected = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    assert (started.get("DYLD_INSERT_LIBRARIES", "") == expected) is preloads


def test_intel_mac_corefoundation_preload_preserves_existing_dyld_entries(monkeypatch, tmp_path):
    started = {}
    monkeypatch.setenv("SEARXNG_INSTANCE", "http://127.0.0.1:8080")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/usr/local/lib/custom.dylib")
    monkeypatch.setattr("src.local_server.answers", lambda instance: False)
    monkeypatch.setattr(local_searxng, "install", lambda folder: folder)
    monkeypatch.setattr(local_searxng.sys, "platform", "darwin")
    monkeypatch.setattr(local_searxng.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(local_searxng.os, "execve", lambda program, command, env: started.update(env))
    monkeypatch.setattr(
        local_searxng.subprocess,
        "call",
        lambda command, env=None, **kwargs: (started.update(env or {}), 0)[1],
    )
    local_searxng.main(tmp_path)
    assert started["DYLD_INSERT_LIBRARIES"] == (
        "/usr/local/lib/custom.dylib:/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
