"""Put this turn's attachments where the agent's shell and file tools can read them."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
from typing import Any, Iterator, Optional

from src.constants import AGENT_ISOLATED_TMP_DIRNAME, WORKSPACE_MOUNT

logger = logging.getLogger(__name__)

MAX_FILES = 20
MAX_TOTAL_BYTES = 256 * 1024 * 1024


def _safe_name(name: Any, taken: set) -> str:
    leaf = os.path.basename(str(name or "").replace("\\", "/"))
    leaf = "".join(ch for ch in leaf if ch.isprintable()).strip().lstrip(".")[-120:] or "file"
    candidate, number = leaf, 2
    while candidate.casefold() in taken:
        candidate, number = f"{number}-{leaf}", number + 1
    taken.add(candidate.casefold())
    return candidate


@contextlib.contextmanager
def staged_attachments(uploaded_files: Optional[list], workspace: Optional[str]) -> Iterator[list]:
    """Yield the owner-checked files under their /workspace paths; the copies last for one turn."""
    files = [
        item for item in (uploaded_files or [])[:MAX_FILES]
        if isinstance(item, dict) and item.get("path") and os.path.isfile(item["path"])
    ]
    folder, staged = None, []
    try:
        if files:
            from src.tool_execution import default_agent_workspace, vet_workspace
            root = vet_workspace(workspace) if workspace else default_agent_workspace()
            if root:
                scratch = os.path.join(root, AGENT_ISOLATED_TMP_DIRNAME)
                os.makedirs(scratch, exist_ok=True)
                # The agent can write here, so never follow a link it left behind.
                if not os.path.islink(scratch):
                    folder = tempfile.mkdtemp(prefix="attached-", dir=scratch)
        taken: set = set()
        total = 0
        for item in files if folder else ():
            total += os.path.getsize(item["path"])
            if total > MAX_TOTAL_BYTES:
                break
            name = _safe_name(item.get("name") or item.get("id"), taken)
            shutil.copyfile(item["path"], os.path.join(folder, name))
            inside = f"{AGENT_ISOLATED_TMP_DIRNAME}/{os.path.basename(folder)}/{name}"
            staged.append({**item, "path": f"{WORKSPACE_MOUNT}/{inside}"})
    except (OSError, RuntimeError):
        logger.warning("Could not place attachments in the workspace", exc_info=True)
    try:
        yield staged
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
