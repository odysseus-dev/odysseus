"""A run of "Remind me every Monday to ..." gives the reminder; it does not schedule the task again."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import task_scheduler


def task(prompt="Remind me every Monday to water the plants.", **extra):
    fields = {"trigger_type": "schedule", "schedule": "weekly", "prompt": prompt, **extra}
    return SimpleNamespace(**fields)


@pytest.mark.parametrize("extra", [{}, {"schedule": "cron"}, {"trigger_type": None}])
def test_a_repeating_task_says_it_is_already_scheduled(extra):
    due = task("Tell me a joke every Monday.", **extra)
    assert task_scheduler._due_prompt(due).startswith(due.prompt)
    assert "already scheduled" in task_scheduler._due_prompt(due)


@pytest.mark.parametrize("extra", [{"schedule": "once"}, {"trigger_type": "event"}, {"trigger_type": "webhook"}])
def test_other_tasks_keep_their_prompt(extra):
    assert task_scheduler._due_prompt(task(**extra)) == task().prompt


@pytest.mark.parametrize("prompt, schedule, withheld", [
    ("Remind me every Monday to water the plants.", "weekly", True),
    ("List my tasks every morning.", "daily", False),
    ("Plan the party.", "once", False),
])
async def test_the_task_tool_is_left_out_only_where_it_would_repeat_the_task(monkeypatch, prompt, schedule, withheld):
    import src.endpoint_resolver as resolver
    import src.model_policy as policy

    monkeypatch.setattr(policy, "require_model_allowed_for_owner", lambda *a, **k: None)
    monkeypatch.setattr(resolver, "resolve_owner_registered_endpoint", lambda *a, **k: None)
    monkeypatch.setattr(task_scheduler, "_resolve_task_timezone", lambda *a: "UTC")
    scheduler = task_scheduler.TaskScheduler(None)
    run = AsyncMock(return_value="ok")
    monkeypatch.setattr(scheduler, "_run_agent_loop", run)
    await scheduler._execute_llm_task(task(
        prompt, schedule=schedule, id="t", name="t", owner="alice", crew_member_id=None, character_id=None,
        endpoint_url="http://ep/v1", model="m", session_id="s", output_target="session", max_steps=None), None)
    disabled = run.await_args.kwargs["disabled_tools"]
    assert ("manage_tasks" in disabled) is withheld and "update_plan" in disabled
