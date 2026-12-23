"""Sentences about the reply's own text need no tool call; everything else still does."""
import pytest

from src.agent_evidence import EvidenceLedger
from src.agent_runtime.completion import completion_answer

TEXT = "\n\nThe harbour was quiet that morning, and only two boats had gone out."
CODE = "\n\n```python\ndef total(items):\n    return sum(items or [])\n```"


def answer(reply, *events):
    ledger = EvidenceLedger.from_tool_events(list(events))
    return completion_answer(reply, ledger, ledger.evaluate())


@pytest.mark.parametrize("reply", [
    "I've edited your paragraph to be shorter:" + TEXT,
    "I've fixed the typo in the second sentence." + TEXT,
    "Here it is. I've added a joke at the end and updated the greeting." + TEXT,
    "I wrote two versions of the text:" + TEXT,
    "I created a small table that compares both:\n\n| Option | Price | Range |\n|---|---|---|\n| A | 10 | 20 |",
    "I've updated the function to handle empty lists:" + CODE,
    "I've added comments and fixed the bug." + CODE,
])
def test_a_sentence_about_the_reply_is_kept(reply):
    assert answer(reply) == (reply, "")


@pytest.mark.parametrize("claim", [
    # Nothing in the reply shows the change.
    "I've fixed the typo.",
    "I've updated the function to handle empty lists.",
])
def test_a_claim_without_the_text_is_removed(claim):
    assert claim not in answer(claim)[0]


@pytest.mark.parametrize("claim", [
    "I've added it.", "I've added Dentist for Friday at 10:00.",
    "I've added the event to your calendar.", "I've updated the text of your note.",
    "I've fixed the typo in the document.", "I've updated the function in utils.py.",
    "I've updated the code in your project.", "I've saved the paragraph.", "I've sent the text.",
    "I've fixed the typo and updated the event.",
])
def test_a_claim_about_something_else_is_removed(claim):
    kept, reason = answer(claim + TEXT + CODE)
    assert claim not in kept and reason


def test_a_turn_with_a_tool_call_is_checked_against_that_call():
    failed = {"tool": "edit_document", "command": "{}", "exit_code": 1, "error": True, "action_id": "a1"}
    claim = "I've fixed the typo in the second sentence."
    assert claim not in answer(claim + TEXT, failed)[0]
