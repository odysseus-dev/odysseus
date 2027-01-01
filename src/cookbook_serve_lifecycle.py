"""Stop model servers and downloads that the app started.

``note_started`` notes which process a session runs in, right after the app
started it. Only that note decides what the agent and a scheduled task's end time
may stop: the Cookbook's saved tasks can be edited in the browser, so they prove
nothing. A process that no longer matches its note is left alone.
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

from core.atomic_io import atomic_write_json, store_transaction
from core.constants import internal_api_base
from core.platform_compat import IS_WINDOWS
from services.cookbook.task_records import mark_task_stopped
from src import process_lifecycle
from src.constants import COOKBOOK_STARTED_FILE
from src.process_lifecycle import ProcessIdentity

logger = logging.getLogger(__name__)

# How long a server may take to shut down by itself before it is killed.
GRACE_S = 10
# A session on another host does not tell when it ends, so its note is kept this long.
KEEP_REMOTE_S = 30 * 86400


def _load() -> dict[str, dict]:
    path = Path(COOKBOOK_STARTED_FILE)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save(notes: dict[str, dict]) -> None:
    atomic_write_json(COOKBOOK_STARTED_FILE, notes, indent=2, mode=0o600)


_registry_transaction = store_transaction(lambda: COOKBOOK_STARTED_FILE)


@_registry_transaction
def _record_start(session_id: str, previous: dict | None, note: dict) -> None:
    notes = _load()
    if notes.get(session_id) != previous:
        logger.warning("The launch record for %s changed during inspection", session_id)
        return
    notes[session_id] = note
    _save(notes)


async def note_started(session_id: str, *, endpoint_id: str = "", host: str = "",
                       ssh_port: str = "", platform: str = "") -> None:
    """Remember the process of a server or download that was just started."""
    note = {"started": time.time(), "endpoint_id": endpoint_id or "",
            "host": host or "", "ssh_port": ssh_port or "", "platform": platform or ""}
    try:
        previous = _load().get(session_id)
        if not host:
            pid = await asyncio.to_thread(_local_pid, session_id)
            process = ProcessIdentity.capture(pid) if pid else None
            if process is None or not process.start_token:
                logger.warning("The process of %s cannot be identified, so only the user can stop it", session_id)
                return
            note.update(process.to_record())
        _record_start(session_id, previous, note)
    except (OSError, ValueError) as error:
        logger.warning("The process of %s could not be noted: %s", session_id, error)


@_registry_transaction
def schedule_stop(session_id: str, minutes: int) -> bool:
    """Stop what the app started after ``minutes``. False when it is not known."""
    notes = _load()
    if session_id not in notes or "cleanup" in notes[session_id]:
        return False
    notes[session_id]["at"] = time.time() + minutes * 60
    _save(notes)
    return True


@_registry_transaction
def _forget_current(ended: dict[str, dict], *, stopped: bool = False) -> bool:
    """False when every one of these sessions has another note by now."""
    notes = _load()
    # The cleanup may have dropped a note while its server was stopping. That
    # server is over all the same. Only a different note belongs to a newer one.
    ours = [name for name, seen in ended.items() if notes.get(name, seen) == seen]
    if stopped:
        for name in ours:
            mark_task_stopped(name)
    kept = {name: note for name, note in notes.items() if name not in ours}
    if len(kept) != len(notes):
        _save(kept)
    return bool(ours)


def _same_launch(left: dict | None, right: dict | None) -> bool:
    """Whether two notes refer to the same launch, ignoring mutable schedule time."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    return {k: v for k, v in left.items() if k != "at"} == {k: v for k, v in right.items() if k != "at"}


@_registry_transaction
def _begin_cleanup(session_id: str, stopped: dict) -> dict | None:
    """Drop all process authority before awaiting endpoint removal."""
    notes = _load()
    pending = {"cleanup": stopped["endpoint_id"], "started": stopped["started"]}
    current = notes.get(session_id, stopped)
    if current != pending and not _same_launch(current, stopped):
        return None
    notes[session_id] = pending
    _save(notes)
    return pending


async def _finish_cleanup(session_id: str, pending: dict) -> bool:
    if _load().get(session_id) != pending:
        return False
    if await _delete_endpoint(pending["cleanup"], session_id) is False:
        # The process is stopped. Keep only the conditional endpoint retry.
        return _load().get(session_id) == pending
    return _forget_current({session_id: pending}, stopped=True)


async def stop_started(session_id: str, *, expected: dict | None = None) -> bool | None:
    """None for unknown sessions, False if stopping failed or the record changed."""
    note = _load().get(session_id)
    if note is None or "cleanup" in note:
        return None
    if expected is not None and note != expected:
        return False
    if not await _stop(session_id, note):
        return False
    pending = _begin_cleanup(session_id, note)
    return pending is not None and await _finish_cleanup(session_id, pending)


def _forget_ended() -> None:
    # Process inspection may block. Only lock to apply still-current results.
    cutoff = time.time() - KEEP_REMOTE_S
    ended = {name: note for name, note in _load().items() if "cleanup" not in note and "at" not in note and (
        note["started"] <= cutoff if note["host"] else ProcessIdentity.from_record(note).exited())}
    if ended:
        _forget_current(ended)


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
        logger.warning("%s could not be stopped: %s", session_id, error)
        return False


async def _delete_endpoint(endpoint_id: str, session_id: str) -> bool:
    """Remove the server from the model list, unless a newer server took its place."""
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    if not re.fullmatch(r"(?:local|img)-[0-9a-f]{8}", endpoint_id):
        return True
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            answer = await client.delete(
                f"{internal_api_base()}/api/model-endpoints/{quote(endpoint_id, safe='')}",
                params={"expected_cookbook_serve_session_id": session_id},
                headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN},
            )
    except httpx.HTTPError as error:
        logger.warning("Endpoint %s was not removed: %s", endpoint_id, error)
        return False
    if answer.status_code not in (200, 404, 409):
        logger.warning("Removing endpoint %s returned HTTP %s", endpoint_id, answer.status_code)
        return False
    return True


async def _tick() -> None:
    for session_id, note in _load().items():
        if "cleanup" in note:
            await _finish_cleanup(session_id, note)
            continue
        # One that does not answer is tried again in a minute.
        if note.get("at", float("inf")) <= time.time() and await stop_started(session_id, expected=note):
            logger.info("Scheduled stop of %s on %s: done", session_id, note["host"] or "this machine")
    await asyncio.to_thread(_forget_ended)


async def cookbook_serve_lifecycle_loop() -> None:
    """Runs for as long as the app does."""
    await asyncio.sleep(20)  # let the rest of startup settle
    while True:
        try:
            await _tick()
        except Exception as error:
            logger.warning("Scheduled stops could not be checked: %s", error)
        await asyncio.sleep(60)
