"""Regression tests for plural/singular memory retrieval and manage_memory search (#7482)."""
import asyncio
from types import SimpleNamespace

import pytest

import src.ai_interaction as ai_interaction
from src.chat_processor import ChatProcessor
from src.memory import MemoryManager


PROJECT_MEMORIES = [
    {"id": f"proj-{i}", "text": f"The {name} project covers module {i}.", "category": "fact", "timestamp": 100 + i}
    for i, name in enumerate(["Apollo", "Beacon", "Cobalt", "Delta", "Echo", "Falcon"])
]


def test_hybrid_retrieve_returns_singular_project_memories_when_all_entries_share_topic():
    """#7482 reproduce case: 5+ singular 'project' memories queried with 'what are my projects'."""
    processor = ChatProcessor(None, None)
    found = processor._hybrid_retrieve("what are my projects", PROJECT_MEMORIES, k=5)
    assert len(found) == 5
    assert all("project" in item["text"].lower() for item in found)


def test_hybrid_retrieve_still_ranks_specific_term_above_shared_topic():
    processor = ChatProcessor(None, None)
    found = processor._hybrid_retrieve("what are my Cobalt projects", PROJECT_MEMORIES, k=5)
    assert found[0]["id"] == "proj-2"


@pytest.mark.parametrize(
    "query,memory_text",
    [
        ("what are my projects", "The Apollo project covers lunar robotics"),
        ("list my project", "User leads two open-source projects"),
        ("show my tasks", "Finish quarterly tax task by Friday"),
        ("storage boxes", "Archive box is in the attic"),
        ("outline my theses", "User is writing a thesis on coral reefs"),
    ],
)
def test_memory_manager_get_relevant_memories_matches_plural_and_singular(tmp_path, query, memory_text):
    manager = MemoryManager(str(tmp_path))
    target = {"id": "m1", "text": memory_text}
    unrelated = {"id": "m2", "text": "Preferred editor theme is Solarized Dark"}
    results = manager.get_relevant_memories(query, [unrelated, target])
    assert results == [target]


def test_manage_memory_search_plural_matches_singular_entries(tmp_path, monkeypatch):
    manager = MemoryManager(str(tmp_path))
    monkeypatch.setattr(ai_interaction, "_memory_manager", manager)
    monkeypatch.setattr(ai_interaction, "_memory_vector", None)
    for item in PROJECT_MEMORIES:
        asyncio.run(ai_interaction.do_manage_memory(f"add\n{item['text']}\nfact", owner="alice"))

    singular = asyncio.run(ai_interaction.do_manage_memory("search\nproject", owner="alice"))
    plural = asyncio.run(ai_interaction.do_manage_memory("search\nwhat are my projects", owner="alice"))

    for name in ("Apollo", "Beacon", "Cobalt", "Delta", "Echo", "Falcon"):
        assert name in singular["results"]
        assert name in plural["results"]


def test_manage_memory_lexical_fallback_handles_plurals_without_vector_method(monkeypatch):
    """Even when _memory_manager lacks get_relevant_memories, lexical fallback matches plurals."""
    entries = [
        {"id": "p1", "text": "The Orion project tracks satellite telemetry", "category": "fact", "owner": "alice"},
        {"id": "p2", "text": "User drinks espresso in the morning", "category": "preference", "owner": "alice"},
    ]
    stub_manager = SimpleNamespace(load=lambda owner=None: [e for e in entries if e["owner"] == owner])
    monkeypatch.setattr(ai_interaction, "_memory_manager", stub_manager)

    res = asyncio.run(ai_interaction.do_manage_memory("search\nmy projects", owner="alice"))
    assert "Orion project" in res["results"]
    assert "espresso" not in res["results"]
