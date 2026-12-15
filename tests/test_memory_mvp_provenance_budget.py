import asyncio
import json
from types import SimpleNamespace

import src.ai_interaction as ai_interaction
import routes.admin_wipe.admin_wipe_routes as admin_wipe_routes
from src.chat_processor import ChatProcessor
from src.memory import MemoryManager


class FakeVector:
    healthy = True

    def __init__(self):
        self.added = []
        self.removed = []

    def add(self, memory_id, text):
        self.added.append((memory_id, text))

    def remove(self, memory_id):
        self.removed.append(memory_id)


class FakeSession:
    owner = "alice"
    id = "sess-1"

    def __init__(self):
        self.messages = []

    def add_message(self, message):
        self.messages.append(message)


class Docs:
    rag_manager = None


def test_remember_supersedes_without_overwriting_history(tmp_path):
    manager = MemoryManager(str(tmp_path))
    vector = FakeVector()

    old, action = manager.remember(
        "My name is Alice",
        owner="alice",
        category="identity",
        vector=vector,
    )
    assert action == "add"

    new, action = manager.remember(
        "My name is Bob",
        owner="alice",
        category="identity",
        vector=vector,
    )
    assert action == "supersede"

    active = manager.load(owner="alice")
    assert [entry["text"] for entry in active] == ["My name is Bob"]
    assert active[0]["status"] == "active"

    all_rows = manager.load_all()
    old_row = next(entry for entry in all_rows if entry["id"] == old["id"])
    assert old_row["status"] == "superseded"
    assert old_row["invalid_at"]
    assert old_row["superseded_by"] == new["id"]
    assert vector.removed == [old["id"]]
    assert [row[0] for row in vector.added] == [old["id"], new["id"]]


def test_remember_same_slot_value_is_noop(tmp_path):
    manager = MemoryManager(str(tmp_path))
    first, _ = manager.remember("My name is Alice", owner="alice", category="identity")
    second, action = manager.remember("my name is alice", owner="alice", category="identity")

    assert action == "noop"
    assert second["id"] == first["id"]
    assert len(manager.load_all()) == 1
    assert second["last_confirmed_at"] >= first["last_confirmed_at"]


def test_inline_remember_uses_session_owner(tmp_path, monkeypatch):
    from src.chat_handler import ChatHandler

    manager = MemoryManager(str(tmp_path))
    monkeypatch.setattr(ai_interaction, "get_memory_vector", lambda: None)

    handler = ChatHandler.__new__(ChatHandler)
    handler.memory_manager = manager
    handler.session_manager = SimpleNamespace(save_sessions=lambda: None)
    session = FakeSession()

    response = asyncio.run(handler.handle_memory_command(session, "remember: I like tea"))

    assert "Saved to memory" in response
    stored = manager.load(owner="alice")
    assert len(stored) == 1
    assert stored[0]["text"] == "I like tea"
    assert stored[0]["owner"] == "alice"
    assert stored[0]["session_id"] == "sess-1"


def test_memory_context_is_truncated_and_token_budgeted():
    class Memory:
        def __init__(self, rows):
            self.rows = rows

        def load(self, owner=None):
            return list(self.rows)

        def increment_uses(self, ids):
            pass

    rows = [
        {
            "id": f"identity-{idx}",
            "text": "User identity " + ("very long detail " * 100),
            "category": "identity",
            "pinned": True,
            "timestamp": idx,
        }
        for idx in range(8)
    ]
    processor = ChatProcessor(memory_manager=Memory(rows), personal_docs_manager=Docs())

    processor.build_context_preface(
        message="Who is the user?",
        session=SimpleNamespace(),
        use_rag=False,
        use_memory=True,
    )

    assert processor._last_used_memories
    assert all(len(item["text"]) <= processor.MEMORY_ITEM_MAX_CHARS for item in processor._last_used_memories)
    assert sum(item["tokens"] for item in processor._last_used_memories) <= processor.MEMORY_CONTEXT_TOKEN_BUDGET


def test_memory_vector_store_writes_owner_metadata_and_clears_in_place(monkeypatch):
    from src.memory_vector import MemoryVectorStore
    from tests.helpers.embedding_lanes import FakeChroma, FakeEmbedder, patch_chroma

    fake = FakeChroma()
    patch_chroma(monkeypatch, fake)
    import src.embedding_lanes as lanes

    monkeypatch.setattr(lanes, "_build_custom_client", lambda: FakeEmbedder(768, "nomic", "http://embeddings/v1"))
    monkeypatch.setattr(lanes, "_build_fastembed_client", lambda: FakeEmbedder(384, "mini", "local://fastembed"))

    store = MemoryVectorStore("data")
    store.add(
        "mem-1",
        "Alice likes tea",
        metadata={"owner": "alice", "kind": "preference", "status": "active"},
    )

    for lane_name in ("odysseus_memories_custom", "odysseus_memories_fastembed"):
        metadata = fake.collections[lane_name].rows["mem-1"]["metadata"]
        assert metadata["owner"] == "alice"
        assert metadata["kind"] == "preference"
        assert metadata["status"] == "active"
        assert metadata["source"] == "memory"

    store.clear()

    assert store.count() == 0
    assert "odysseus_memories_custom" in fake.collections
    assert "odysseus_memories_fastembed" in fake.collections


def test_admin_memory_wipe_counts_json_store(tmp_path, monkeypatch):
    monkeypatch.setattr(admin_wipe_routes, "DATA_DIR", str(tmp_path))
    rows = [{"id": str(i), "text": f"memory {i}"} for i in range(3)]
    (tmp_path / "memory.json").write_text(json.dumps(rows), encoding="utf-8")

    count = admin_wipe_routes._wipe_memory_files()

    assert count == 3
    assert json.loads((tmp_path / "memory.json").read_text(encoding="utf-8")) == []


def test_changed_preference_sentiment_supersedes(tmp_path):
    manager = MemoryManager(str(tmp_path))

    first, action = manager.remember("I like coffee", owner="alice", category="preference")
    assert action == "add"

    second, action = manager.remember("I dislike coffee", owner="alice", category="preference")
    assert action == "supersede"

    active = manager.load(owner="alice")
    assert [entry["text"] for entry in active] == ["I dislike coffee"]
    old_row = next(entry for entry in manager.load_all() if entry["id"] == first["id"])
    assert old_row["status"] == "superseded"
    assert old_row["superseded_by"] == second["id"]


def test_home_and_live_location_phrases_share_a_slot(tmp_path):
    manager = MemoryManager(str(tmp_path))

    first, _ = manager.remember("My home is in Lisbon", owner="alice", category="contact")
    second, action = manager.remember("I live in Lisbon", owner="alice", category="contact")

    assert action == "noop"
    assert second["id"] == first["id"]


def test_negated_preference_supersedes_positive(tmp_path):
    manager = MemoryManager(str(tmp_path))

    first, _ = manager.remember("I like coffee", owner="alice", category="preference")
    second, action = manager.remember("I don't like coffee", owner="alice", category="preference")

    assert action == "supersede"
    assert [entry["text"] for entry in manager.load(owner="alice")] == ["I don't like coffee"]
    old_row = next(entry for entry in manager.load_all() if entry["id"] == first["id"])
    assert old_row["superseded_by"] == second["id"]
