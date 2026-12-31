"""The background tidy works on each owner alone and reports what it did."""
import json

import pytest

from src import constants, llm_core, task_endpoint
from src.builtin_actions import TaskNoop, action_consolidate_memory
from src.memory import MemoryManager


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(task_endpoint, "resolve_task_candidates", lambda **kwargs: [("http://llm", "model", {})])
    manager = MemoryManager(str(tmp_path))

    def fill(*rows):
        manager.save([{"id": identifier, "text": text, "category": "fact", **({"owner": owner} if owner else {})}
                      for identifier, owner, text in rows])
        return manager
    return fill


def _model(monkeypatch, answer):
    questions = []

    async def call(_candidates, messages, **kwargs):
        questions.append(messages[-1]["content"])
        return answer(messages[-1]["content"])

    monkeypatch.setattr(llm_core, "llm_call_async_with_fallback", call)
    return questions


@pytest.mark.asyncio
async def test_without_an_owner_each_owner_is_tidied_alone(monkeypatch, store):
    long_text = "Alice private project context. " + "Alice wrote it down for later. " * 90
    manager = store(("a1", "alice", long_text), ("a2", "alice", "Alice project context is private."),
                    ("b1", "bob", "Bob secret deployment note."), ("b2", "bob", "Bob secret deployment note duplicate."))
    questions = _model(monkeypatch, lambda question: json.dumps(
        {"merges": [{"keep": 1, "drop": [2], "text": "SHORTENED"}]} if "Alice" in question else {"merges": []}))

    message, ok = await action_consolidate_memory("")

    assert ok is True and message.startswith("Merged 2 of 4 memories")
    assert all(("Alice" in question) != ("Bob" in question) for question in questions)
    saved = {row["id"]: row["text"] for row in manager.load_all()}
    # The model saw only the beginning of the long text, so it stays as it is.
    assert saved == {"a1": long_text, "b2": "Bob secret deployment note duplicate."}


@pytest.mark.asyncio
async def test_one_owner_does_not_absorb_rows_without_an_owner(monkeypatch, store):
    manager = store(("a1", "alice", "Alice likes local models."), ("a2", "alice", "Alice likes local models."),
                    ("legacy", None, "Alice likes local models."), ("b1", "bob", "Bob likes hosted models."))
    monkeypatch.setattr(task_endpoint, "resolve_task_candidates", lambda **kwargs: [])

    message, ok = await action_consolidate_memory("alice")

    assert ok is True and message.startswith("Merged 1 of 2 memories")
    assert {(row["id"], row.get("owner")) for row in manager.load_all()} == {
        ("a1", "alice"), ("legacy", None), ("b1", "bob")}


@pytest.mark.asyncio
async def test_a_memory_the_model_leaves_out_is_kept(monkeypatch, store):
    manager = store(("a", "alice", "Likes dark roast coffee"), ("b", "alice", "Dark roast coffee is the favorite"),
                    ("c", "alice", "Lives in Cairo"))
    _model(monkeypatch, lambda question: '{"merges": [{"keep": 1, "drop": [2]}]}')

    message, ok = await action_consolidate_memory("alice")

    assert ok, message
    assert {row["id"] for row in manager.load_all()} == {"a", "c"}


@pytest.mark.asyncio
async def test_nothing_to_do_is_no_run(monkeypatch, store):
    store(("a", "alice", "Likes coffee"), ("b", "alice", "Lives in Cairo"))
    questions = _model(monkeypatch, lambda question: "")

    with pytest.raises(TaskNoop):
        await action_consolidate_memory("alice")

    assert questions == []


@pytest.mark.asyncio
async def test_unresolved_identities_are_reported_instead_of_no_duplicates(monkeypatch, store):
    manager = store(("a", "alice", "Likes coffee"), ("a", "bob", "Lives in Cairo"))
    questions = _model(monkeypatch, lambda question: "")
    message, ok = await action_consolidate_memory("alice")
    assert ok and "incomplete" in message
    assert len(manager.load_all()) == 2 and not questions
