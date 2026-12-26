"""Regression coverage for stable task-list identity across display separators."""

import json

import pytest

from backend.agent.compact_responses import preview_tool_result_text, tasks_terminal_response


@pytest.mark.parametrize("title", [
    "Backup — nightly",
    "Backup — nightly — offsite",
])
def test_task_title_does_not_hide_or_reidentify_task(title):
    task_id = "12345678-1234-4234-8234-123456789abc"
    raw = {"response": f"Found 1 tasks:\n1. {title} ({task_id}) — active, daily"}
    assert tasks_terminal_response(raw) == (
        f"Tasks (1):\n- [{title}](#task-{task_id}) — active"
    )


def test_structured_task_identity_wins_over_display_prose():
    raw = {
        "response": "1. Misleading title (wrong-id) — paused",
        "task_rows": [{
            "name": "Backup (other-id) — active — nightly",
            "id": "actual-id",
            "status": "active",
            "details": "active, daily, 02:00",
        }],
        "exit_code": 0,
    }
    expected = "Tasks (1):\n- [Backup (other-id) — active — nightly](#task-actual-id) — active"
    assert tasks_terminal_response(raw) == expected
    assert tasks_terminal_response(json.dumps(raw)) == expected


@pytest.mark.parametrize("raw", [
    "1. Backup (other-id) — active — nightly (actual-id) — active",
    "1. Backup (other-id) — (actual-id) — active",
    "1. Backup (other-id) — active (bad)id) — active",
])
def test_ambiguous_historical_row_is_not_linked(raw):
    assert tasks_terminal_response(raw) == raw


def test_malformed_structured_identity_does_not_fall_back_to_prose():
    raw = {
        "response": "1. Misleading title (wrong-id) — paused",
        "task_rows": [{"name": "Backup", "id": "bad)id", "status": "active", "details": "active"}],
    }
    assert tasks_terminal_response(raw) == raw["response"]


def test_malformed_text_row_is_not_linked():
    raw = "1. Missing identity — active\n2. Valid (real-id) — paused"
    assert tasks_terminal_response(raw) == "Tasks (1):\n- [Valid](#task-real-id) — paused"


@pytest.mark.asyncio
async def test_task_list_producer_preserves_identity_and_owner_scope(tmp_path, monkeypatch):
    from tests.helpers.database import disposable_database
    from tests.helpers.import_state import clear_fake_database_modules

    clear_fake_database_modules()
    import core.database as cdb
    from src.tools.system import do_manage_tasks

    task_id = "12345678-1234-4234-8234-123456789abc"
    title = "Backup (other-id) — active — nightly"
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(cdb, "SessionLocal", factory)
        with factory() as db:
            db.add_all([
                cdb.ScheduledTask(id=task_id, owner="alice", name=title,
                                  status="paused", task_type="llm",
                                  prompt="Run at 08:00", trigger_type="webhook"),
                cdb.ScheduledTask(id="other-id", owner="bob", name="Private task",
                                  status="active", task_type="llm", trigger_type="webhook"),
            ])
            db.commit()

        args = {"action": "list"}
        result = await do_manage_tasks(json.dumps(args), owner="alice")
        assert result["exit_code"] == 0
        assert result["task_rows"] == [
            {"name": title, "id": task_id, "status": "paused", "details": "paused"},
        ]
        assert "Private task" not in result["response"]
        assert tasks_terminal_response(result) == (
            f"Tasks (1):\n- [{title}](#task-{task_id}) — paused"
        )
        assert "does not confirm" in tasks_terminal_response(result, user_text="morning tasks")
        assert json.loads(preview_tool_result_text(result, "manage_tasks", args)) == {
            "response": result["response"], "exit_code": 0,
        }

        with factory() as db:
            assert db.query(cdb.ScheduledTask).count() == 2
            assert db.get(cdb.ScheduledTask, task_id).status == "paused"
            assert db.get(cdb.ScheduledTask, "other-id").status == "active"
