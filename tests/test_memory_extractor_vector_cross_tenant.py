"""What one person says never touches, or is held back by, the memories of another.

The vector index is one collection for all accounts, without an owner in it.
"""
import asyncio

import pytest

from services.memory import memory_extractor
from src import event_bus, llm_core
from src.memory import MemoryManager


class Session:
    id = "chat-1"

    def __init__(self, owner, message):
        self.owner = owner
        self.history = [{"role": "user", "content": message}, {"role": "assistant", "content": "Noted."}]

    def get_context_messages(self):
        return self.history


class Vector:
    """Always finds the same memory, whoever asks."""
    healthy = True

    def __init__(self, match):
        self.match = match

    def search(self, query, k):
        return [{"memory_id": self.match, "score": 0.99}] if self.match else []

    def add(self, memory_id, text):
        pass


@pytest.fixture
def learn(monkeypatch, tmp_path):
    monkeypatch.setattr(event_bus, "fire_event", lambda *args, **kwargs: None)
    manager = MemoryManager(str(tmp_path))

    def run(rows, message, answer, *, owner="userB", match=None):
        async def model(*args, **kwargs):
            return answer
        monkeypatch.setattr(llm_core, "llm_call_async", model)
        manager.save(rows)
        asyncio.run(memory_extractor.extract_and_store(
            Session(owner, message), manager, Vector(match), endpoint_url="http://x", model="m"))
        return manager
    return run


def test_a_match_with_another_account_does_not_drop_the_fact(learn):
    manager = learn([{"id": "a1", "text": "I live in Lisbon", "owner": "userA"}], "My home is in Lisbon.",
                    '[{"text": "My home is in Lisbon", "evidence": "My home is in Lisbon", "replaces": 1}]', match="a1")

    assert [row["text"] for row in manager.load(owner="userB")] == ["My home is in Lisbon"]
    assert [row["text"] for row in manager.load(owner="userA")] == ["I live in Lisbon"]


def test_only_the_first_identity_facts_are_pinned(learn):
    rows = [{"id": f"seed-{number}", "text": f"Seed identity {number}", "owner": "userA", "category": "identity",
             "pinned": True} for number in range(5)]

    manager = learn(rows, "My role is architect.", '[{"text": "User works as an architect", "category": "identity", '
                    '"evidence": "My role is architect"}]', owner="userA")

    added = next(row for row in manager.load(owner="userA") if row["text"] == "User works as an architect")
    assert added["category"] == "identity"
    assert added.get("pinned") is not True
    assert added["session_id"] == "chat-1"


@pytest.mark.parametrize("match", [None, "legacy"])
def test_a_shared_old_memory_is_never_rewritten(learn, match):
    manager = learn([{"id": "legacy", "text": "Name is Alex", "owner": None}], "My name is Alex Morgan.",
                    '[{"text": "Name is Alex Morgan", "evidence": "My name is Alex Morgan"}]', match=match)

    assert {row["text"]: row.get("owner") for row in manager.load_all()} == {
        "Name is Alex": None, "Name is Alex Morgan": "userB"}
