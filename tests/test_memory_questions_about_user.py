"""A question about the user reaches the memories that answer it, also in other words."""
from types import SimpleNamespace

import pytest

from src.chat_processor import ChatProcessor

MEMORIES = [("User lives in Porto and works as a nurse", 100), ("User sold the Honda and drives a blue Toyota now", 300),
            ("User has moved to Braga", 200)]


def _memories_for(message, agent_mode=False, saved=MEMORIES):
    entries = [{"id": str(number), "text": text, "timestamp": when, "owner": "alice"}
               for number, (text, when) in enumerate(saved)]
    manager = SimpleNamespace(load=lambda owner=None: entries, increment_uses=lambda ids, records: None)
    preface, _, _ = ChatProcessor(manager, None).build_context_preface(
        message, SimpleNamespace(id="s", name="", history=[]), use_rag=False, use_memory=True,
        owner="alice", agent_mode=agent_mode)
    found = [entry["content"] for entry in preface if "Memory context" in str(entry["content"])]
    return [text for text, _ in sorted(saved, key=lambda one: found[0].index(one[0]) if found and one[0] in found[0] else -1)
            if found and text in found[0]]


@pytest.mark.parametrize("message", ["Which car do I drive?", "What is my pet called?", "Em que cidade moro?", "我住在哪里？"])
def test_the_model_gets_the_memories_with_the_newest_last(message):
    assert _memories_for(message) == [MEMORIES[0][0], MEMORIES[2][0], MEMORIES[1][0]]


@pytest.mark.parametrize("message", ["How do I reverse a list in Python?", "Como posso ordenar uma lista?",
                                     "What is photosynthesis?", "I like this answer."])
def test_other_messages_stay_without_them(message):
    assert _memories_for(message) == []


def test_agent_mode_looks_them_up_itself():
    assert _memories_for("Which car do I own?", agent_mode=True) == []


def test_many_memories_are_limited_and_related_ones_stay():
    saved = [("User owns a red canoe", 1)] + [(f"User visited town number {number}.", 10 + number) for number in range(80)]
    found = _memories_for("Do I own a canoe?", saved=saved)
    assert len(found) == ChatProcessor.ABOUT_USER_LIMIT
    assert found[0] == "User owns a red canoe" and found[-1] == "User visited town number 79."
