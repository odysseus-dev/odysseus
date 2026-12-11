"""Exercise the actual Cookbook runner and MLX host middleware contract."""
import importlib.util
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from routes import cookbook_routes
from routes.cookbook_helpers import ServeRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["", " --allowed-host alias.local"])
async def test_remote_mlx_image_runner_trusts_registered_host(monkeypatch, tmp_path, extra):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    copied = []

    async def scp(local_file, *args, **kwargs):
        copied.append(local_file.read_text(encoding="utf-8"))
        return 1, b"", b"fixture: copy intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    request = Request({
        "type": "http", "method": "POST", "scheme": "http",
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 7000),
        "path": "/api/model/serve", "headers": [], "state": {},
        "app": SimpleNamespace(state=SimpleNamespace(
            auth_manager=SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin")
        )),
    })
    request.state.current_user = "admin"
    await endpoint(request, ServeRequest(
        repo_id="mlx-community/flux-schnell",
        cmd="python3 scripts/mlx_image_server.py --model mlx-community/flux-schnell --host 0.0.0.0 --port 8100" + extra,
        remote_host="alice@mac-box.local", platform="macos",
    ))
    assert len(copied) == 1
    line = next(line for line in copied[0].splitlines()
                if line.startswith("python3 scripts/mlx_image_server.py "))
    argv = shlex.split(line)
    spec = importlib.util.spec_from_file_location(
        "mlx_host_contract", Path(__file__).resolve().parents[1] / "scripts/mlx_image_server.py"
    )
    sidecar = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sidecar)
    monkeypatch.setattr(sys, "argv", argv[1:])
    monkeypatch.setattr(sidecar.uvicorn, "run", lambda *args, **kwargs: None)
    sidecar.main()
    client = TestClient(sidecar.app)
    assert sidecar._args.host == "0.0.0.0"
    assert client.get("/v1/models", headers={"Host": "mac-box.local:8100"}).status_code == 200
    assert client.get("/v1/models", headers={"Host": "localhost:8100"}).status_code == 200
    assert client.get("/v1/models", headers={"Host": "unexpected.local:8100"}).status_code == 400
    if extra:
        assert client.get("/v1/models", headers={"Host": "alias.local:8100"}).status_code == 200
