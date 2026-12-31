"""Learning starts with the first personal statement and stays quiet otherwise."""
from types import SimpleNamespace

import pytest

from services.memory import memory_extractor
from services.memory.memory_extractor import learning_is_due


@pytest.fixture(autouse=True)
def _forget(monkeypatch):
    monkeypatch.setattr(memory_extractor, "_readings", type(memory_extractor._readings)())


def _say(chat, text, answered=True):
    chat.history.append({"role": "user", "content": text})
    if answered:
        chat.history.append({"role": "assistant", "content": "Fine."})
    return learning_is_due(chat)


def _chat():
    return SimpleNamespace(id="chat", history=[])


def test_a_chat_with_one_message_is_read():
    assert _say(_chat(), "I live in Porto and work as a nurse.")


def test_a_failed_reply_does_not_stop_the_learning():
    chat = _chat()
    _say(chat, "Hello", answered=False)
    assert _say(chat, "I live in Porto.")


def test_requests_cost_no_model_call():
    chat = _chat()
    assert not any(_say(chat, text) for text in ["Fix the bug in parser.py", "Run the tests", "What does it print?"])


def test_after_a_reading_that_taught_nothing_the_chat_waits_longer():
    chat = _chat()
    due = [_say(chat, f"I think number {number} is wrong.") for number in range(12)]
    assert due[0] is True
    assert sum(due) <= 5


def test_a_chat_that_teaches_something_is_read_again_at_once():
    chat = _chat()
    assert _say(chat, "I live in Porto.")
    memory_extractor._readings["chat"].empty = 0
    assert _say(chat, "I have two cats.")


@pytest.mark.parametrize("read, kept", [(10, 2), (3, 2), (4, 4)])
def test_a_new_message_is_read_after_the_history_was_replaced(read, kept):
    """A summary takes the place of old messages, so the number that was read no longer fits."""
    chat = _chat()
    chat.history = [{"role": "user", "content": f"I like song number {number}."} for number in range(read)]
    assert learning_is_due(chat)

    chat.history = [{"role": "system", "content": "[Conversation summary] Songs."}, *chat.history[-kept:]]
    if kept == read:
        chat.history[1] = {"role": "user", "content": "I like silence."}
        chat.history[-1] = {"role": "user", "content": "I like the sea."}
    assert _say(chat, "I have two cats.")
    assert not learning_is_due(chat)
