"""Cookbook GPU probe compatibility at the real route boundary."""
import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from fastapi import FastAPI

from routes import cookbook_helpers, cookbook_routes
from routes.cookbook.gpu_probe import _probe_amd_sysfs, _probe_apple_unified_memory
from services.hwfit import hardware


@pytest.fixture(autouse=True)
def isolate_probes(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail(f"Unexpected probe execution: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected)
    monkeypatch.setattr(cookbook_helpers, "run_ssh_command_async", unexpected)
    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", unexpected)
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", False)
    monkeypatch.setattr(cookbook_routes, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(hardware, "detect_system", unexpected)


@pytest.fixture
async def gpu_client(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin")

    @app.middleware("http")
    async def set_identity(request, call_next):
        request.state.current_user = request.headers.get("x-test-user")
        return await call_next(request)

    app.include_router(cookbook_routes.setup_cookbook_routes())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": "admin"},
    ) as client:
        yield client


@pytest.mark.parametrize("user", ["", "member"])
async def test_gpu_admin_check_precedes_validation(gpu_client, user):
    response = await gpu_client.get(
        "/api/cookbook/gpus", params={"host": "-invalid", "ssh_port": "0"}, headers={"x-test-user": user}
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "Admin only"}


@pytest.mark.parametrize("params", [
    {"host": "-invalid"}, {"host": "alice@-invalid"}, {"ssh_port": "0"},
    {"host": "box", "ssh_port": "65536"}, {"host": "box", "ssh_port": "abc"},
])
async def test_gpu_invalid_target_never_dispatches(gpu_client, params):
    response = await gpu_client.get("/api/cookbook/gpus", params=params)
    assert response.status_code == 400
    field = "ssh_port" if "ssh_port" in params else "remote_host"
    assert response.json()["detail"].startswith(f"Invalid {field}")


async def test_local_cuda_queries_and_process_failure(gpu_client, monkeypatch):
    inventory = b"invalid row\n2, Card, 50, 100, 50, 4, GPU-2\n"
    launch = AsyncMock(side_effect=[
        SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(inventory, b""))),
        SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"denied"))),
    ])
    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", launch)
    response = await gpu_client.get("/api/cookbook/gpus", params={"host": "", "ssh_port": ""})
    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "backend": "cuda", "source": "nvidia-smi",
        "gpus": [{
            "index": 2, "name": "Card", "uuid": "GPU-2", "free_mb": 50, "total_mb": 100,
            "used_mb": 50, "util_pct": 4, "busy": False, "processes": [],
        }],
    }
    assert [c.args for c in launch.await_args_list] == [
        ("nvidia-smi", "--query-gpu=index,name,memory.free,memory.total,memory.used,utilization.gpu,uuid",
         "--format=csv,noheader,nounits"),
        ("nvidia-smi", "--query-compute-apps=pid,gpu_uuid,process_name,used_memory",
         "--format=csv,noheader,nounits"),
    ]


@pytest.mark.parametrize(("port", "normalized"), [("", None), ("00001", "1"), ("65535", "65535")])
async def test_remote_fallback_order_and_target(gpu_client, monkeypatch, port, normalized):
    # Both substitutions must take effect even after the router has been mounted.
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", True)
    ssh = AsyncMock(side_effect=[
        asyncio.TimeoutError(), (0, b"", b""), (0, b"Linux\n", b""),
        (0, b"", b""), (0, b"42\n42\ninvalid\n", b""), (0, b"worker\n", b""),
    ])
    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", ssh)
    response = await gpu_client.get("/api/cookbook/gpus", params={"host": "alice@box", "ssh_port": port})
    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "backend": "generic", "source": "gpu-devices",
        "fallback_from": "nvidia-smi", "nvidia_error": "nvidia-smi timed out",
        "gpus": [{
            "index": 0, "name": "GPU device holders", "uuid": "dev-dri", "free_mb": 0,
            "total_mb": 0, "used_mb": 0, "util_pct": 0, "busy": True,
            "backend": "generic", "source": "gpu-devices",
            "processes": [{"pid": 42, "name": "worker", "used_mb": 0}],
        }],
    }
    expected = [
        ("--query-gpu=", 8), ("--query-compute-apps=", 5), ("uname -s", 6),
        ("ls -1 /sys/class/drm", 4), ("lsof -w", 5), ("ps -p 42", 3),
    ]
    for invocation, (command, timeout) in zip(ssh.await_args_list, expected, strict=True):
        assert invocation.args[:2] == ("alice@box", normalized)
        assert command in invocation.args[2]
        assert invocation.kwargs == {"timeout": timeout, "connect_timeout": 5, "strict_host_key_checking": False}
        if not command.startswith("--query"):
            assert invocation.args[2].startswith("sh -l -c ")


async def test_local_probe_timeouts_kill_and_drain(gpu_client, monkeypatch):
    processes = []

    async def launch(*args, **kwargs):
        proc = Mock()
        proc.communicate = AsyncMock(side_effect=[asyncio.TimeoutError(), (b"", b"")])
        processes.append((args, proc))
        return proc

    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", launch)
    response = await gpu_client.get("/api/cookbook/gpus")
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": "nvidia-smi timed out", "gpus": []}
    assert [args[0] for args, _ in processes] == ["nvidia-smi", "nvidia-smi", "/bin/sh", "/bin/sh", "/bin/sh"]
    for args, proc in processes:
        if args[0] == "/bin/sh":
            assert args[1] == "-c"
        assert proc.mock_calls == [call.communicate(), call.kill(), call.communicate()]
        assert proc.communicate.await_count == 2


@pytest.mark.parametrize("hwfit", [True, False])
async def test_darwin_prefers_hwfit_then_apple_shell(gpu_client, monkeypatch, hwfit):
    monkeypatch.setattr(cookbook_routes, "sys", SimpleNamespace(platform="darwin"))
    detect = Mock(return_value={
        "backend": "mps", "gpu_count": 1, "gpu_vram_gb": 8, "available_ram_gb": 2,
    } if hwfit else {})
    monkeypatch.setattr(hardware, "detect_system", detect)
    apple = b"Darwin\narm64\n8589934592\n16384 131072\n"
    launch = AsyncMock(side_effect=[
        FileNotFoundError(), FileNotFoundError(),
        SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(apple, b""))),
    ])
    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", launch)
    response = await gpu_client.get("/api/cookbook/gpus")
    detect.assert_called_once_with(fresh=True)
    assert launch.await_count == (2 if hwfit else 3)
    source = "apple-metal" if hwfit else "apple-vm-stat"
    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "backend": "metal", "source": source, "fallback_from": "nvidia-smi",
        "nvidia_error": "nvidia-smi execution unavailable",
        "gpus": [{
            "index": 0, "name": "Apple Silicon GPU" if hwfit else "Apple Silicon unified memory",
            "uuid": "apple-metal-0", "free_mb": 2048, "total_mb": 8192, "used_mb": 6144,
            "util_pct": 0, "busy": hwfit, "processes": [], "backend": "metal", "source": source,
            "unified_memory": True,
        }],
    }


async def test_remote_amd_preserves_backend_and_diagnostic(gpu_client, monkeypatch):
    ssh = AsyncMock(side_effect=[
        (1, b"", b"x" * 210), (0, b"", b""), (0, b"Linux\n", b""),
        (0, b"card0\n", b""), (0, b"vulkan\n", b""), (0, b"0x1002\n", b""),
        (0, b"104857600", b""), (0, b"0", b""), (0, b"0", b""),
        (0, b"15728640", b""), (0, b"Card\n", b""), (0, b"0", b""), (0, b"", b""),
    ])
    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", ssh)
    response = await gpu_client.get("/api/cookbook/gpus", params={"host": "box"})
    assert response.status_code == 200
    assert response.json() == {
        "ok": True, "backend": "vulkan", "source": "amd-sysfs",
        "fallback_from": "nvidia-smi", "nvidia_error": "x" * 200,
        "gpus": [{
            "index": 0, "name": "Card", "uuid": "card0", "free_mb": 85, "total_mb": 100,
            "used_mb": 15, "gtt_used_mb": 0, "util_pct": 0, "busy": False, "processes": [],
            "backend": "vulkan", "source": "amd-sysfs", "unified_memory": False,
        }],
    }


async def test_unexpected_nvidia_failure_is_sanitized(gpu_client, monkeypatch):
    monkeypatch.setattr(cookbook_routes, "IS_WINDOWS", True)
    launch = AsyncMock(side_effect=RuntimeError("private diagnostic"))
    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", launch)
    response = await gpu_client.get("/api/cookbook/gpus")
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": "GPU probe failed (RuntimeError)", "gpus": []}
    assert launch.await_count == 2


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


async def test_amd_memory_sources_and_device_holders():
    # Each device exposes different pools. Only the first card gets the shared holders.
    memory_mb = {
        "card0": {"vram_total": 100, "vis_vram_total": 10, "vram_used": 5, "gtt_used": 2},
        "card1": {"vram_total": 100, "vis_vram_total": 100, "vis_vram_used": 15},
        "card2": {"gtt_total": 80, "gtt_used": 90},
    }

    async def run_shell(command, *, timeout):
        if command.startswith("ls -1"):
            return "card0 card0-DP-1 card1 card2 renderD128", None
        if command.startswith("command -v rocminfo"):
            return "unknown\n", None
        if command.startswith("cat "):
            assert timeout == 4
            card, _, attribute = command.split()[1].rsplit("/", 3)[1:]
            if attribute == "vendor":
                return "0x1002\n", None
            if attribute == "product_name":
                return f"AMD {card}\n", None
            size = memory_mb[card].get(attribute.removeprefix("mem_info_"))
            return (str(size * 1024 * 1024), None) if size is not None else (None, "missing")
        if "lsof -w" in command:
            return "7\n7\n8\n", None
        if command.startswith("ps -p 7 "):
            return "worker\n", None
        if command.startswith("ps -p 8 "):
            return None, "exited"
        pytest.fail(f"Unexpected shell command: {command}")

    cards = await _probe_amd_sysfs(run_shell)
    assert [card["uuid"] for card in cards] == ["card0", "card1", "card2"]
    assert all(card["backend"] == "rocm" for card in cards)
    assert [
        (card["total_mb"], card["used_mb"], card["free_mb"], card["gtt_used_mb"], card["unified_memory"])
        for card in cards
    ] == [
        (100, 5, 95, 2, False),
        (100, 15, 85, 0, True),
        (80, 80, 0, 90, True),
    ]
    assert [card["busy"] for card in cards] == [True, False, True]
    assert cards[0]["processes"] == [
        {"pid": 7, "name": "worker", "used_mb": 0},
        {"pid": 8, "name": "process", "used_mb": 0},
    ]
    assert cards[1]["processes"] == cards[2]["processes"] == []


@pytest.mark.parametrize("output", [
    "Darwin\nx86_64\n8589934592\n16384 1",
    "Darwin\narm64\n0\n16384 1",
    "Darwin\narm64\n8589934592\ninvalid",
])
async def test_apple_shell_declines_unsupported_or_invalid_memory(output):
    run_shell = AsyncMock(return_value=(output, None))
    assert await _probe_apple_unified_memory(run_shell) is None
