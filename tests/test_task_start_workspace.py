"""A task that a chat starts works in its own workspace, never in the chat's."""
import asyncio
import os

import pytest

from src import constants, tool_execution
from src.task_scheduler import TaskScheduler


@pytest.mark.parametrize("start", ["run_now", "run_anyway", "chained"])
@pytest.mark.parametrize("chat", ["none", "other", "shared"])
async def test_started_task_does_not_inherit_the_chat_workspace(tmp_path, monkeypatch, chat, start):
    shared = tmp_path / "data" / "workspace"
    other = tmp_path / "other"
    shared.mkdir(parents=True)
    other.mkdir()
    note = shared / "note.txt"
    note.write_text("shared", encoding="utf-8")
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path / "data"))
    # A tool that runs without a workspace holds an empty string.
    chat_workspace = {"none": "", "other": str(other), "shared": str(shared)}[chat]
    seen = {}

    async def execute(self, task_id, **_options):
        await asyncio.sleep(0)
        seen["inherited"] = tool_execution._active_workspace.get()
        seen["vetted"] = tool_execution.vet_workspace(str(shared))
        token = tool_execution._active_workspace.set(str(shared))
        try:
            seen["read"] = tool_execution._resolve_tool_path(str(note))
        finally:
            tool_execution._active_workspace.reset(token)

    monkeypatch.setattr(TaskScheduler, "_execute_task", execute)
    monkeypatch.setattr(TaskScheduler, "_run_chained", execute)
    scheduler = TaskScheduler(None)

    token = tool_execution._active_workspace.set(chat_workspace)
    try:
        if start == "chained":
            assert scheduler._dispatch("task", chained=True)
        else:
            assert await scheduler.run_task_now("task", force=start == "run_anyway", manual=True)
        await asyncio.gather(*scheduler._owned_tasks)
        # The chat keeps its own workspace.
        assert tool_execution._active_workspace.get() == chat_workspace
    finally:
        tool_execution._active_workspace.reset(token)

    assert seen == {
        "inherited": None,
        "vetted": os.path.realpath(shared),
        "read": os.path.realpath(note),
    }
