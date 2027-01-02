"""The download script for a Windows server must be valid PowerShell."""
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from routes import cookbook_routes
from routes.cookbook_helpers import ModelDownloadRequest


async def download_script(monkeypatch, tmp_path, **fields):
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
        if route.path == "/api/model/download" and "POST" in route.methods
    )
    request = Request({
        "type": "http", "method": "POST", "scheme": "http",
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 7000),
        "path": "/api/model/download", "headers": [], "state": {},
        "app": SimpleNamespace(state=SimpleNamespace(
            auth_manager=SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin")
        )),
    })
    request.state.current_user = "admin"
    await endpoint(request, ModelDownloadRequest(remote_host="winbox", platform="windows", **fields))
    assert len(copied) == 1
    return copied[0]


@pytest.mark.asyncio
async def test_script_blocks_use_single_braces(monkeypatch, tmp_path):
    script = await download_script(
        monkeypatch, tmp_path, repo_id="example/model", exclude="*Q4_K_M.gguf", disable_hf_transfer=True,
    )
    # PowerShell prints a doubled block as text and never runs it.
    assert "{{" not in script and "}}" not in script
    assert script.count("{") == script.count("}")
    assert "$null | hf download example/model --exclude '*Q4_K_M.gguf' --max-workers 4" in script
    assert "snapshot_download('example/model', ignore_patterns='*Q4_K_M.gguf', max_workers=4)" in script


@pytest.mark.asyncio
async def test_a_pc_without_python_is_told_how_to_fix_it(monkeypatch, tmp_path):
    script = await download_script(monkeypatch, tmp_path, repo_id="example/model")
    assert "https://www.python.org/downloads/" in script
