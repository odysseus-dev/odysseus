import asyncio
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

import routes.cookbook_routes as cookbook_routes
from routes.cookbook_helpers import ModelDownloadRequest

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="runs the bash download script")

FAKE_PYTHON = """#!/bin/sh
case "$*" in
  *"-m site --user-base"*) echo "$HOME/userbase" ;;
  *"-m pip install"*huggingface_hub*)
    [ "$PIP_WORKS" = 1 ] || { echo "no network" >&2; exit 1; }
    mkdir -p "$HOME/userbase/bin"
    printf '#!/bin/sh\\necho try >> "$HOME/tries"; exit %s\\n' "$HF_EXIT" > "$HOME/userbase/bin/hf"
    chmod +x "$HOME/userbase/bin/hf" ;;
  *huggingface.co/api/models*) exit "$REFUSED_EXIT" ;;
esac
"""


def _script(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    copied = []

    async def scp(local_file, *args, **kwargs):
        copied.append(local_file.read_text(encoding="utf-8"))
        return 1, b"", b"fixture: copy intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/download" and "POST" in route.methods
    )
    request = Request({
        "type": "http", "method": "POST", "scheme": "http", "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 7000),
        "path": "/api/model/download", "headers": [], "state": {},
        "app": SimpleNamespace(state=SimpleNamespace(
            auth_manager=SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin"))),
    })
    request.state.current_user = "admin"
    asyncio.run(endpoint(request, ModelDownloadRequest(repo_id="org/model", remote_host="alice@mac-box.local", platform="macos")))
    return copied[0]


@pytest.mark.parametrize("env, expected, tries", [
    ({"PIP_WORKS": "1", "HF_EXIT": "0", "REFUSED_EXIT": "1"}, "DOWNLOAD_OK", 1),
    ({"PIP_WORKS": "1", "HF_EXIT": "1", "REFUSED_EXIT": "0"}, "Hugging Face refused access to org/model.", 1),
    ({"PIP_WORKS": "0", "HF_EXIT": "0", "REFUSED_EXIT": "1"}, "ERROR: HF CLI not found", 0),
])
def test_first_download_on_a_computer_without_the_hf_tool(monkeypatch, tmp_path, env, expected, tries):
    script = _script(monkeypatch, tmp_path)
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    python = home / "bin" / "python3"
    python.write_text(FAKE_PYTHON, encoding="utf-8")
    python.chmod(0o755)

    result = subprocess.run(
        ["bash"], input=script, cwd=home, capture_output=True, text=True, timeout=30,
        env={"HOME": str(home), "PATH": f"{home}/bin:/usr/bin:/bin", "SHELL": shutil.which("true"), **env},
    )

    assert expected in result.stdout, result.stdout + result.stderr
    assert ("DOWNLOAD_FAILED" in result.stdout) is (expected != "DOWNLOAD_OK")
    assert "retrying" not in result.stdout
    log = home / "tries"
    assert (len(log.read_text().splitlines()) if log.exists() else 0) == tries


def test_a_download_started_here_is_not_adopted_as_an_orphan():
    source = open(cookbook_routes.__file__, encoding="utf-8").read()
    sweep = source[source.index("def _sync_sweep_orphans"):]
    assert sweep.index("_launched_at.get(sid") < sweep.index('"_adoptedExternally": True')
    assert source.count("_launched_at[session_id] = time.monotonic()") == 2
