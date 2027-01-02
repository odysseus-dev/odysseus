"""What a scheduled task may do does not depend on whether its text opens with when it runs."""
import pytest

from src.agent_runtime.authority import _task_request, restore_task_authority, seal_task_authority


def actions(prompt, tool):
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice")
    authority = restore_task_authority(snapshot, prompt, "llm", None, owner="alice")
    return {action for grant in authority.grants if grant.tool == tool for action in grant.actions or ()}


@pytest.mark.parametrize("when", ["Every evening, ", "Each morning ", "Every day at 8pm, ", "Every Monday morning at 8:30, ", "Daily: "])
@pytest.mark.parametrize("request_text", ["add a note called Diary.", "update my note Journal with a short summary.", "list my notes."])
def test_opening_with_the_time_changes_nothing(when, request_text):
    assert actions(when + request_text, "manage_notes") == actions(request_text, "manage_notes") != set()


def test_reading_stays_reading():
    assert "add" not in actions("Every evening, list my notes.", "manage_notes")
    assert "delete" not in actions("Every evening, delete my notes.", "manage_notes")


@pytest.mark.parametrize("prompt", ["Every note I have, list", "Every Monday", "Tell me a joke every day", "", None])
def test_other_text_is_kept(prompt):
    assert _task_request(prompt) == (prompt or "")
