"""Servers that the app started can be stopped by the agent or by a schedule, and only those."""
import asyncio
import json
import subprocess
import sys

import pytest

import services.cookbook.task_records as records
from src import cookbook_serve_lifecycle as lifecycle

from tests.test_cookbook_endpoint_registration import (
    endpoint_db,
    endpoint_http_api,
    _endpoint,
    _launch_llm,
)

SERVER = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True); print('up', flush=True); time.sleep(60)"


@pytest.fixture
def stops(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "COOKBOOK_STARTED_FILE", str(tmp_path / "started.json"))
    monkeypatch.setattr(lifecycle, "GRACE_S", 2)
    marked = []
    monkeypatch.setattr(lifecycle, "mark_task_stopped", marked.append)
    return marked


@pytest.fixture
def server():
    """A server with a worker in a process group of its own, as vLLM starts them."""
    process = subprocess.Popen([sys.executable, "-c", SERVER], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == "up\n"
    yield process
    process.kill()
    process.wait()


def _due():
    lifecycle._save({name: {**note, "at": 0} for name, note in lifecycle._load().items()})


@pytest.mark.asyncio
async def test_the_server_and_its_workers_end_when_the_window_ends(stops, server, monkeypatch):
    from src import process_ownership

    family = process_ownership.descendants([server.pid])
    assert len(family) == 2
    monkeypatch.setattr(lifecycle, "_local_pid", lambda session_id: server.pid)
    await lifecycle.note_started("serve-1")
    assert lifecycle.schedule_stop("serve-1", 30)
    await lifecycle._tick()
    assert server.poll() is None and stops == []

    _due()
    await lifecycle._tick()
    server.wait(timeout=5)
    assert not [pid for pid in family if process_ownership.start_token(pid)]
    assert stops == ["serve-1"] and lifecycle._load() == {}


@pytest.mark.asyncio
async def test_a_process_that_took_over_the_number_is_left_alone(stops, server, monkeypatch):
    monkeypatch.setattr(lifecycle, "_local_pid", lambda session_id: server.pid)
    await lifecycle.note_started("serve-1")
    lifecycle._save({"serve-1": {**lifecycle._load()["serve-1"], "at": 0, "start_token": "boot:somebody-else"}})
    await lifecycle._tick()
    assert server.poll() is None
    assert stops == ["serve-1"]  # the server that was started is over


@pytest.mark.asyncio
async def test_a_server_that_cannot_be_identified_gets_no_stop(stops, monkeypatch):
    monkeypatch.setattr(lifecycle, "_local_pid", lambda session_id: None)
    await lifecycle.note_started("serve-1")
    assert lifecycle.schedule_stop("serve-1", 30) is False
    assert await lifecycle.stop_started("serve-1") is None
    assert lifecycle._load() == {}


@pytest.mark.asyncio
async def test_the_agent_stops_a_server_that_the_app_started(stops, server, monkeypatch):
    from src.tools.cookbook import do_stop_served_model

    monkeypatch.setattr(lifecycle, "_local_pid", lambda session_id: server.pid)
    await lifecycle.note_started("serve-1")
    unknown = await do_stop_served_model('{"session_id": "serve-2"}')
    assert unknown["failure_kind"] == "resource_identity_denied" and "under Active" in unknown["error"]
    assert server.poll() is None

    assert (await do_stop_served_model('{"session_id": "serve-1"}'))["exit_code"] == 0
    server.wait(timeout=5)
    assert stops == ["serve-1"] and lifecycle._load() == {}


@pytest.mark.asyncio
async def test_a_server_that_goes_on_is_reported_and_kept(stops, monkeypatch):
    from src.tools.cookbook import do_stop_served_model

    async def ssh(*args, **options):
        return 255, b"", b"No route to host"

    monkeypatch.setattr("routes.cookbook_helpers.run_ssh_command_async", ssh)
    await lifecycle.note_started("serve-1", host="me@gpu-box")
    assert "did not stop" in (await do_stop_served_model('{"session_id": "serve-1"}'))["error"]
    assert stops == [] and "serve-1" in lifecycle._load()


@pytest.mark.asyncio
async def test_notes_of_ended_processes_are_forgotten(stops, server, monkeypatch):
    monkeypatch.setattr(lifecycle, "_local_pid", lambda session_id: server.pid)
    await lifecycle.note_started("serve-1")
    await lifecycle.note_started("serve-2", host="me@gpu-box")
    await lifecycle.note_started("serve-3", host="me@gpu-box")
    lifecycle._save({**lifecycle._load(), "serve-3": {**lifecycle._load()["serve-3"], "started": 0}})
    await lifecycle._tick()
    assert set(lifecycle._load()) == {"serve-1", "serve-2"}
    server.kill()
    server.wait()
    await lifecycle._tick()
    assert set(lifecycle._load()) == {"serve-2"} and stops == []


@pytest.mark.parametrize("answer,over", [((0, b"", b""), True), ((1, b"", b"can't find session: serve-1"), True),
                                         ((255, b"", b"ssh: connect to host gpu-box port 22: No route to host"), False),
                                         (asyncio.TimeoutError(), False)])
@pytest.mark.asyncio
async def test_a_server_on_another_host_is_asked_again_until_it_is_over(stops, monkeypatch, answer, over):
    asked = []

    async def ssh(host, port, command, **options):
        asked.append((host, port, command))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("routes.cookbook_helpers.run_ssh_command_async", ssh)
    await lifecycle.note_started("serve-1", host="me@gpu-box", ssh_port="2222", platform="linux")
    _due()
    await lifecycle._tick()
    assert asked[0][:2] == ("me@gpu-box", "2222") and "kill-session -t serve-1" in asked[0][2]
    assert (lifecycle._load() == {}, stops == ["serve-1"]) == (over, over)


def test_only_the_stopped_task_is_marked(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"tasks": [{"sessionId": "serve-1", "status": "running"},
                                          {"sessionId": "serve-2", "status": "running"}]}), encoding="utf-8")
    records.mark_task_stopped("serve-1", state_file=path)
    assert [task["status"] for task in json.loads(path.read_text(encoding="utf-8"))["tasks"]] == ["stopped", "running"]


@pytest.mark.asyncio
async def test_scheduled_stop_preserves_endpoint_reused_by_newer_serve(
    endpoint_db,
    endpoint_http_api,
):
    original = _launch_llm(
        "organization-a/Model-A",
        8001,
        serve_session_id="serve-old",
    )

    reused = _launch_llm(
        "organization-b/Model-B",
        8001,
        serve_session_id="serve-new",
    )

    assert original == reused

    await lifecycle._delete_endpoint(original, "serve-old")

    assert _endpoint(endpoint_db, reused) is not None

    await lifecycle._delete_endpoint(reused, "serve-new")

    assert _endpoint(endpoint_db, reused) is None


@pytest.mark.asyncio
async def test_scheduled_stop_preserves_legacy_endpoint_without_owner(
    endpoint_db,
    endpoint_http_api,
):
    endpoint_id = _launch_llm(
        "organization-a/Model-A",
        8002,
    )

    await lifecycle._delete_endpoint(endpoint_id, "serve-old")

    assert _endpoint(endpoint_db, endpoint_id) is not None


@pytest.mark.asyncio
async def test_scheduled_stop_cannot_delete_manual_endpoint(
    endpoint_db,
    endpoint_http_api,
):
    from core.database import ModelEndpoint

    with endpoint_db() as db:
        db.add(ModelEndpoint(
            id="manual-endpoint",
            name="Manual",
            base_url="http://localhost:9000/v1",
            cookbook_serve_session_id="serve-old",
        ))
        db.commit()

    await lifecycle._delete_endpoint("manual-endpoint", "serve-old")

    assert _endpoint(endpoint_db, "manual-endpoint") is not None


def _launch_image(repo_id, port, serve_session_id):
    from routes.cookbook.endpoint_registration import _auto_register_image_endpoint
    from routes.cookbook_helpers import ServeRequest

    endpoint_id = _auto_register_image_endpoint(
        ServeRequest(
            repo_id=repo_id,
            cmd=f"python scripts/diffusion_server.py --port {port}",
        ),
        None,
        serve_session_id=serve_session_id,
    )

    assert endpoint_id
    return endpoint_id


@pytest.mark.asyncio
async def test_scheduled_stop_deletes_owned_image_endpoint(
    endpoint_db,
    monkeypatch,
    endpoint_http_api,
):
    import src.settings as settings
    from core.database import ModelEndpoint

    monkeypatch.setattr(settings, "load_settings", lambda: {})
    monkeypatch.setattr(
        settings,
        "save_settings",
        lambda value: None,
    )

    endpoint_id = _launch_image(
        "organization-a/Image-A",
        8101,
        "serve-image-a",
    )

    assert endpoint_id.startswith("img-")

    with endpoint_db() as db:
        endpoint = db.get(ModelEndpoint, endpoint_id)
        assert endpoint.cookbook_serve_session_id == "serve-image-a"

    await lifecycle._delete_endpoint(endpoint_id, "serve-image-a")

    assert _endpoint(endpoint_db, endpoint_id) is None


@pytest.mark.asyncio
async def test_old_image_serve_cannot_delete_reused_endpoint(
    endpoint_db,
    monkeypatch,
    endpoint_http_api,
):
    import src.settings as settings

    monkeypatch.setattr(settings, "load_settings", lambda: {})
    monkeypatch.setattr(
        settings,
        "save_settings",
        lambda value: None,
    )

    original = _launch_image(
        "organization-a/Image-A",
        8102,
        "serve-old",
    )

    reused = _launch_image(
        "organization-b/Image-B",
        8102,
        "serve-new",
    )

    assert original == reused

    await lifecycle._delete_endpoint(original, "serve-old")

    assert _endpoint(endpoint_db, reused) is not None

    await lifecycle._delete_endpoint(reused, "serve-new")

    assert _endpoint(endpoint_db, reused) is None
