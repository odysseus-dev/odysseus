"""Stop the model servers of scheduled tasks when their time window ends.

``schedule_stop`` notes which process a server runs in, right after the app
started it. Only that note decides what is stopped: the Cookbook's saved tasks
can be edited in the browser, so they prove nothing. A process that no longer
matches its note is left alone.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from core.atomic_io import atomic_write_json
from core.constants import internal_api_base
from core.platform_compat import IS_WINDOWS
from services.cookbook.task_records import mark_task_stopped
from src import process_lifecycle
from src.constants import COOKBOOK_STOPS_FILE
from src.process_lifecycle import ProcessIdentity

logger = logging.getLogger(__name__)

# How long a server may take to shut down by itself before it is killed.
GRACE_S = 10


def _load() -> dict[str, dict]:
    path = Path(COOKBOOK_STOPS_FILE)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save(stops: dict[str, dict]) -> None:
    atomic_write_json(COOKBOOK_STOPS_FILE, stops, indent=2, mode=0o600)


async def schedule_stop(session_id: str, minutes: int, *, endpoint_id: str = "", host: str = "",
                        ssh_port: str = "", platform: str = "") -> bool:
    """Stop the server that was just started after ``minutes``. False when it cannot be identified."""
    stop = {"at": time.time() + minutes * 60, "endpoint_id": endpoint_id,
            "host": host, "ssh_port": ssh_port, "platform": platform}
    if not host:
        pid = await asyncio.to_thread(_local_pid, session_id)
        process = ProcessIdentity.capture(pid) if pid else None
        if process is None or not process.start_token:
            logger.warning("Scheduled stop: the process of %s cannot be identified", session_id)
            return False
        stop.update(process.to_record())
    _save({**_load(), session_id: stop})
    return True


def _local_pid(session_id: str) -> int | None:
    """The process that a session on this machine runs in."""
    try:
        if IS_WINDOWS:
            from routes.shell_routes import TMUX_LOG_DIR
            return int((TMUX_LOG_DIR / f"{session_id}.pid").read_text(encoding="utf-8"))
        answer = subprocess.run(["tmux", "list-panes", "-t", f"={session_id}", "-F", "#{pane_pid}"],
                                capture_output=True, text=True, timeout=5)
        return int(answer.stdout.split()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _stop_local(stop: dict) -> bool:
    """End the noted process with everything it started. True when it is over."""
    process = ProcessIdentity.from_record(stop)
    if process.exited():
        return True
    if not process.owned():
        return False
    if IS_WINDOWS:
        process_lifecycle.taskkill_tree(process.pid)
        return process.exited()
    members = [seen.identity for seen in process_lifecycle.bind_descendants([process.pid])]
    return process_lifecycle.terminate_identities(
        members, steps=process_lifecycle.term_kill_steps(GRACE_S)).dead


async def _stop_remote(session_id: str, stop: dict) -> bool:
    from routes.cookbook_helpers import run_ssh_command_async
    from routes.cookbook_routes import remote_stop_command

    code, _, err = await run_ssh_command_async(
        stop["host"], stop["ssh_port"], remote_stop_command(session_id, stop["platform"]),
        timeout=30, connect_timeout=5)
    # The server is over too when its session, or the whole tmux, is gone.
    return code == 0 or bool(re.search(rb"can't find session|no server running|error connecting to .*tmux", err))


async def _stop(session_id: str, stop: dict) -> bool:
    try:
        return await (_stop_remote(session_id, stop) if stop["host"] else asyncio.to_thread(_stop_local, stop))
    except (OSError, RuntimeError, TimeoutError) as error:
        logger.warning("Scheduled stop of %s failed, trying again in a minute: %s", session_id, error)
        return False


async def _delete_endpoint(endpoint_id: str, session_id: str) -> None:
    """Remove the server from the model list, unless a newer server took its place."""
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    if not re.fullmatch(r"(?:local|img)-[0-9a-f]{8}", endpoint_id):
        return
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            answer = await client.delete(
                f"{internal_api_base()}/api/model-endpoints/{quote(endpoint_id, safe='')}",
                params={"expected_cookbook_serve_session_id": session_id},
                headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN},
            )
    except httpx.HTTPError as error:
        logger.warning("Scheduled stop: endpoint %s was not removed: %s", endpoint_id, error)
        return
    if answer.status_code not in (200, 404, 409):
        logger.warning("Scheduled stop: removing endpoint %s returned HTTP %s", endpoint_id, answer.status_code)


async def _tick() -> None:
    due = {session_id: stop for session_id, stop in _load().items() if stop["at"] <= time.time()}
    for session_id, stop in due.items():
        if not await _stop(session_id, stop):
            continue
        logger.info("Scheduled stop of %s on %s: done", session_id, stop["host"] or "this machine")
        await _delete_endpoint(stop["endpoint_id"], session_id)
        mark_task_stopped(session_id)
        _save({name: other for name, other in _load().items() if name != session_id})


async def cookbook_serve_lifecycle_loop() -> None:
    """Runs for as long as the app does."""
    await asyncio.sleep(20)  # let the rest of startup settle
    while True:
        try:
            await _tick()
        except Exception as error:
            logger.warning("Scheduled stops could not be checked: %s", error)
        await asyncio.sleep(60)
