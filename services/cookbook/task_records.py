"""Record a task that was started without the browser, so that Cookbook > Active shows it."""
from __future__ import annotations

import logging
import time
from pathlib import Path

from core.atomic_io import store_transaction
from core.optional_json import read_optional_json, write_optional_json
from src.constants import COOKBOOK_STATE_FILE

logger = logging.getLogger(__name__)


def record_started_task(launch: dict, session_id: str, *, task_type: str = "serve", endpoint_id: str = "",
                        state_file: str | Path = COOKBOOK_STATE_FILE, **marks) -> bool:
    """Add the task to the saved ones. ``launch`` is the body of the launch request.

    The record is for display. It gives nobody the right to control the process.
    """
    host, model, cmd = launch.get("remote_host") or "", launch["repo_id"], launch.get("cmd") or ""

    @store_transaction(lambda: state_file)
    def save():
        state = read_optional_json(state_file, store="cookbook")
        tasks = state["tasks"] = state.get("tasks") if isinstance(state.get("tasks"), list) else []
        task = next((t for t in tasks if isinstance(t, dict) and t.get("sessionId") == session_id), None)
        if task is None:
            task = {
                "id": session_id, "sessionId": session_id, "type": task_type, "status": "running",
                "name": model.split("/")[-1], "modelId": model, "ts": int(time.time() * 1000),
                "output": "",
                "payload": {"repo_id": model, "remote_host": host, "_cmd": cmd,
                            **({"include": launch["include"]} if launch.get("include") else {})},
                "remoteHost": host, "sshPort": str(launch.get("ssh_port") or ""),
                "platform": launch.get("platform") or "linux", "_serveReady": False,
            }
            tasks.append(task)
        task.update(marks)
        if endpoint_id:
            task.update(_endpointAdded=True, _endpointId=endpoint_id, endpointId=endpoint_id)
        write_optional_json(state_file, state, store="cookbook")

    try:
        save()
        return True
    except (OSError, ValueError) as error:
        logger.warning("Cookbook could not record task %s: %s", session_id, error)
        return False


def mark_task_stopped(session_id: str, *, state_file: str | Path = COOKBOOK_STATE_FILE) -> None:
    @store_transaction(lambda: state_file)
    def save():
        state = read_optional_json(state_file, store="cookbook")
        for task in state.get("tasks") or []:
            if isinstance(task, dict) and task.get("sessionId") == session_id:
                task.update(status="stopped", _lastStatusFlipAt=int(time.time() * 1000))
                write_optional_json(state_file, state, store="cookbook")

    try:
        save()
    except (OSError, ValueError) as error:
        logger.warning("Cookbook could not mark task %s as stopped: %s", session_id, error)


def adopt_display_tasks(state_file, additions: list[dict]) -> dict[str, str]:
    """Merge completed inspections into current display state, respecting removals.

    Says for each session what the state holds now: ``added``, ``tracked``
    (it was there before) or ``removed`` (somebody took it off the list, and
    every browser that knows of the removal would hide it again).
    """
    @store_transaction(lambda: state_file)
    def save():
        state = read_optional_json(state_file, store="cookbook")
        tasks = state.setdefault("tasks", [])
        known = {t.get("sessionId") for t in tasks if isinstance(t, dict)}
        removed = state.get("removedTasks") or {}
        outcome = {task["sessionId"]: "tracked" if task["sessionId"] in known
                   else "removed" if task["sessionId"] in removed else "added" for task in additions}
        new = [task for task in additions if outcome[task["sessionId"]] == "added"]
        if new:
            tasks.extend(new)
            write_optional_json(state_file, state, store="cookbook")
        return outcome

    return save()
