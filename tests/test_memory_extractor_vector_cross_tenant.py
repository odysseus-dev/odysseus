"""Regression: auto-memory vector dedup must not drop a user's fact because it
matches ANOTHER tenant's memory.

`extract_and_store` dedups each extracted fact against the vector store first.
The vector store (`memory_vector`) is a single shared ChromaDB collection with
no owner in its metadata, so `find_similar` can return a memory_id belonging to
a different user. The old code `continue`d (skipped storing) on any vector hit
without checking ownership, so user B's freshly-extracted fact was silently
dropped when it was merely semantically similar to user A's memory. The text
dedup fallback right below is already owner-scoped; the vector path must be too.
"""
import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_extractor():
    # Load services/memory/memory_extractor.py directly by path so we don't
    # trigger services/__init__ (which imports the search stack and its heavy
    # optional deps). The module's only module-level imports are stdlib; its
    # src.llm_core / src.event_bus imports are lazy and stubbed/guarded.
    path = ROOT / "services" / "memory" / "memory_extractor.py"
    spec = importlib.util.spec_from_file_location("memory_extractor_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _install_llm_stub(monkeypatch, facts_json):
    mod = types.ModuleType("src.llm_core")

    async def llm_call_async(*a, **k):
        return facts_json

    mod.llm_call_async = llm_call_async
    # Use monkeypatch.setitem so sys.modules is restored at teardown. A raw
    # assignment here permanently replaced the real src.llm_core with this
    # stripped stub, leaking "My home is in Lisbon" (and hiding _detect_provider)
    # into every later-collected test that imports the real module.
    src_pkg = sys.modules.get("src") or types.ModuleType("src")
    monkeypatch.setitem(sys.modules, "src", src_pkg)
    monkeypatch.setitem(sys.modules, "src.llm_core", mod)


class FakeSession:
    def __init__(self, owner):
        self.owner = owner

    def get_context_messages(self):
        return [
            {"role": "user", "content": "My home is in Lisbon. My role is architect."},
            {"role": "assistant", "content": "Noted."},
        ]


class FakeMemoryManager:
    def __init__(self, rows):
        self.rows = list(rows)
        self._n = 0

    def load_all(self):
        return list(self.rows)

    def load_all_for_update(self):
        # Mirrors the real MemoryManager: extraction is a read-modify-write and
        # goes through the strict loader (#5673). A healthy store behaves the
        # same as load_all.
        return list(self.rows)

    def load(self, owner=None):
        return [r for r in self.rows if r.get("owner") == owner]

    def find_duplicates(self, text, subset):
        t = text.strip().lower()
        return [r for r in subset if r.get("text", "").strip().lower() == t]

    def add_entry(self, text, source="auto", category="fact", owner=None, **kwargs):
        self._n += 1
        entry = {"id": f"new-{self._n}", "text": text, "owner": owner,
                 "source": source, "category": category, **kwargs}
        self.rows.append(entry)
        return entry

    def save(self, rows):
        self.rows = list(rows)


class FakeVector:
    """Healthy vector store whose find_similar always matches user A's memory."""
    def __init__(self, match_id):
        self.healthy = True
        self._match_id = match_id

    def find_similar(self, text, threshold=0.92):
        return self._match_id


class NoMatchVector:
    healthy = True

    def find_similar(self, text, threshold=0.72):
        return None

    def add(self, memory_id, text):
        pass


def test_vector_match_from_other_tenant_does_not_drop_users_fact(monkeypatch):
    # User A already owns a semantically-similar memory.
    mm = FakeMemoryManager([
        {"id": "a1", "text": "I live in Lisbon", "owner": "userA"},
    ])
    # The vector store reports user B's new fact as a near-duplicate of a1.
    vec = FakeVector(match_id="a1")
    _install_llm_stub(monkeypatch, '[{"text":"My home is in Lisbon","evidence":"My home is in Lisbon"}]')

    memory_extractor = _load_extractor()

    asyncio.run(memory_extractor.extract_and_store(
        FakeSession(owner="userB"), mm, vec,
        endpoint_url="http://x", model="m",
    ))

    b_texts = {r["text"] for r in mm.load(owner="userB")}
    assert "My home is in Lisbon" in b_texts, (
        "User B's own extracted fact was dropped because the shared vector "
        "store matched user A's memory (cross-tenant dedup)."
    )


def test_identity_auto_pin_stops_after_first_five_for_owner(monkeypatch):
    mm = FakeMemoryManager([
        {
            "id": f"seed-{idx}",
            "text": f"Seed identity {idx}",
            "owner": "userA",
            "category": "identity",
            "pinned": True,
        }
        for idx in range(5)
    ])
    _install_llm_stub(
        monkeypatch,
        '[{"text": "User works as an architect", "category": "identity", "evidence": "My role is architect"}]',
    )

    memory_extractor = _load_extractor()

    asyncio.run(memory_extractor.extract_and_store(
        FakeSession(owner="userA"), mm, NoMatchVector(),
        endpoint_url="http://x", model="m",
    ))

    rows = mm.load(owner="userA")
    added = next(r for r in rows if r["text"] == "User works as an architect")
    assert added.get("category") == "identity"
    assert added.get("pinned") is not True
    assert sum(1 for r in rows if r.get("category") == "identity" and r.get("pinned")) == 5


@pytest.mark.parametrize('vector_match', [False, True])
def test_name_refinement_never_rewrites_shared_legacy_memory(monkeypatch, vector_match):
    class NameSession(FakeSession):
        def get_context_messages(self):
            return [{'role': 'user', 'content': 'My name is Alex Morgan.'},
                    {'role': 'assistant', 'content': 'Noted.'}]

    mm = FakeMemoryManager([
        {'id': 'legacy', 'text': 'Name is Alex', 'owner': None},
    ])
    _install_llm_stub(monkeypatch, '[{"text":"Name is Alex Morgan","evidence":"My name is Alex Morgan"}]')
    module = _load_extractor()
    vector = FakeVector('legacy') if vector_match else NoMatchVector()
    asyncio.run(module.extract_and_store(NameSession('userB'), mm, vector,
                                         endpoint_url='http://fixture', model='fixture'))
    assert next(row for row in mm.rows if row['id'] == 'legacy')['text'] == 'Name is Alex'
    assert any(row.get('owner') == 'userB' and row.get('text') == 'Name is Alex Morgan'
               for row in mm.rows)
