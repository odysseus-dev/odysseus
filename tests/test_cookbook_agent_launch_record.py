"""A model server that the agent starts is shown in the Cookbook, and its log can be read."""
import asyncio
import contextlib
import json

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import routes.cookbook.task_status as task_status
import services.cookbook.task_records as records
from routes.cookbook.task_status import Session, task_log
from src.tools import cookbook

CMD = "llama-server --model /m/a.gguf --port 9977"


def _answer(status, body):
    return httpx.Response(status, json=body, request=httpx.Request("GET", "http://app"))


def _serve_requests(monkeypatch, handle):
    """Answer the tools' own requests to the app, and list them."""
    seen = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            seen.append(("GET", url))
            return handle(url)

        async def post(self, url, **kwargs):
            seen.append(("POST", url))
            return handle(url)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    return seen


@pytest.mark.parametrize("before", [None, {"tasks": [{"sessionId": "serve-old"}], "presets": [{"name": "mine"}]}])
def test_a_started_task_is_added_to_the_saved_ones(tmp_path, before):
    path = tmp_path / "state.json"
    if before:
        path.write_text(json.dumps(before), encoding="utf-8")
    launch = {"repo_id": "org/model", "cmd": CMD, "remote_host": "gpu-box", "ssh_port": "2222",
              "platform": "linux", "hf_token": "secret"}
    assert records.record_started_task(launch, "serve-1", endpoint_id="local-1", state_file=path)
    assert records.record_started_task(launch, "serve-1", state_file=path, _scheduledByTask="night")
    state = json.loads(path.read_text(encoding="utf-8"))
    task = state["tasks"][-1]
    assert [t["sessionId"] for t in state["tasks"]] == (["serve-old"] if before else []) + ["serve-1"]
    assert state.get("presets") == (before or {}).get("presets")
    assert (task["name"], task["remoteHost"], task["sshPort"], task["_endpointId"], task["_scheduledByTask"]) == (
        "model", "gpu-box", "2222", "local-1", "night")
    assert "secret" not in path.read_text(encoding="utf-8")


def test_a_damaged_file_is_left_alone(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert records.record_started_task({"repo_id": "a/b"}, "serve-1", state_file=path) is False
    assert path.read_text(encoding="utf-8") == "{not json"


@pytest.mark.asyncio
async def test_the_agent_records_the_server_it_started(monkeypatch):
    seen = _serve_requests(monkeypatch, lambda url: _answer(200, {
        "ok": True, "session_id": "serve-1", "endpoint_id": "local-1"} if url.endswith("/api/model/serve") else {}))
    monkeypatch.setattr("src.agent_runtime.local_model_control.model_control_headers",
                        lambda *args, **kwargs: contextlib.nullcontext({}))
    saved = []
    monkeypatch.setattr(cookbook, "record_started_task", lambda *args, **kwargs: saved.append((args, kwargs)) or True)
    result = await cookbook.do_serve_model(json.dumps({"repo_id": "org/model", "cmd": CMD, "local": True}))
    assert result["exit_code"] == 0, result
    (launch, session_id), marks = saved[0]
    assert (launch["repo_id"], launch["cmd"], session_id, marks["endpoint_id"]) == ("org/model", CMD, "serve-1", "local-1")
    assert ("POST", f"{cookbook_base()}/api/cookbook/state") not in seen


def cookbook_base():
    from src.tool_implementations import _INTERNAL_BASE
    return _INTERNAL_BASE


def test_the_log_comes_from_the_host_of_the_saved_task(monkeypatch):
    asked = []
    monkeypatch.setattr(task_status, "probe_sessions", lambda tasks: asked.extend(tasks) or {
        "serve-1": Session("gone", "Traceback: no memory")})
    saved = [{"sessionId": "serve-1", "remoteHost": "gpu-box", "type": "serve"},
             {"sessionId": "serve-2", "remoteHost": "-oProxyCommand=x", "type": "serve"}]
    assert task_log(saved, "serve-1") == {"state": "gone", "host": "gpu-box", "output": "Traceback: no memory"}
    assert task_log(saved, "serve-2") is None and task_log(saved, "serve-3") is None
    assert [task.remote for task in asked] == ["gpu-box"]


@pytest.mark.asyncio
async def test_the_log_route_is_for_administrators(monkeypatch):
    import routes.cookbook_routes as routes

    app = FastAPI()
    app.include_router(routes.setup_cookbook_routes())

    def refuse(request):
        raise HTTPException(403, "Admin only")

    async def ask():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.get("/api/cookbook/tasks/serve-1/log")

    monkeypatch.setattr(routes, "task_log", lambda saved, session_id: None)
    monkeypatch.setattr(routes, "require_admin", refuse)
    assert (await ask()).status_code == 403
    monkeypatch.setattr(routes, "require_admin", lambda request: None)
    assert (await ask()).status_code == 404


@pytest.mark.parametrize("status, log, expected", [
    (200, {"state": "alive", "host": "local", "output": "a.gguf: 1%\na.gguf: 2%\na.gguf: 11%\nready"}, "a.gguf: 1%\na.gguf: 11%\nready"),
    (200, {"state": "alive", "host": "local", "output": ""}, "Nothing printed yet"),
    (200, {"state": "gone", "host": "local", "output": ""}, "left no output"),
    (200, {"state": "unknown", "host": "gpu-box", "output": ""}, "gpu-box did not answer"),
    (404, {"detail": "No such task in the Cookbook"}, "No such task"),
])
@pytest.mark.asyncio
async def test_the_agent_reads_a_log(monkeypatch, status, log, expected):
    _serve_requests(monkeypatch, lambda url: _answer(status, log))
    result = await cookbook.do_tail_serve_output(json.dumps({"session_id": "serve-1"}))
    assert expected in (result.get("output") or result.get("error"))
    assert result["exit_code"] == (0 if status == 200 else 1)


def test_overlapping_launches_and_delayed_adoption_preserve_display_state(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "state.json"
    first, resume, second = Event(), Event(), Event()
    read = records.read_optional_json

    def slow_read(*args, **kwargs):
        state = read(*args, **kwargs)
        if not first.is_set():
            first.set()
            assert resume.wait(5)
        return state

    def launch(session):
        if session == "b":
            second.set()
        return records.record_started_task({"repo_id": "org/model"}, session, state_file=path)

    monkeypatch.setattr(records, "read_optional_json", slow_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(launch, "a")
        assert first.wait(5)
        b = pool.submit(launch, "b")
        assert second.wait(5)
        resume.set()
        assert a.result() and b.result()
    records.mark_task_stopped("b", state_file=path)
    assert records.adopt_display_tasks(path, [{"sessionId": "c"}, {"sessionId": "a"}]) == {"c": "added", "a": "tracked"}
    tasks = json.loads(path.read_text())["tasks"]
    assert [task["sessionId"] for task in tasks] == ["a", "b", "c"]
    assert tasks[1]["status"] == "stopped"


async def test_adopting_a_session_reports_what_the_list_holds_afterwards(tmp_path, monkeypatch):
    import routes.codex_routes as codex

    path = tmp_path / "cookbook_state.json"
    path.write_text(json.dumps({"tasks": [{"sessionId": "here"}], "removedTasks": {"gone": 1}}))

    class SessionExists:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def start(*args, **kwargs):
        return SessionExists()

    monkeypatch.setattr(codex, "COOKBOOK_STATE_FILE", path)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(codex, "_require_cookbook_scope", lambda *args: None)
    adopt = next(route.endpoint for route in codex.setup_codex_routes().routes
                 if route.path == "/api/codex/cookbook/adopt")

    def tracked():
        return [task["sessionId"] for task in json.loads(path.read_text())["tasks"]]

    assert "already_tracked" not in await adopt(None, {"tmux_session": "new", "model": "org/m"})
    assert (await adopt(None, {"tmux_session": "here", "model": "org/m"}))["already_tracked"]
    with pytest.raises(HTTPException) as removed:
        await adopt(None, {"tmux_session": "gone", "model": "org/m"})
    assert removed.value.status_code == 409 and "not tracked" in removed.value.detail
    assert tracked() == ["here", "new"]
