import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from routes.live_browser import live_browser_routes as routes
from src import live_browser as panel


@pytest.fixture
def child_env(monkeypatch, tmp_path):
    for name in ("OPENAI_API_KEY", "ODYSSEUS_ADMIN_PASSWORD", "AGENT_BROWSER_UNRELATED"):
        monkeypatch.setenv(name, "synthetic-only")
    monkeypatch.setenv("PULSE_SERVER", "unix:mock")
    monkeypatch.setenv("AGENT_BROWSER_EXECUTABLE_PATH", "mock-chromium")
    monkeypatch.setattr(panel, "PROFILE_DIR", tmp_path / "profile")

    def check(env):
        assert env is not None
        assert "synthetic-only" not in env.values()
        assert env["PULSE_SERVER"] == "unix:mock"

    return check


async def test_browser_launch_environment(monkeypatch, child_env):
    process = SimpleNamespace(wait=AsyncMock(), returncode=0)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(panel, "_binary", lambda: "agent-browser")
    browser = panel.LiveBrowser()
    await browser._run("open", "about:blank")
    env = spawn.await_args.kwargs.get("env")
    child_env(env)
    assert env["AGENT_BROWSER_EXECUTABLE_PATH"] == "mock-chromium"
    assert env["AGENT_BROWSER_SESSION"] == panel.SESSION_NAME
    assert env["AGENT_BROWSER_PROFILE"] == str(panel.PROFILE_DIR)
    assert env["AGENT_BROWSER_PROXY"] == panel.CLOSED_PROXY
    assert env["PULSE_SINK"] == panel.AUDIO_SINK


async def test_audio_capture_environment(monkeypatch, child_env):
    process = SimpleNamespace(stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"audio", b""])),
                              terminate=lambda: None, wait=AsyncMock())
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(routes.shutil, "which", lambda name: name)
    monkeypatch.setattr(routes.live_browser, "status", AsyncMock(return_value={"running": True}))
    monkeypatch.setattr(routes, "require_admin", lambda request: None)
    request = Request({"type": "http", "query_string": b"fmt=pcm", "headers": []})
    monkeypatch.setattr(request, "is_disconnected", AsyncMock(return_value=False))
    endpoint = next(route.endpoint for route in routes.setup_live_browser_routes().routes
                    if route.path == "/api/live-browser/audio")
    response = await endpoint(request)
    assert [chunk async for chunk in response.body_iterator] == [b"audio"]
    assert spawn.await_args.args[0] == "ffmpeg"
    env = spawn.await_args.kwargs.get("env")
    child_env(env)
    assert "AGENT_BROWSER_EXECUTABLE_PATH" not in env


def test_audio_setup_environment(monkeypatch, child_env):
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs.get("env"))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(panel.shutil, "which", lambda name: name)
    monkeypatch.setattr(panel.subprocess, "run", run)
    panel._ensure_audio_sink()
    assert len(calls) == 2
    for env in calls:
        child_env(env)
        assert "AGENT_BROWSER_EXECUTABLE_PATH" not in env
