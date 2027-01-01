"""Servers that the app started can be stopped by the agent or by a schedule, and only those."""
import asyncio
import json
import subprocess
import sys
import threading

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


@pytest.mark.skipif(sys.platform == "win32", reason="the app can't list a server's workers on Windows")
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


@pytest.mark.asyncio
async def test_cleanup_rechecks_notes_after_slow_process_inspection(stops, monkeypatch):
    examining, release = threading.Event(), threading.Event()

    def exited(process):
        examining.set()
        assert release.wait(5)
        return True

    monkeypatch.setattr(lifecycle.ProcessIdentity, "exited", exited)
    note = {"host": "", "started": 1, "pid": 42, "start_token": "fixture", "endpoint_id": ""}
    lifecycle._save(dict(ended=note, scheduled=note, replaced=note, stopped=note))
    cleanup = asyncio.create_task(asyncio.to_thread(lifecycle._forget_ended))
    try:
        assert await asyncio.to_thread(examining.wait, 5)
        assert lifecycle.schedule_stop("scheduled", 10)
        await lifecycle.note_started("new", host="new-host")
        await lifecycle.note_started("replaced", host="replacement")
        async def stop(session_id, record):
            return True

        monkeypatch.setattr(lifecycle, "_stop", stop)
        assert await lifecycle.stop_started("stopped")
        updated = lifecycle._load()
    finally:
        release.set()
        await cleanup
    del updated["ended"]
    assert lifecycle._load() == updated


@pytest.mark.asyncio
async def test_slow_launch_inspection_cannot_replace_a_newer_note(stops, monkeypatch):
    examining, release = threading.Event(), threading.Event()

    def pid(session_id):
        examining.set()
        assert release.wait(5)
        return 42

    monkeypatch.setattr(lifecycle, "_local_pid", pid)
    monkeypatch.setattr(lifecycle.ProcessIdentity, "capture", lambda pid: lifecycle.ProcessIdentity(pid, "fixture"))
    pending = asyncio.create_task(lifecycle.note_started("s"))
    try:
        assert await asyncio.to_thread(examining.wait, 5)
        await lifecycle.note_started("s", host="replacement")
        assert lifecycle.schedule_stop("s", 30)
        replacement = lifecycle._load()
    finally:
        release.set()
        await pending
    assert lifecycle._load() == replacement


@pytest.mark.parametrize("stage", ["stop", "endpoint"])
@pytest.mark.asyncio
async def test_completion_cannot_forget_or_mark_a_replacement(stops, monkeypatch, stage):
    entered, finish = asyncio.Event(), asyncio.Event()
    deleted = []

    async def stop(session_id, note):
        if stage == "stop":
            entered.set()
            await finish.wait()
        return True

    async def delete(endpoint_id, session_id):
        deleted.append(endpoint_id)
        entered.set()
        await finish.wait()

    monkeypatch.setattr(lifecycle, "_stop", stop)
    monkeypatch.setattr(lifecycle, "_delete_endpoint", delete)
    await lifecycle.note_started("s", host="first", endpoint_id="first-endpoint")
    pending = asyncio.create_task(lifecycle.stop_started("s"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await lifecycle.note_started("s", host="replacement")
        assert lifecycle.schedule_stop("s", 10)
        updated = lifecycle._load()
    finally:
        finish.set()
        await pending
    assert lifecycle._load() == updated and not stops
    assert deleted == (["first-endpoint"] if stage == "endpoint" else [])


@pytest.mark.asyncio
async def test_due_snapshot_cannot_stop_a_rescheduled_session(stops, monkeypatch):
    called = []

    async def stop(session_id, note):
        called.append(session_id)
        if session_id == "first":
            assert lifecycle.schedule_stop("second", 10)
        return True

    monkeypatch.setattr(lifecycle, "_stop", stop)
    for name in ("first", "second"):
        await lifecycle.note_started(name, host="fixture")
    _due()
    await lifecycle._tick()
    assert called == stops == ["first"]
    assert lifecycle._load()["second"]["at"] > 0


@pytest.mark.asyncio
async def test_cancellation_keeps_a_due_note_for_retry(stops, monkeypatch):
    async def cancel(*args):
        raise asyncio.CancelledError

    await lifecycle.note_started("s", host="fixture")
    _due()
    before = lifecycle._load()
    monkeypatch.setattr(lifecycle, "_stop", cancel)
    with pytest.raises(asyncio.CancelledError):
        await lifecycle._tick()
    assert lifecycle._load() == before and not stops


@pytest.mark.asyncio
async def test_existing_ui_deadline_is_preserved_without_granting_stop_authority(stops, tmp_path, monkeypatch):
    legacy = tmp_path / "cookbook_state.json"
    monkeypatch.setattr(records, "COOKBOOK_STATE_FILE", str(legacy))
    monkeypatch.setattr("src.constants.COOKBOOK_STATE_FILE", str(legacy))
    task = {"sessionId": "serve-old", "_scheduledStopAtMs": 1, "status": "running", "remoteHost": "fixture"}
    original = json.dumps({"tasks": [task]})
    legacy.write_text(original, encoding="utf-8")

    async def unexpected_stop(*args):
        pytest.fail("display state cannot identify a process")

    monkeypatch.setattr(lifecycle, "_stop", unexpected_stop)
    for _ in range(2):
        await lifecycle._tick()
        assert not lifecycle.schedule_stop("serve-old", 5)
        assert await lifecycle.stop_started("serve-old") is None
    assert not stops and lifecycle._load() == {}
    assert legacy.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("other", ["cleanup", "second stop"])
@pytest.mark.asyncio
async def test_a_stop_finishes_when_the_note_is_gone_meanwhile(stops, monkeypatch, other):
    both, deleted = asyncio.Barrier(2), []

    async def stop(session_id, note):
        if other == "cleanup":
            assert lifecycle._forget_current({session_id: note})
        else:
            await asyncio.wait_for(both.wait(), 5)
        return True

    async def delete(endpoint_id, session_id):
        deleted.append(endpoint_id)

    monkeypatch.setattr(lifecycle, "_stop", stop)
    monkeypatch.setattr(lifecycle, "_delete_endpoint", delete)
    await lifecycle.note_started("s", host="fixture", endpoint_id="its-endpoint")
    calls = 1 if other == "cleanup" else 2
    assert await asyncio.gather(*(lifecycle.stop_started("s") for _ in range(calls))) == [True] * calls
    assert set(deleted) == {"its-endpoint"} and set(stops) == {"s"}
    assert lifecycle._load() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["offline", "cancel", "server"])
async def test_endpoint_retry_has_no_process_authority(stops, monkeypatch, failure):
    import httpx

    stopped, attempts = [], []

    async def stop(session_id, note):
        stopped.append(session_id)
        return True

    async def delete(client, url, **kwargs):
        attempts.append(kwargs["params"])
        if len(attempts) == 1:
            if failure == "offline":
                raise httpx.ConnectError("offline")
            if failure == "cancel":
                raise asyncio.CancelledError
            return httpx.Response(503)
        return httpx.Response(409)

    monkeypatch.setattr(lifecycle, "_stop", stop)
    monkeypatch.setattr(httpx.AsyncClient, "delete", delete)
    await lifecycle.note_started("s", host="fixture", endpoint_id="local-12345678")
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await lifecycle.stop_started("s")
    else:
        assert await lifecycle.stop_started("s")
    assert set(lifecycle._load()["s"]) == {"cleanup", "started"}
    assert not lifecycle.schedule_stop("s", 1)
    assert await lifecycle.stop_started("s") is None
    await lifecycle._tick()
    assert attempts == [{"expected_cookbook_serve_session_id": "s"}] * 2
    assert stopped == ["s"] and stops == ["s"] and not lifecycle._load()


@pytest.mark.asyncio
async def test_schedule_stop_during_stop_does_not_abort_cleanup(stops, monkeypatch):
    deleted = []

    async def stop(session_id, note):
        assert lifecycle.schedule_stop(session_id, 30) is True
        return True

    async def delete_endpoint(endpoint_id, session_id):
        deleted.append((endpoint_id, session_id))
        return True

    monkeypatch.setattr(lifecycle, "_stop", stop)
    monkeypatch.setattr(lifecycle, "_delete_endpoint", delete_endpoint)
    await lifecycle.note_started("s", host="fixture", endpoint_id="local-12345678")
    assert await lifecycle.stop_started("s") is True
    assert deleted == [("local-12345678", "s")]
    assert stops == ["s"]
    assert lifecycle._load() == {}
