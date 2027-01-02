"""A reminder typed in the Tasks panel reminds, also when it repeats."""
from types import SimpleNamespace

import pytest

from src.reminder_text import reminder_task_prompt
from src.task_scheduler import _due_prompt


def due(prompt, schedule="daily"):
    return _due_prompt(SimpleNamespace(prompt=prompt, schedule=schedule, trigger_type="schedule"))


@pytest.mark.parametrize("prompt, about", [
    ("Remind me every Monday to water the plants.", "water the plants"),
    ("Each month, remind me to pay the rent.", "pay the rent"),
    ("Every day at 9, remind me to drink water", "drink water"),
    ("Send me a reminder each Friday at 17:00 to submit my timesheet.", "submit my timesheet"),
])
def test_a_repeating_reminder_is_about_the_thing_itself(prompt, about):
    assert due(prompt) == reminder_task_prompt(about)


@pytest.mark.parametrize("prompt", [
    "Every morning, check my mail and remind me to reply to Anna.",
    "Every morning, remind me what is on my calendar.",
    "Every evening, remind me to eat. Then add a note called Diary.",
    "Every morning, tell me a joke.",
])
def test_other_requests_keep_all_their_words(prompt):
    assert due(prompt).startswith(prompt)


def test_a_prompt_written_by_a_chat_is_not_wrapped_twice():
    prompt = reminder_task_prompt("water the plants")
    assert due(prompt).count("It is time to remind the user") == 1
