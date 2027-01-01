import os
import subprocess
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from fastapi import HTTPException
from starlette.requests import Request

import routes.cookbook_routes as cookbook_routes
from routes.cookbook_helpers import ServeRequest, _validate_serve_cmd
from src.host_docker_access import HOST_DOCKER_ACCESS_HINT
from tests.helpers.unix_sockets import bound_unix_socket


@pytest.fixture(autouse=True)
def authenticated_admin_mode(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")


def _model_serve_endpoint():
    router = cookbook_routes.setup_cookbook_routes()
    for route in router.routes:
        if route.path == "/api/model/serve" and "POST" in route.methods:
            return route.endpoint
    raise AssertionError("POST /api/model/serve route not found")


def _admin_request() -> Request:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/model/serve",
            "headers": [],
            "state": {},
            "app": SimpleNamespace(state=SimpleNamespace(auth_manager=SimpleNamespace(
                is_configured=True, is_admin=lambda user: user == "admin"))),
        }
    )
    request.state.current_user = "admin"
    return request


@pytest.mark.asyncio
async def test_container_cli_only_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")

    available = await cookbook_routes._binary_available(
        "docker",
        None,
        None,
        in_container=True,
        environ={},
        socket_path=str(tmp_path / "missing.sock"),
    )

    assert available is False
    message = cookbook_routes._missing_binary_message(
        "docker",
        "local server",
        local_host_docker_blocked=True,
    )
    assert message == HOST_DOCKER_ACCESS_HINT
    assert "docker/host-docker.yml" in message


@pytest.mark.asyncio
async def test_container_opt_in_with_unix_socket_is_allowed(monkeypatch):
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")

    # Not tmp_path: binding under $TMPDIR overruns sun_path on macOS.
    with bound_unix_socket() as socket_path:
        available = await cookbook_routes._binary_available(
            "docker",
            None,
            None,
            in_container=True,
            environ={"ODYSSEUS_ENABLE_HOST_DOCKER": "true"},
            socket_path=socket_path,
        )

    assert available is True


@pytest.mark.asyncio
async def test_native_local_docker_still_uses_cli_presence(monkeypatch, tmp_path):
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")

    available = await cookbook_routes._binary_available(
        "docker",
        None,
        None,
        in_container=False,
        environ={},
        socket_path=str(tmp_path / "missing.sock"),
    )

    assert available is True


@pytest.mark.asyncio
async def test_remote_docker_still_uses_ssh_probe(monkeypatch):
    remote_probe = AsyncMock(return_value=True)
    monkeypatch.setattr(cookbook_routes, "_remote_binary_available", remote_probe)
    monkeypatch.setattr(
        cookbook_routes.shutil,
        "which",
        lambda binary: pytest.fail("remote checks must not inspect the local CLI"),
    )

    available = await cookbook_routes._binary_available(
        "docker",
        "gpu-server",
        "2222",
        windows=True,
        in_container=True,
        environ={},
        socket_path="/missing/docker.sock",
    )

    assert available is True
    remote_probe.assert_awaited_once_with(
        "gpu-server",
        "2222",
        "docker",
        windows=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd",
    [
        "docker exec ollama-test ollama-import example/model model 8192 model.gguf",
        "docker exec ollama-rocm ollama show llama3",
    ],
)
async def test_local_container_serve_returns_host_docker_opt_in_hint(
    monkeypatch,
    tmp_path,
    cmd,
):
    async def binary_available(binary, remote, ssh_port, **kwargs):
        assert remote is None
        if binary == "tmux":
            return True
        assert cookbook_routes.shutil.which(binary) == "/usr/bin/docker"
        return False

    monkeypatch.setattr(cookbook_routes, "_binary_available", binary_available)
    monkeypatch.setattr(cookbook_routes, "running_in_container", lambda: True)
    monkeypatch.setattr(
        cookbook_routes,
        "host_docker_access_enabled",
        lambda: False,
    )
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(
        cookbook_routes,
        "load_stored_hf_token",
        lambda **kwargs: "",
    )

    response = await _model_serve_endpoint()(
        _admin_request(),
        ServeRequest(
            repo_id="example/model",
            cmd=cmd,
        ),
    )

    assert response["ok"] is False
    assert response["error"] == HOST_DOCKER_ACCESS_HINT
    assert "cmd binary 'docker' is not allowed" not in response["error"]
    assert "docker/host-docker.yml" in response["error"]


@pytest.mark.asyncio
async def test_local_container_serve_allows_generated_docker_exec_when_enabled(
    monkeypatch,
    tmp_path,
):
    checked_binaries = []
    launched_commands = []

    async def binary_available(binary, remote, ssh_port, **kwargs):
        checked_binaries.append(binary)
        if binary == "docker":
            assert cookbook_routes.running_in_container() is True
            assert cookbook_routes.host_docker_access_enabled() is True
        return True

    async def launch(session_id, script_path, **kwargs):
        launched_commands.append((session_id, str(script_path)))
        return 1, b"", b"mock launch stopped"

    monkeypatch.setattr(cookbook_routes, "_binary_available", binary_available)
    monkeypatch.setattr(cookbook_routes, "running_in_container", lambda: True)
    monkeypatch.setattr(
        cookbook_routes,
        "host_docker_access_enabled",
        lambda: True,
    )
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(
        cookbook_routes,
        "load_stored_hf_token",
        lambda **kwargs: "",
    )
    monkeypatch.setattr(
        cookbook_routes,
        "run_local_tmux_launch_async",
        launch,
    )

    response = await _model_serve_endpoint()(
        _admin_request(),
        ServeRequest(
            repo_id="llama3",
            cmd="docker exec ollama-rocm ollama show llama3",
        ),
    )

    assert checked_binaries == ["tmux", "docker"]
    assert launched_commands
    assert response["error"] == "mock launch stopped"
    runner = next(tmp_path.glob("serve-*_run.sh")).read_text(encoding="utf-8")
    assert "docker exec ollama-rocm ollama show llama3" in runner


@pytest.mark.parametrize(
    "cmd",
    [
        "docker run --rm alpine",
        "docker exec random-container ollama show llama3",
        "docker compose up",
        "docker exec ollama-rocm ollama rm llama3",
        "docker exec ollama-test ollama rm llama3",
        "docker exec ollama-rocm ollama pull llama3",
        "docker exec ollama-test ollama show llama3",
        "docker exec ollama-test sh -c 'ollama show llama3'",
        "docker exec ollama-test ollama show llama3; id",
        "docker exec ollama-rocm ollama show llama3 extra",
        "docker exec ollama-rocm ollama show llama3?",
        "docker exec ollama-test ollama-import org/model model many model.gguf",
        "docker exec ollama-test ollama-import org/model model 8192 path/model.gguf",
        "docker exec ollama-rocm ollama show $(id)",
        "docker exec ollama-rocm ollama show llama3 | cat",
    ],
)
def test_arbitrary_docker_commands_stay_blocked(cmd):
    assert cookbook_routes._is_generated_ollama_docker_exec_cmd(cmd) is False

    with pytest.raises(HTTPException) as exc:
        _validate_serve_cmd(cmd)

    assert exc.value.status_code == 400


def test_generated_ollama_import_shape_is_narrowly_allowed():
    assert cookbook_routes._is_generated_ollama_docker_exec_cmd(
        "docker exec ollama-test ollama-import org/model model 8192 model.gguf"
    )
    assert cookbook_routes._is_generated_ollama_docker_exec_cmd(
        "docker exec ollama-test ollama-import org/model model 8192"
    )
    assert not cookbook_routes._is_generated_ollama_docker_exec_cmd(
        "docker exec ollama-rocm ollama-import org/model model 8192 model.gguf"
    )


def test_generated_ollama_show_shape_is_narrowly_allowed():
    assert cookbook_routes._is_generated_ollama_docker_exec_cmd(
        "docker exec ollama-rocm ollama show llama3:latest"
    )


def test_local_ollama_docker_access_blocked_in_container_cli_only(monkeypatch, tmp_path):
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")

    assert cookbook_routes._local_ollama_docker_access_blocked(
        in_container=True,
        environ={},
        socket_path=str(tmp_path / "missing.sock"),
    ) is True


def test_local_ollama_docker_access_not_blocked_for_native_cli(monkeypatch, tmp_path):
    monkeypatch.setattr(cookbook_routes.shutil, "which", lambda binary: "/usr/bin/docker")

    assert cookbook_routes._local_ollama_docker_access_blocked(
        in_container=False,
        environ={},
        socket_path=str(tmp_path / "missing.sock"),
    ) is False


def test_local_ollama_download_probe_omits_docker_commands_when_blocked():
    lines = []

    cookbook_routes._append_local_ollama_download_command_lines(
        lines,
        "ollama pull llama3:latest",
        docker_fallback_available=False,
        docker_fallback_blocked=True,
    )

    rendered = "\n".join(lines)

    assert "command -v docker" not in rendered
    assert "docker ps" not in rendered
    assert "docker exec" not in rendered
    assert "ODYSSEUS_OLLAMA_PULL_CMD" in rendered
    assert "docker/host-docker.yml" in rendered
    assert "exit 127" in rendered


def test_local_ollama_download_probe_keeps_docker_fallback_when_allowed():
    lines = []

    cookbook_routes._append_local_ollama_download_command_lines(
        lines,
        "ollama pull llama3:latest",
        docker_fallback_available=True,
        docker_fallback_blocked=False,
    )

    rendered = "\n".join(lines)

    assert "docker ps" in rendered
    assert "docker exec ${ODYSSEUS_OLLAMA_CONTAINER}" in rendered
    assert "ODYSSEUS_OLLAMA_PULL_CMD" in rendered


@pytest.mark.parametrize("containerized", [True, False])
def test_cookbook_state_says_whether_odysseus_runs_in_a_container(tmp_path, monkeypatch, containerized):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(cookbook_routes, "running_in_container", lambda: containerized)
    router = cookbook_routes.setup_cookbook_routes()
    get_state = next(
        route.endpoint for route in router.routes
        if route.path == "/api/cookbook/state" and "GET" in route.methods
    )
    state = asyncio.run(get_state(SimpleNamespace()))
    assert state["env"]["hostContainer"] is containerized


def test_docker_note_shows_only_in_a_container_without_a_server():
    js = Path(__file__).resolve().parents[1] / "static" / "js"
    cookbook = (js / "cookbook.js").read_text(encoding="utf-8")
    running = (js / "cookbookRunning.js").read_text(encoding="utf-8")
    assert "if (!_envState.hostContainer || _hasRemoteServer()) return '';" in cookbook
    assert "delete env.hostContainer;" in running


def _this_computer_endpoints(tmp_path, monkeypatch, *, container="0123456789ab", ssh_code=0):
    monkeypatch.setattr(cookbook_routes, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(cookbook_routes, "running_in_container", lambda: bool(container))
    monkeypatch.setattr(cookbook_routes, "container_id", lambda: container)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        cookbook_routes, "run_ssh_command_async",
        AsyncMock(return_value=(ssh_code, b"ok" if ssh_code == 0 else b"", b"" if ssh_code == 0 else b"refused")),
    )
    router = cookbook_routes.setup_cookbook_routes()
    return {
        method: route.endpoint for route in router.routes
        if route.path == "/api/cookbook/this-computer" for method in route.methods
    }


def test_this_computer_waits_then_connects_with_the_name_the_script_reports(tmp_path, monkeypatch):
    calls = _this_computer_endpoints(tmp_path, monkeypatch)
    assert asyncio.run(calls["GET"](SimpleNamespace())) == {"status": "waiting"}
    for reported, platform in (("sam\n", ""), ("sam windows\r\n", "windows")):
        (tmp_path / "cookbook_this_computer").write_text(reported, encoding="utf-8")
        assert asyncio.run(calls["GET"](SimpleNamespace())) == {
            "status": "connected", "host": "sam@host.docker.internal", "platform": platform,
        }


def test_this_computer_reports_a_blocked_connection(tmp_path, monkeypatch):
    calls = _this_computer_endpoints(tmp_path, monkeypatch, ssh_code=255)
    (tmp_path / "cookbook_this_computer").write_text("sam\n", encoding="utf-8")
    assert asyncio.run(calls["GET"](SimpleNamespace()))["status"] == "failed"


def test_this_computer_rejects_a_name_that_is_not_a_plain_user(tmp_path, monkeypatch):
    calls = _this_computer_endpoints(tmp_path, monkeypatch)
    (tmp_path / "cookbook_this_computer").write_text("-oProxyCommand=x\n", encoding="utf-8")
    with pytest.raises(HTTPException):
        asyncio.run(calls["GET"](SimpleNamespace()))


def test_this_computer_offers_no_command_outside_a_container(tmp_path, monkeypatch):
    calls = _this_computer_endpoints(tmp_path, monkeypatch, container="")
    assert asyncio.run(calls["POST"](SimpleNamespace()))["ok"] is False


def test_container_id_comes_from_the_mount_table(tmp_path):
    from src.host_docker_access import container_id

    table = tmp_path / "mountinfo"
    table.write_text(f"1 2 8:1 /var/lib/docker/containers/{'ab12' * 16}/hostname /etc/hostname rw\n", encoding="utf-8")
    assert container_id(str(table)) == "ab12ab12ab12"
    assert container_id(str(tmp_path / "missing")) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [0, 127, 255])
async def test_failed_ssh_login_is_not_reported_as_a_missing_binary(monkeypatch, code):
    proc = AsyncMock(returncode=code)
    proc.communicate.return_value = (b"", b"user@gpu-server: Permission denied (publickey).\n")
    monkeypatch.setattr(cookbook_routes.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    check = cookbook_routes._remote_binary_available("user@gpu-server", None, "tmux")
    if code != 255:
        assert await check is (code == 0)
        return
    with pytest.raises(cookbook_routes.HTTPException) as failure:
        await check
    assert "Couldn't connect to user@gpu-server over SSH" in failure.value.detail
    assert "Permission denied" in failure.value.detail


@pytest.mark.skipif(os.name == "nt", reason="runs a POSIX shell command")
@pytest.mark.parametrize("running_in, expected", [("rootless", "connected odysseus abc123 in rootless"), ("nowhere", "Could not find Odysseus")])
def test_connect_command_finds_the_docker_context_running_odysseus(tmp_path, running_in, expected):
    for name, body in {
        "docker": 'if [ "$1" = context ]; then echo default; echo rootless; exit; fi\n'
                  f'[ "$DOCKER_CONTEXT" = {running_in} ] || {{ echo "Cannot connect to the Docker daemon" >&2; exit 1; }}\n'
                  "echo 'echo connected $0 $1 in $DOCKER_CONTEXT'\n",
        "sudo": "exit 1\n",
    }.items():
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        tool.chmod(0o755)

    result = subprocess.run(
        ["sh", "-c", cookbook_routes.docker_host_command("abc123", "connect-this-computer")],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True, text=True, timeout=20,
    )
    assert expected in result.stdout
