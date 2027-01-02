"""A scheduled task's result reaches the user whole; only tagged reasoning is removed."""
from types import SimpleNamespace

import pytest

from src.task_scheduler import TaskScheduler


@pytest.mark.parametrize("reply, delivered", [
    ("Based on the forecast, take an umbrella.\n\nHigh 9C, low 2C.", None),
    ("So the week looks full.\n\n- Monday: dentist", None),
    ("We need to leave by 8.\n\nPack the charger.\n\n**Tickets** are in the drawer.", None),
    ("<think>The user wants the weather.</think>\n\nBased on the forecast, take an umbrella.",
     "Based on the forecast, take an umbrella."),
    ("The user wants the weather.\n</think>\n\nSunny all day.", "Sunny all day."),
])
async def test_the_start_of_a_result_is_kept(monkeypatch, reply, delivered):
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: default)
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", lambda *a, **k: object())

    async def answer(*args, **kwargs):
        return reply

    scheduler = TaskScheduler(session_manager=None)
    scheduler._run_agent_loop = answer
    task = SimpleNamespace(
        crew_member_id=None, endpoint_url="http://endpoint", model="util-model", session_id="sess-1",
        owner="admin", prompt="tell me the weather", name="Weather", max_steps=5, character_id=None)
    assert await scheduler._execute_llm_task(task, db=None) == (delivered or reply)
