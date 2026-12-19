"""Verify Windows Cookbook paths at the actual remote runner boundary."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from routes import cookbook_routes
from routes.cookbook_helpers import ServeRequest


@pytest.fixture
def windows_serve(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    copied = []

    async def scp(local_file, *args, **kwargs):
        copied.append(local_file.read_text(encoding="utf-8-sig"))
        return 1, b"", b"fixture: copy intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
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

    async def serve(cmd):
        return await endpoint(request, ServeRequest(
            repo_id="example/model", cmd=cmd, remote_host="winbox", platform="windows",
        ))

    return serve, copied


@pytest.mark.asyncio
@pytest.mark.parametrize("arg", [
    r"C:\models\m.gguf",
    r"\\server\share\m.gguf",
    r'"\\server\share\my model.gguf"',
    r"--model=C:\models\m.gguf",
    r"C:relative\m.gguf",
    r"models\m.gguf",
    r'--model="\\server\share\m.gguf"',
    r'"C:\models\\nested\m.gguf"',
    r"'C:/models'\m.gguf",
])
async def test_ambiguous_windows_paths_refused_before_copy(windows_serve, arg):
    serve, copied = windows_serve
    cmd = f"llama-server {arg}" if arg.startswith("--") else f"llama-server --model {arg}"
    with pytest.raises(HTTPException) as exc:
        await serve(cmd)
    assert exc.value.status_code == 400
    assert "single-quote" in exc.value.detail
    assert copied == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("arg", "expected"), [
    (r"'C:\AI Models\m.gguf'", r"C:\AI Models\m.gguf"),
    (r"'\\server\share\my model.gguf'", r"\\server\share\my model.gguf"),
    (r"'C:relative\m.gguf'", r"C:relative\m.gguf"),
    (r"'models\m.gguf'", r"models\m.gguf"),
    (r"'C:\models\'", "C:\\models\\"),
    (r'"C:\AI Models\m.gguf"', r"C:\AI Models\m.gguf"),
    ("C:/models/m.gguf", "C:/models/m.gguf"),
    ("'C:/AI Models/m.gguf'", "C:/AI Models/m.gguf"),
])
async def test_quoted_windows_paths_keep_literal_backslashes(windows_serve, arg, expected):
    serve, copied = windows_serve
    await serve(f"llama-server --model {arg}")
    assert len(copied) == 1
    assert f"& 'llama-server' '--model' '{expected}'" in copied[0].splitlines()
