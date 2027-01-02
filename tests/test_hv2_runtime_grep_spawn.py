"""Spawn fallback and persistence-child regressions for the extracted runtime."""

import asyncio
from contextlib import contextmanager
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from src.agent_tools.filesystem_tools import GrepTool
from src.grep_worker import python_grep_worker


ROOT = Path(__file__).resolve().parents[1]


def test_direct_cli_spawn_replay_does_not_import_app(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import runpy, sys; "
            "runpy.run_path(sys.argv[1], run_name='__mp_main__'); "
            "assert 'app' not in sys.modules and 'core.database' not in sys.modules",
            str(ROOT / "src" / "app_cli.py"),
        ],
        cwd=tmp_path,
        env={"PATH": os.defpath, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_direct_cli_reexecution_preserves_interpreter_flags(tmp_path):
    source = tmp_path / "source"
    (source / "src").mkdir(parents=True)
    shutil.copyfile(ROOT / "app.py", source / "app.py")
    (source / "src" / "app_cli.py").write_text(
        "import sys\n"
        "assert sys.flags.isolated and sys.flags.dont_write_bytecode\n"
        "assert sys.argv[1:] == ['fixture']\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(source / "app.py"), "fixture"],
        cwd=tmp_path, env={"PATH": os.defpath, "HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def _search(root, pattern):
    from src.tool_execution import _active_workspace

    async def run():
        token = _active_workspace.set(str(root))
        try:
            return await GrepTool().execute(json.dumps({"pattern": pattern}), {})
        finally:
            _active_workspace.reset(token)

    return asyncio.run(run())


def test_fallback_spawn_reusable_after_worker_failure(tmp_path, monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None if name == "rg" else real_which(name, *a, **kw))
    sample = tmp_path / "sample.txt"
    sample.write_text("first hit\nsecond hit\n", encoding="utf-8")

    # Invalid syntax travels through the spawned worker and must not poison its
    # queue or process state for the next invocation.
    failed = _search(tmp_path, "[")
    assert failed["exit_code"] == 1
    assert "bad pattern" in failed.get("error", "")
    succeeded = _search(tmp_path, "second")
    assert succeeded["exit_code"] == 0
    assert "sample.txt:2:second hit" in succeeded["output"]


def test_fallback_cancellation_cleans_up_and_allows_reuse(tmp_path, monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: None if name == "rg" else real_which(name, *a, **kw))
    sample = tmp_path / "large.txt"
    sample.write_text("quiet line\n" * 250_000, encoding="utf-8")
    from src.tool_execution import _active_workspace
    started = threading.Event()
    processes = []
    real_start = multiprocessing.context.SpawnProcess.start

    def observe_start(process):
        real_start(process)
        processes.append(process)
        started.set()

    monkeypatch.setattr(multiprocessing.context.SpawnProcess, "start", observe_start)

    async def run():
        token = _active_workspace.set(str(tmp_path))
        try:
            task = asyncio.create_task(GrepTool().execute(json.dumps({"pattern": "absent"}), {}))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not processes[0].is_alive()
            sample.write_text("reuse marker\n", encoding="utf-8")
            result = await GrepTool().execute(json.dumps({"pattern": "reuse marker"}), {})
            assert result["exit_code"] == 0
            assert "reuse marker" in result["output"]
        finally:
            _active_workspace.reset(token)

    asyncio.run(run())


def test_spawn_target_reports_descriptor_failure(tmp_path):
    import queue

    target = tmp_path / "target.txt"
    target.write_text("before\n", encoding="utf-8")
    path_info, parent_info = target.stat(), tmp_path.stat()
    descriptor = (str(target), (path_info.st_dev, path_info.st_ino),
                  ((str(tmp_path), (parent_info.st_dev, parent_info.st_ino)),))
    replacement = tmp_path / "replacement.txt"
    replacement.write_text("replacement\n", encoding="utf-8")
    os.replace(replacement, target)
    output = queue.Queue()
    python_grep_worker({"pattern": "replacement", "ignore_case": False, "glob": "",
                        "base": str(tmp_path), "max_hits": 2, "files": (descriptor,)}, output)
    result = output.get_nowait()
    assert result[0] == "error" and "identity changed" in result[1]


def test_activated_child_import_refuses_same_persistence_domain(tmp_path):
    data = tmp_path / "data"
    (data / "effects").mkdir(parents=True)
    env = {
        "PATH": os.defpath,
        "HOME": str(tmp_path),
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "ODYSSEUS_DATA_DIR": str(data),
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
        "ODYSSEUS_HV2_ACTIVATE": "1",
        "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "1",
        "ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED": "1",
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "WEB_CONCURRENCY": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    runner = tmp_path / "persistence_runner.py"
    runner.write_text(
        "import multiprocessing\n"
        "def compete():\n"
        "    assert multiprocessing.parent_process() is not None\n"
        "    import core.database\n"
        "if __name__ == '__main__':\n"
        "    from core.database import hv2_bootstrap_ownership\n"
        "    assert hv2_bootstrap_ownership is not None\n"
        "    ctx = multiprocessing.get_context('spawn')\n"
        "    child = ctx.Process(target=compete)\n"
        "    child.start()\n"
        "    child.join(20)\n"
        "    if child.is_alive():\n"
        "        child.kill()\n"
        "        child.join()\n"
        "    assert child.exitcode == 1, child.exitcode\n"
        "    child.close()\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run([sys.executable, "-B", str(runner)], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "persistence domain is already held" in result.stderr


@contextmanager
def _direct_cli_server(application, data, env, provider):
    import httpx

    port = application._free_port()
    startup = data / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        "import shutil\n"
        "_which = shutil.which\n"
        "shutil.which = lambda name, *args, **kwargs: None if name == 'rg' else _which(name, *args, **kwargs)\n"
        "import tests.helpers.gate08_offline as offline\n"
        "offline.pytest_configure(None)\n"
        f"offline._FOREIGN.discard({provider.port})\n",
        encoding="utf-8",
    )
    run_env = {**env, "APP_PORT": str(port), "PYTHONPATH": os.pathsep.join((str(startup), str(ROOT)))}
    log = data / "direct-cli.log"
    with log.open("w", encoding="utf-8") as stdout:
        process = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "app.py")], cwd=data, env=run_env,
            stdout=stdout, stderr=subprocess.STDOUT,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 30
            with httpx.Client(timeout=1, trust_env=False) as client:
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        if client.get(url + "/api/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(log.read_text(encoding="utf-8"))
            yield url, process, log
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


@pytest.mark.parametrize("entry", ["uvicorn", "direct_cli"])
def test_authenticated_harness_grep_spawns_with_app_held_ownership(tmp_path, monkeypatch, entry):
    import httpx
    from tests import test_hv2_active_runtime_qualification as application

    original_frames = application._build_sse_frames

    def grep_frames(case, offered, has_result, last_content):
        if case == "grep-spawn" and not has_result:
            tool = application._pick_tool(offered, "grep")
            assert tool, offered
            return application._tool_call_frames("grep-spawn", tool, {"pattern": "runtime_marker"})
        return original_frames(case, offered, has_result, last_content)

    monkeypatch.setattr(application, "_build_sse_frames", grep_frames)
    monkeypatch.setattr(application, "_UVICORN_RUNNER", """
import shutil
_which = shutil.which
shutil.which = lambda name, *args, **kwargs: None if name == 'rg' else _which(name, *args, **kwargs)
""" + application._UVICORN_RUNNER)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sample.txt").write_text("runtime_marker = 42\n", encoding="utf-8")
    (workspace / ".env").write_text("runtime_marker = excluded\n", encoding="utf-8")
    data = tmp_path / "application"
    env = application._build_env(data)
    provider = application.ScriptedProviderServer().start()
    try:
        application._seed_instance(data, provider.base_url, env=env)
        server = (
            _direct_cli_server(application, data, env, provider) if entry == "direct_cli"
            else application._uvicorn_server(data, env, provider_ports=(provider.port,))
        )
        with server as (url, _, log):
            competitor = subprocess.run([sys.executable, "-B", "-c", "import core.database"],
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
            assert competitor.returncode != 0
            assert "persistence domain is already held" in competitor.stderr
            with httpx.Client(timeout=20, trust_env=False) as client:
                application._login(client, url, "alice", "AlicePassword123!")
                status, events, raw = application._post_chat_stream(client, url, {
                    "message": "[case:grep-spawn] Search the workspace for runtime_marker using grep.",
                    "session": "s-alice", "mode": "agent", "workspace": str(workspace),
                })
            assert status == 200 and "[DONE]" in events, raw
            assert any(event.get("tool") == "grep" and event.get("execution_attempted") is True
                       for event in events if isinstance(event, dict)), raw
            assert "sample.txt:1:runtime_marker = 42" in raw
            assert "runtime_marker = excluded" not in raw
            assert "persistence domain is already held" not in log.read_text(encoding="utf-8")
    finally:
        provider.close()
