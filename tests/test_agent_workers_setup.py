"""Launcher contracts without requiring the Docker daemon or touching a real .env."""
import json
from pathlib import Path
import sys

import pytest

from scripts import agent_workers as launcher


@pytest.fixture
def calls(monkeypatch):
    calls = []

    def invoke(args, *, capture=False, env=None):
        calls.append((args, env or {}))
        if "--environment" in args:
            return "COMPOSE_FILE=docker-compose.yml;docker-compose.gpu-amd.yml\nCOMPOSE_PATH_SEPARATOR=;\n"
        if capture:
            return json.dumps({"services": {
                "odysseus": {"environment": {"AUTH_ENABLED": "true"}},
                "agent-workers": {"environment": {"AW_ORIGIN": "http://localhost:7090",
                                                  "AW_UPSTREAM": "http://odysseus:7000"}},
            }})

    monkeypatch.setattr(launcher, "invoke", invoke)
    monkeypatch.delenv("WORKERS_NATIVE_PORT", raising=False)
    return calls


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_native_manager_only(monkeypatch, calls, platform):
    monkeypatch.setattr(sys, "platform", platform)
    launcher.main(["--native"])
    args, env = calls[-1]
    target = "linux" if platform == "linux" else "native"
    assert f"docker-compose.workers-{target}.yml" in args
    assert "docker-compose.yml" not in args
    assert args[-2:] == ["--no-deps", "agent-workers"]
    if platform == "darwin":
        assert env["WORKERS_NATIVE_PORT"] == "7860"


def test_compose_project_and_gpu_are_preserved(calls):
    launcher.main(["--manager-only", "-p", "example-project", "-f", "override.yml"])
    args = calls[-1][0]
    assert args[:2] == ["-p", "example-project"]
    assert args.index("docker-compose.gpu-amd.yml") < args.index(launcher.MANAGER) < args.index("override.yml")
    assert args[-2:] == ["--no-deps", "agent-workers"]


def test_check_only_and_optional_socket(calls):
    launcher.main(["--check"])
    assert all("config" in args for args, _ in calls)
    root = Path(__file__).resolve().parents[1]
    assert "docker.sock" not in (root / "docker-compose.yml").read_text(encoding="utf-8")
    overlay = (root / launcher.MANAGER).read_text(encoding="utf-8")
    assert 'source: "${WORKERS_DOCKER_SOCKET:-/var/run/docker.sock}"' in overlay
    assert "target: /var/run/docker.sock" in overlay
    assert "create_host_path: false" in overlay


def test_linux_overlay_honors_native_port_and_full_upstream():
    overlay = (launcher.ROOT / "docker-compose.workers-linux.yml").read_text(encoding="utf-8")
    assert "${WORKERS_UPSTREAM:-http://127.0.0.1:${WORKERS_NATIVE_PORT:-7000}}" in overlay


@pytest.mark.parametrize("key,value", [
    ("AW_ORIGIN", "http://public.example.test"),
    ("AW_ORIGIN", "https://public.example.test/unexpected"),
    ("AW_ORIGIN", "https://public.example.test:invalid-port"),
    ("AW_UPSTREAM", "https://user:example-secret@upstream.example.test"),
    ("AW_UPSTREAM", "http://upstream.example.test/?token=example-secret"),
    ("AW_UPSTREAM", "http://upstream.example.test:invalid-port"),
    ("AW_UPSTREAM", "file:///invalid"),
])
def test_check_rejects_invalid_addresses_without_echoing_input(monkeypatch, capsys, key, value):
    def config(args, **kwargs):
        assert "config" in args
        settings = {"AW_ORIGIN": "http://localhost:7090", "AW_UPSTREAM": "http://127.0.0.1:7000"}
        settings[key] = value
        return json.dumps({"services": {"agent-workers": {"environment": settings}}})

    monkeypatch.setattr(launcher, "invoke", config)
    with pytest.raises(SystemExit) as error:
        launcher.main(["--native", "--check"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert key.replace("AW_", "WORKERS_") in output.err
    assert not output.out
    assert value not in output.err
    assert "example-secret" not in output.err and "invalid-port" not in output.err


@pytest.mark.parametrize("setting", [{"AUTH_ENABLED":"false"}, {"LOCALHOST_BYPASS":"true"}])
def test_rejects_unsafe_upstream_before_starting(monkeypatch, setting):
    def config(args, **kwargs):
        assert "config" in args
        if "--environment" in args:
            return ""
        return json.dumps({"services": {"odysseus": {"environment": setting}}})

    monkeypatch.setattr(launcher, "invoke", config)
    with pytest.raises(SystemExit):
        launcher.main(["--manager-only"])
