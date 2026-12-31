"""Regression: auto memory extraction must survive a runtime vector-store
failure.

The vector index reports `.healthy` only at init time. If the embedding
backend dies later (OOM, model evicted, remote endpoint down), the `search` and
`add` calls raise. That must not cost the facts: the comparison by words still
works and they land in the JSON store.
"""

import asyncio
import tempfile

import src.llm_core
import src.event_bus
from src.memory import MemoryManager
from services.memory.memory_extractor import extract_and_store


class _FakeSession:
    """Minimal session: two-message history so extraction proceeds."""

    owner = "alice"
    session_id = "sess-1"

    def get_context_messages(self):
        return [
            {"role": "user", "content": "I live in Lisbon. I prefer tea over coffee."},
            {"role": "assistant", "content": "Noted."},
        ]


class _BrokenVectorStore:
    """Healthy at init, but every embedding-backed op raises at runtime."""

    healthy = True

    def search(self, query, k):
        raise RuntimeError("embedding backend unavailable")

    def add(self, memory_id, text):
        raise RuntimeError("embedding backend unavailable")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_extraction_persists_facts_when_vector_store_fails_at_runtime(monkeypatch):
    facts_json = (
        '[{"text": "Alice lives in Lisbon", "category": "fact", "evidence": "I live in Lisbon"}, '
        '{"text": "Alice prefers tea over coffee", "category": "preference", "evidence": "I prefer tea over coffee"}]'
    )

    async def _fake_llm(url, model, messages, **kwargs):
        return facts_json

    monkeypatch.setattr(src.llm_core, "llm_call_async", _fake_llm)
    # fire_event touches an async event loop / disk — neutralize it.
    monkeypatch.setattr(src.event_bus, "fire_event", lambda *a, **k: None)

    with tempfile.TemporaryDirectory() as data_dir:
        mgr = MemoryManager(data_dir)

        _run(extract_and_store(
            _FakeSession(),
            mgr,
            _BrokenVectorStore(),
            endpoint_url="http://x",
            model="m",
            headers=None,
        ))

        stored = mgr.load(owner="alice")
        texts = {e["text"] for e in stored}

    # The bug lost ALL of them (save() was never reached); both must survive.
    assert "Alice lives in Lisbon" in texts
    assert "Alice prefers tea over coffee" in texts


def test_the_model_sees_what_is_known_under_other_words(monkeypatch):
    """The index finds "home city" for "lives in". It shares its collection with
    every account, so a hit that belongs to somebody else is left out."""
    asked = []

    async def _fake_llm(url, model, messages, **kwargs):
        asked.append(messages[-1]["content"])
        return '[{"text": "Alice lives in Lisbon", "evidence": "I live in Lisbon", "replaces": 1}]'

    monkeypatch.setattr(src.llm_core, "llm_call_async", _fake_llm)
    monkeypatch.setattr(src.event_bus, "fire_event", lambda *a, **k: None)

    with tempfile.TemporaryDirectory() as data_dir:
        mgr = MemoryManager(data_dir)
        own = mgr.add_entry("Alice's residence: Lisbon", owner="alice")
        other = mgr.add_entry("Bob keeps a secret flat", owner="bob")
        mgr.save([own, other])

        class _Vector:
            healthy = True
            added = []

            def search(self, query, k):
                return [{"memory_id": other["id"], "score": 0.9}, {"memory_id": own["id"], "score": 0.8}]

            def add(self, memory_id, text):
                self.added.append((memory_id, text))

        _run(extract_and_store(_FakeSession(), mgr, _Vector(), endpoint_url="http://x", model="m"))

        assert "1. Alice's residence: Lisbon" in asked[0]
        assert "Bob" not in asked[0]
        assert [e["text"] for e in mgr.load(owner="alice")] == ["Alice lives in Lisbon"]
        assert _Vector.added == [(own["id"], "Alice lives in Lisbon")]
