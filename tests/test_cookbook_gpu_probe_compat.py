"""Cookbook GPU probe compatibility at the real route boundary."""
from unittest.mock import AsyncMock

import pytest

from routes import cookbook_routes


@pytest.fixture
def gpu_endpoint(monkeypatch):
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    return next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/cookbook/gpus" and "GET" in route.methods
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, NotImplementedError])
async def test_missing_local_gpu_probe_executable_returns_diagnostics(gpu_endpoint, monkeypatch, error):
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", False)
    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", AsyncMock(side_effect=error("fixture")))
    result = await gpu_endpoint(None)
    assert result["ok"] is False
    assert result["gpus"] == []
    assert result["error"]
    assert "fixture" not in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, NotImplementedError])
async def test_missing_remote_ssh_returns_diagnostics(gpu_endpoint, monkeypatch, error):
    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", AsyncMock(side_effect=error("fixture")))
    result = await gpu_endpoint(None, host="gpu-box")
    assert result["ok"] is False
    assert result["gpus"] == []
    assert "SSH" in result["error"]
    assert "fixture" not in result["error"]


@pytest.mark.asyncio
async def test_windows_without_nvidia_does_not_launch_posix_probe(gpu_endpoint, monkeypatch):
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", True)
    calls = []

    async def launch(*args, **kwargs):
        calls.append(args)
        raise FileNotFoundError("fixture")

    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", launch)
    result = await gpu_endpoint(None)
    assert result["ok"] is False
    assert result["gpus"] == []
    assert calls
    assert all(call[0] == "nvidia-smi" for call in calls)


@pytest.mark.asyncio
async def test_remote_nvidia_success_preserves_gpu_result(gpu_endpoint, monkeypatch):
    async def ssh(host, port, command, **kwargs):
        if "--query-gpu=" in command:
            return 0, b"0, Test GPU, 2000, 4000, 2000, 1, GPU-test\n", b""
        return 0, b"123,GPU-test,fixture,128\n", b""

    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", ssh)
    result = await gpu_endpoint(None, host="gpu-box")
    assert result["ok"] is True
    assert result["backend"] == "cuda"
    assert result["gpus"][0]["free_mb"] == 2000
    assert result["gpus"][0]["processes"] == [
        {"pid": 123, "name": "fixture", "used_mb": 128}
    ]
