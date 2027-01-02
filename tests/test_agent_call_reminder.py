"""A model that ends its turn without the call it owes gets one reminder."""
import pytest

from src.agent_runtime.reminder import CALL_REMINDER, after_reminder, announces_a_call
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, request, run, script, write_request


@pytest.mark.parametrize("text", [
    "I will list your notes.",
    "Sure! Let me check your calendar.",
    "Okay, I'll look at the file now...",
    "The folder has two files. Next, I'm going to read the first one:",
    "Vou verificar o teu calendário.",
    "Ich werde die Datei lesen.",
    "让我看看你的笔记。",
])
def test_an_announced_step_is_recognized(text):
    assert announces_a_call(text)


@pytest.mark.parametrize("text", [
    "",
    "Your notes are empty.",
    "Let me know if you need anything else.",
    "I'll be happy to help with that.",
    "I'll explain it in two steps. First, sort the list. Then print it.",
    "You said: let me check. It is in the second drawer.",
])
def test_an_ordinary_ending_is_not_an_announcement(text):
    assert not announces_a_call(text)


def test_only_an_announcement_is_completed_by_the_second_answer():
    assert after_reminder("Let me look at it.", "The code is 1234.") == "\n\nThe code is 1234."
    assert after_reminder("Let me look at it.", "OK.") == ""
    assert after_reminder("The code is 1234.", "As I said, 1234.") == ""


def _answer(events):
    return "".join(event.get("delta") or "" for event in events if event.get("thinking") is not True)


async def test_the_call_follows_after_the_reminder(monkeypatch, security_admin):
    (security_admin / "input.txt").write_text("local evidence")
    requests = script(monkeypatch, [
        frames(answer="Let me look at it."), frames(call()), frames(answer="It says local evidence.")])
    _, events = await run(request(security_admin, "main"))
    assert requests[1][0]["messages"][-1] == {"role": "user", "_harness_control": True, "content": CALL_REMINDER}
    assert next(e for e in events if e.get("type") == "tool_output")["operation_succeeded"]
    assert _answer(events).endswith("It says local evidence.")


async def test_the_first_answer_stays_when_nothing_was_owed(monkeypatch, security_admin):
    requests = script(monkeypatch, [frames(answer="I will read input.txt."), frames(answer="OK")])
    _, events = await run(request(security_admin, "main"))
    assert len(requests) == 2
    assert _answer(events) == "I will read input.txt."


async def test_a_change_that_was_only_reported_is_made(monkeypatch, security_admin):
    requests = script(monkeypatch, [
        frames(answer="I created result.txt."),
        frames(call("write-1", "write_file", {"path": str(security_admin / "result.txt"), "content": "done"})),
        frames(answer="I created result.txt.")])
    _, events = await run(write_request(security_admin, "main"))
    assert requests[1][0]["messages"][-1]["content"] == CALL_REMINDER
    assert (security_admin / "result.txt").read_text() == "done"
    assert "incomplete" not in _answer(events)


async def test_there_is_only_one_reminder(monkeypatch, security_admin):
    requests = script(monkeypatch, [frames(answer="Let me look."), frames(answer="Let me look at it.")])
    await run(request(security_admin, "main"))
    assert len(requests) == 2


async def test_an_answer_after_a_tool_result_is_final(monkeypatch, security_admin):
    (security_admin / "input.txt").write_text("local evidence")
    requests = script(monkeypatch, [frames(call()), frames(answer="It says local evidence.")])
    await run(request(security_admin, "main"))
    assert len(requests) == 2


@pytest.mark.parametrize("restriction", [{"disabled_tools": {"read_file"}}, {"max_rounds": 1}])
async def test_no_reminder_without_tools_or_rounds(monkeypatch, security_admin, restriction):
    options = request(security_admin, "main")
    options.update(restriction)
    requests = script(monkeypatch, [frames(answer="I will read input.txt.")])
    await run(options)
    assert len(requests) == 1
