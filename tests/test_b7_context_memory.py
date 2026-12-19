"""tests/test_b7_context_memory.py

Comprehensive validation test suite for B7 Context Projection and Evolving Memory (D7/D8).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from typing import Any, Dict, List
import uuid

import pytest

from src.context_compactor import apply_compaction_state, maybe_compact
from src.context_projection import (
    ContextProjection,
    ContextProjector,
    NonDestructiveProjectionStore,
    ProjectionManifest,
    ProjectionSelectionReason,
    compute_source_digest,
)
from src.evolving_memory import (
    EvolvingMemoryStore,
    MemoryProvenance,
    MemoryRecallResult,
    MemoryScope,
    MemorySourceType,
    MemoryStatus,
    MemoryType,
    PrivacyManager,
    VersionedMemoryEntry,
)
from src.evolving_memory_provider import EvolvingMemoryProvider
from src.memory_provider import MemoryProviderRegistry, MemoryRecord, MemorySearchHit


# =============================================================================
# Mock / Test Fixtures
# =============================================================================

class MockSession:
    """Mock session preserving history without database."""

    def __init__(self, session_id: str = "sess_test", history: List[Any] = None):
        self.id = session_id
        self.history = list(history or [])
        self.preserve_raw_history = True
        self.active_projection = None


class MockVectorStore:
    """Mock vector index with controllable health, stale entries, and outages."""

    def __init__(self, healthy: bool = True):
        self.healthy = healthy
        self.entries: Dict[str, str] = {}  # id -> text

    def add(self, memory_id: str, text: str):
        if not self.healthy:
            raise RuntimeError("Vector store offline")
        self.entries[memory_id] = text

    def delete(self, memory_id: str):
        if not self.healthy:
            raise RuntimeError("Vector store offline")
        self.entries.pop(memory_id, None)

    def search(self, query: str, k: int = 5) -> List[Dict[str, Any]]:
        if not self.healthy:
            raise RuntimeError("Vector store outage")
        results = []
        q_lower = query.lower()
        for mid, text in self.entries.items():
            score = 0.9 if q_lower in text.lower() else 0.5
            results.append({"memory_id": mid, "text": text, "score": score})
        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:k]


@pytest.fixture
def temp_data_dir():
    d = tempfile.mkdtemp(prefix="test_b7_mem_")
    yield d
    shutil.rmtree(d, ignore_errors=True)


# =============================================================================
# 1. D7 Context Projection & History Preservation Tests
# =============================================================================

def test_source_history_preservation_during_projection():
    """Generating a bounded projection does not mutate or drop raw source records."""
    raw_messages = [
        {"role": "system", "content": "You are a helpful coding assistant."},
        {"role": "user", "content": "Analyze repo structure."},
        {"role": "assistant", "content": "Sure, inspecting files."},
        {"role": "tool", "name": "ls_tool", "content": "file1.py\nfile2.py"},
        {"role": "user", "content": "Now refactor file1.py."},
    ]
    raw_snapshot = json.dumps(raw_messages)

    projector = ContextProjector(context_budget=2048, reserve_tokens=256)
    projection = projector.project(raw_messages, session_id="sess_123")

    # Original records remain completely untouched and byte-identical
    assert json.dumps(raw_messages) == raw_snapshot
    assert len(raw_messages) == 5
    assert projection.manifest.source_message_count == 5
    assert len(projection.messages) >= 3


def test_deterministic_projection_manifest_and_staleness():
    """Projection manifest records exact source digest and detects any change in history."""
    raw_messages = [
        {"role": "system", "content": "System prompt anchor."},
        {"role": "user", "content": "First instruction."},
        {"role": "assistant", "content": "First answer."},
    ]
    projector = ContextProjector(context_budget=2048)
    proj1 = projector.project(raw_messages)
    proj2 = projector.project(raw_messages)

    # Determinism: same input produces exact same digest and token count
    assert proj1.manifest.source_digest == proj2.manifest.source_digest
    assert proj1.manifest.projected_tokens == proj2.manifest.projected_tokens
    assert not proj1.manifest.is_stale(raw_messages)

    # When history is extended with a new turn:
    updated_messages = list(raw_messages) + [{"role": "user", "content": "Second instruction."}]
    assert proj1.manifest.is_stale(updated_messages) is True


def test_hard_context_budget_and_bulky_tool_truncation():
    """Oversized tool outputs are truncated with persistent evidence handles under small budgets."""
    huge_tool_output = "Line data: " + ("x" * 5000)
    raw_messages = [
        {"role": "system", "content": "You are a concise model."},
        {"role": "user", "content": "Run bulky audit."},
        {"role": "assistant", "content": "Running..."},
        {"role": "tool", "name": "audit_runner", "tool_call_id": "call_987", "content": huge_tool_output},
        {"role": "user", "content": "What is the verdict?"},
    ]

    projector = ContextProjector(context_budget=1024, reserve_tokens=256, tool_output_max_tokens=200)
    projection = projector.project(raw_messages)

    # Budget strictly enforced
    assert projection.manifest.projected_tokens <= projector.effective_input_budget

    # Tool truncation record retained
    assert len(projection.manifest.truncated_tools) == 1
    trunc = projection.manifest.truncated_tools[0]
    assert trunc.call_id == "call_987"
    assert trunc.tool_name == "audit_runner"
    assert trunc.evidence_handle == ""
    assert trunc.projected_chars < trunc.original_chars

    # Missing durable evidence stays unknown rather than fabricating a handle.
    tool_msg = next(m for m in projection.messages if m.get("role") == "tool")
    assert "no evidence handle supplied" in tool_msg["content"]
    assert tool_msg["metadata"]["untrusted_context"] is True
    assert tool_msg["metadata"]["execution_authority"] is False


def test_untrusted_summary_metadata_and_authority_boundaries():
    """Compaction summaries are untrusted context and never hold execution authority."""
    raw_messages = [{"role": "system", "content": "Core instructions for this agent session."}]
    # Add turns with enough content to trigger summarization under budget
    for i in range(12):
        raw_messages.append({"role": "user", "content": f"User question {i}: Please explain step {i} in extensive detail with examples and architecture diagrams."})
        raw_messages.append({"role": "assistant", "content": f"Assistant response {i}: Here is the thorough explanation of step {i} including technical nuances."})
    raw_messages.append({"role": "user", "content": "Latest critical request"})

    projector = ContextProjector(context_budget=1024, reserve_tokens=256, compaction_trigger_ratio=0.5)
    projection = projector.project(raw_messages)

    # Summary manifest present
    assert projection.manifest.summary_manifest is not None
    sum_man = projection.manifest.summary_manifest
    assert sum_man.untrusted_context is True
    assert sum_man.execution_authority is False

    # Check the projected summary message itself
    summary_msg = next((m for m in projection.messages if (m.get("metadata") or {}).get("compacted")), None)
    assert summary_msg is not None
    meta = summary_msg["metadata"]
    assert meta["untrusted_context"] is True
    assert meta["execution_authority"] is False
    assert "Not Execution Authority" in summary_msg["content"]


def test_nondestructive_session_compaction():
    """Non-destructive compaction retains raw session messages without calling replace_messages."""
    session = MockSession(
        session_id="session_persist_check",
        history=[
            {"role": "system", "content": "Base system anchor."},
            {"role": "user", "content": "Task 1: do research"},
            {"role": "assistant", "content": "Completed task 1"},
            {"role": "user", "content": "Task 2: write report"},
            {"role": "assistant", "content": "Completed task 2"},
            {"role": "user", "content": "Task 3: review"},
        ],
    )
    raw_len_before = len(session.history)

    # Apply compaction in non-destructive mode
    state = {
        "summary": "Completed research and written report.",
        "split_point": 2,
        "system_msg_count": 1,
        "history_split_index": 3,
    }
    applied = apply_compaction_state(session, state, nondestructive=True)
    assert applied is True

    # Raw session history was NOT truncated or destroyed!
    assert len(session.history) == raw_len_before
    assert session.active_projection is not None
    assert session.active_projection["nondestructive"] is True
    assert session.active_projection["untrusted"] is True


# =============================================================================
# 2. D8 Evolving Personal Memory Lifecycle Tests
# =============================================================================

def test_memory_creation_with_rich_provenance(temp_data_dir):
    """Memory entries track user/project scope, source type, and confidence."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)

    entry = store.add_memory(
        text="User prefers spaces over tabs for Python projects",
        owner="alice",
        memory_type=MemoryType.PREFERENCE,
        scope=MemoryScope.USER,
        source_type=MemorySourceType.USER_EXPLICIT,
        confidence=1.0,
        session_id="sess_pref_1",
    )

    assert entry.id is not None
    assert entry.owner == "alice"
    assert entry.memory_type == MemoryType.PREFERENCE
    assert entry.version == 1
    assert entry.status == MemoryStatus.ACTIVE
    assert entry.provenance.source_type == MemorySourceType.USER_EXPLICIT
    assert entry.provenance.confidence == 1.0
    assert entry.provenance.source_session_id == "sess_pref_1"


def test_owner_and_project_isolation(temp_data_dir):
    """Strict owner and project boundaries: Alice cannot see Bob's memories or foreign projects."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)

    # Alice's memory
    store.add_memory(
        text="Alice's confidential API key pattern",
        owner="alice",
        memory_type=MemoryType.FACT,
    )
    # Bob's memory
    store.add_memory(
        text="Bob's secret server address",
        owner="bob",
        memory_type=MemoryType.FACT,
    )
    # Alice's project-specific memory
    store.add_memory(
        text="Project Pegasus uses Rust backend",
        owner="alice",
        memory_type=MemoryType.PROJECT,
        scope=MemoryScope.PROJECT,
        project_id="pegasus",
    )

    # Query as Bob
    bob_hits = store.recall("secret", owner="bob")
    assert all(h.entry.owner == "bob" for h in bob_hits)
    assert not any("Alice" in h.entry.text for h in bob_hits)

    # Query as Alice without project
    alice_general = store.recall("Pegasus", owner="alice")
    # Project-scoped memory without project_id specified is excluded
    assert not any(h.entry.project_id == "pegasus" for h in alice_general)

    # Query as Alice WITH project_id="pegasus"
    alice_pegasus = store.recall("Rust", owner="alice", project_id="pegasus")
    assert any(h.entry.project_id == "pegasus" for h in alice_pegasus)


def test_explicit_user_correction_supersedes_prior_memory(temp_data_dir):
    """User correction outranks weaker extraction and creates versioned supersession chain."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)

    # 1. Agent extracts inferred memory
    original = store.add_memory(
        text="User lives in Boston",
        owner="carol",
        memory_type=MemoryType.USER_PROFILE,
        source_type=MemorySourceType.AGENT_EXTRACTED,
        confidence=0.7,
    )
    orig_id = original.id
    assert original.version == 1

    # 2. User explicitly corrects the fact
    corrected = store.correct_memory(
        existing_id=orig_id,
        corrected_text="User lives in Seattle, not Boston",
        owner="carol",
        reason="Moved last month",
    )

    assert corrected.id != orig_id
    assert corrected.version == 2
    assert corrected.supersedes_id == orig_id
    assert corrected.provenance.source_type == MemorySourceType.USER_EXPLICIT
    assert corrected.provenance.confidence == 1.0

    # Original entry is now SUPERSEDED
    old_entry = store.get_entry(orig_id, owner="carol")
    assert old_entry.status == MemoryStatus.SUPERSEDED
    assert old_entry.superseded_by == corrected.id

    # Recall returns only the corrected active memory
    hits = store.recall("Where does user live", owner="carol")
    assert len(hits) == 1
    assert hits[0].entry.id == corrected.id
    assert "Seattle" in hits[0].entry.text


def test_contradiction_handling_without_silent_overwrite(temp_data_dir):
    """Competing contradictory claims are preserved and flagged as disputed."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)

    # Agent extracts claim 1
    mem1 = store.add_memory(
        text="The main database port is 5432",
        owner="dev_team",
        memory_type=MemoryType.FACT,
        source_type=MemorySourceType.AGENT_EXTRACTED,
        confidence=0.6,
    )
    # Agent extracts contradictory claim 2 from different doc
    mem2 = store.add_memory(
        text="The main database port is 6432",
        owner="dev_team",
        memory_type=MemoryType.FACT,
        source_type=MemorySourceType.AGENT_EXTRACTED,
        confidence=0.6,
    )

    # Record contradiction
    a, b = store.record_contradiction(
        mem1.id,
        mem2.id,
        reason="Incompatible port numbers reported across docs",
        owner="dev_team",
    )

    assert mem2.id in a.conflicting_ids
    assert mem1.id in b.conflicting_ids
    assert a.status == MemoryStatus.DISPUTED
    assert b.status == MemoryStatus.DISPUTED
    # Neither fact was silently deleted from the repository
    assert store.get_entry(mem1.id).text == "The main database port is 5432"
    assert store.get_entry(mem2.id).text == "The main database port is 6432"


def test_explicit_deletion_and_tombstoning(temp_data_dir):
    """Deleted memory is tombstoned and cannot be recalled or listed."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)

    entry = store.add_memory(
        text="Temporary password reset code: 123456",
        owner="alice",
        memory_type=MemoryType.FACT,
    )
    mid = entry.id

    # Delete
    deleted = store.delete_memory(mid, owner="alice", reason="Security cleanup")
    assert deleted is True

    # Deleted item is marked TOMBSTONED
    record = store.get_entry(mid, owner="alice")
    assert record.status == MemoryStatus.TOMBSTONED
    assert record.tombstone_info["deleted_by"] == "alice"

    # Recall returns nothing
    assert store.recall("Temporary password", owner="alice") == []

    # Listing excludes tombstone
    assert not any(e.id == mid for e in store.list_memories(owner="alice"))

    # Export excludes tombstone
    exported = store.export_memories(owner="alice")
    assert not any(e["id"] == mid for e in exported)


def test_unauthorized_deletion_rejected(temp_data_dir):
    """Owner boundary: Bob cannot delete Alice's memory."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    entry = store.add_memory(text="Alice's note", owner="alice")

    with pytest.raises(PermissionError):
        store.delete_memory(entry.id, owner="bob")

    # Entry remains ACTIVE
    assert store.get_entry(entry.id).status == MemoryStatus.ACTIVE


# =============================================================================
# 3. Degraded Retrieval, Vector Outage, and Stale Index Defense Tests
# =============================================================================

def test_stale_vector_index_cannot_resurrect_deleted_memory(temp_data_dir):
    """CRITICAL SECURITY: A stale vector index must not resurrect tombstoned memories."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    vector_mock = MockVectorStore(healthy=True)

    # 1. Add memory to store and vector index
    entry = store.add_memory(
        text="Sensitive private medical fact",
        owner="dan",
        memory_type=MemoryType.FACT,
    )
    vector_mock.add(entry.id, entry.text)

    # 2. Memory is deleted from primary store, but vector index fails to update (simulating index desync)
    store.delete_memory(entry.id, owner="dan")
    # Vector store still holds the stale entry!
    assert entry.id in vector_mock.entries

    # 3. Recall is executed with stale vector index present
    hits = store.recall("medical fact", owner="dan", vector_store=vector_mock)

    # Stale vector defense: Tombstoned entry was detected in primary store and discarded!
    assert hits == []
    assert not any(h.entry.id == entry.id for h in hits)


def test_stale_vector_index_cannot_leak_cross_tenant_memory(temp_data_dir):
    """A cross-tenant hit from a corrupt vector store is discarded by primary owner validation."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    vector_mock = MockVectorStore(healthy=True)

    # Alice creates a secret memory
    alice_mem = store.add_memory(text="Alice private diary", owner="alice")
    vector_mock.add(alice_mem.id, alice_mem.text)

    # Bob searches and vector mock returns Alice's memory ID
    bob_hits = store.recall("diary", owner="bob", vector_store=vector_mock)

    # Primary check blocks cross-tenant vector leak
    assert bob_hits == []


def test_graceful_fallback_to_local_keyword_during_vector_outage(temp_data_dir):
    """When vector store is offline/broken, system seamlessly falls back to 100% local keyword retrieval."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    broken_vector = MockVectorStore(healthy=False)

    store.add_memory(
        text="The Odysseus harness uses landlock for sandboxing",
        owner="engineer",
        memory_type=MemoryType.PROCEDURAL,
    )

    # Recall with completely broken vector store
    hits = store.recall(
        "sandboxing landlock",
        owner="engineer",
        vector_store=broken_vector,
    )

    assert len(hits) == 1
    assert hits[0].retrieval_lane == "local_keyword"
    assert "landlock" in hits[0].entry.text


def test_restart_and_persistence_integrity(temp_data_dir):
    """Memory entries and tombstones persist across store restart."""
    # Session 1: Create active memory, superseded memory, and tombstone
    store1 = EvolvingMemoryStore(data_dir=temp_data_dir)
    m1 = store1.add_memory("Persistent note 1", owner="user_1")
    m2 = store1.add_memory("Outdated note 2", owner="user_1")
    store1.correct_memory(m2.id, "Corrected note 2", owner="user_1")
    m3 = store1.add_memory("Note to be deleted", owner="user_1")
    store1.delete_memory(m3.id, owner="user_1")

    # Session 2: Fresh instance reloads from disk
    store2 = EvolvingMemoryStore(data_dir=temp_data_dir)

    # Verify m1 is active
    entry1 = store2.get_entry(m1.id)
    assert entry1 is not None
    assert entry1.status == MemoryStatus.ACTIVE

    # Verify m2 is superseded
    entry2 = store2.get_entry(m2.id)
    assert entry2.status == MemoryStatus.SUPERSEDED

    # Verify m3 is tombstoned and not recalled
    entry3 = store2.get_entry(m3.id)
    assert entry3.status == MemoryStatus.TOMBSTONED
    assert store2.recall("deleted", owner="user_1") == []


# =============================================================================
# 4. Privacy Policy Neutrality & Evolving Memory Provider Tests
# =============================================================================

def test_privacy_auto_learning_disabled_by_default():
    """Automatic learning is disabled by default; private mode halts extraction."""
    privacy = PrivacyManager()
    assert privacy.auto_learning_enabled is False
    assert privacy.can_extract("sess_norm") is False

    privacy.mark_private_session("sess_private")
    assert privacy.is_private_session("sess_private") is True
    assert privacy.can_extract("sess_private") is False


@pytest.mark.asyncio
async def test_evolving_memory_provider_integration(temp_data_dir):
    """EvolvingMemoryProvider implements MemoryProvider and integrates with provider registry."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    vector_mock = MockVectorStore(healthy=True)
    provider = EvolvingMemoryProvider(store=store, vector_store=vector_mock)

    # 1. remember
    record = await provider.remember(
        text="User likes dark themes",
        owner="tester",
        category="preference",
        source="user",
    )
    assert record.id is not None
    assert record.category == "preference"

    # 2. recall
    hits = await provider.recall("theme", owner="tester")
    assert len(hits) == 1
    assert hits[0].memory.text == "User likes dark themes"

    # 3. correct
    corrected = await provider.correct(
        memory_id=record.id,
        corrected_text="User strictly requires high contrast dark theme",
        owner="tester",
    )
    assert corrected.metadata["version"] == 2

    # 4. delete
    deleted = await provider.delete(corrected.id, owner="tester")
    assert deleted is True

    # After delete, recall returns nothing
    empty_hits = await provider.recall("theme", owner="tester")
    assert len(empty_hits) == 0

    # 5. Registry integration
    registry = MemoryProviderRegistry([provider])
    assert registry.get("evolving_memory") == provider
    schemas = registry.get_tool_schemas()
    assert any(s["function"]["name"] == "evolving_memory_recall" for s in schemas)


def test_digest_invalidation_on_db_id_and_provenance_change():
    """Authoritative DB ID and untrusted provenance changes invalidate projection manifest."""
    raw_messages = [
        {"role": "system", "content": "System prompt."},
        {"role": "user", "content": "Question", "metadata": {"_db_id": "row_101", "source": "user"}},
        {"role": "assistant", "content": "Answer", "metadata": {"_db_id": "row_102"}},
    ]
    projector = ContextProjector(context_budget=2048)
    projection = projector.project(raw_messages, session_id="sess_auth_test")

    # 1. Base check
    assert not projection.manifest.is_stale(raw_messages, session_id="sess_auth_test")
    assert "row_101" in projection.manifest.source_message_ids

    # 2. Modify _db_id -> projection must be detected as stale!
    altered_db_id = [
        raw_messages[0],
        {"role": "user", "content": "Question", "metadata": {"_db_id": "row_999", "source": "user"}},
        raw_messages[2],
    ]
    assert projection.manifest.is_stale(altered_db_id, session_id="sess_auth_test") is True

    # 3. Add external_untrusted_context -> projection must be detected as stale!
    altered_provenance = [
        raw_messages[0],
        raw_messages[1],
        {
            "role": "assistant",
            "content": "Answer",
            "metadata": {"_db_id": "row_102", "external_untrusted_context": True},
        },
    ]
    assert projection.manifest.is_stale(altered_provenance, session_id="sess_auth_test") is True


def test_summary_manifest_from_dict_cannot_deserialize_execution_authority():
    """Security invariant: SummaryManifest deserialization forces execution_authority=False."""
    from src.context_projection import SummaryManifest

    malicious_serialized = {
        "summary_id": "sum_test_malicious",
        "summarized_message_ids": ["msg_1", "msg_2"],
        "summarized_range": [0, 1],
        "summary_tokens": 50,
        "untrusted_context": False,       # Attempt to claim trusted
        "execution_authority": True,      # Attempt to claim execution authority
    }
    manifest = SummaryManifest.from_dict(malicious_serialized)

    assert manifest.execution_authority is False
    assert manifest.untrusted_context is True


def test_evolving_memory_failed_persistence_preserves_in_memory_state(temp_data_dir, monkeypatch):
    """Failed write recovery: in-memory state never diverges from disk when persistence fails."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    mem = store.add_memory("Initial valid memory", owner="tester")
    initial_count = len(store._memories)

    # Simulate atomic write failure on subsequent add
    def failing_write(*args, **kwargs):
        raise OSError("Disk quota exceeded or hardware write fault")

    monkeypatch.setattr(store, "_atomic_write_store", failing_write)

    # Attempting to add memory must raise and leave in-memory state unchanged
    from src.memory import MemoryStoreUnreadable
    with pytest.raises(OSError):
        store.add_memory("Should fail to persist", owner="tester")

    assert len(store._memories) == initial_count
    assert not any("Should fail" in m.text for m in store._memories.values())

    # Attempting to delete must also raise and not tombstone in-memory
    with pytest.raises(OSError):
        store.delete_memory(mem.id, owner="tester")

    assert store.get_entry(mem.id).status == MemoryStatus.ACTIVE


@pytest.mark.asyncio
async def test_evolving_memory_provider_rejects_model_owner_spoofing(temp_data_dir):
    """Model arguments cannot choose or spoof acting owner; mismatch raises PermissionError."""
    store = EvolvingMemoryStore(data_dir=temp_data_dir)
    store.add_memory("Bob's secret plans", owner="bob")

    # Provider bound to authenticated user "alice"
    provider = EvolvingMemoryProvider(store=store, authorized_owner="alice")

    # Model attempts tool call claiming owner="bob"
    with pytest.raises(PermissionError) as exc_info:
        await provider.handle_tool_call(
            "evolving_memory_recall",
            {"query": "secret", "owner": "bob"},
        )
    assert "conflicts with authorized owner" in str(exc_info.value)

    # Call with matching or omitted owner succeeds for authorized user
    res = await provider.handle_tool_call("evolving_memory_recall", {"query": "secret"})
    assert res == []  # Alice has no secrets matching query; cannot see Bob's


def test_tool_call_group_preservation_across_split():
    """Verify tool call assistant turn and matching role: tool responses are not severed across compaction split."""
    projector = ContextProjector(
        context_budget=600,
        reserve_tokens=50,
        min_recent_turns=2,
        compaction_trigger_ratio=0.5,
    )

    raw_messages = [
        {"role": "system", "content": "System prompt anchor."},
        {"role": "user", "content": "Please query the database for records."},
        {
            "role": "assistant",
            "content": "Querying records now...",
            "tool_calls": [
                {
                    "id": "call_db_1",
                    "type": "function",
                    "function": {"name": "query_db", "arguments": '{"table": "users"}'},
                }
            ],
        },
        {
            "role": "tool",
            "name": "query_db",
            "tool_call_id": "call_db_1",
            "content": "Result 1: alice, bob, charlie.",
        },
        {"role": "assistant", "content": "Found 3 users. Now querying logs..."},
        {
            "role": "assistant",
            "content": "Querying logs...",
            "tool_calls": [
                {
                    "id": "call_logs_2",
                    "type": "function",
                    "function": {"name": "query_logs", "arguments": '{"user": "alice"}'},
                }
            ],
        },
        {
            "role": "tool",
            "name": "query_logs",
            "tool_call_id": "call_logs_2",
            "content": "Result 2: Login success at 10:00 UTC.",
        },
        {"role": "assistant", "content": "Logs confirmed login at 10:00 UTC."},
        {"role": "user", "content": "What is the final status of alice?"},
    ]

    projection = projector.project(raw_messages, session_id="test_tool_group_sess")
    assert projection.messages

    # Verify that in projected messages, any assistant message with tool_calls is followed
    # by its corresponding tool result message, never isolated across compaction split.
    for idx, msg in enumerate(projection.messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            expected_call_id = msg["tool_calls"][0]["id"]
            assert idx + 1 < len(projection.messages), "Tool call message isolated at end of projection"
            next_msg = projection.messages[idx + 1]
            assert next_msg.get("role") == "tool"
            assert next_msg.get("tool_call_id") == expected_call_id
        elif msg.get("role") == "tool":
            assert idx > 0, "Tool response message has no preceding assistant tool call"
            prev_msg = projection.messages[idx - 1]
            assert prev_msg.get("role") == "assistant"
            assert prev_msg.get("tool_calls")


def test_hard_budget_oversized_system_prefix_guarantee():
    """System prefix larger than context budget must be clamped to guarantee budget limit with explicit disposition."""
    # System prompt alone has ~1200 tokens
    huge_system = "You are an AI assistant bound by comprehensive system directives. " * 120
    user_prompt = "Tell me the status of the job in short terms."

    projector = ContextProjector(
        context_budget=300,
        reserve_tokens=50,  # effective budget = 250
        compaction_trigger_ratio=0.7,
    )

    raw_messages = [
        {"role": "system", "content": huge_system, "metadata": {"_db_id": "sys_msg_1"}},
        {"role": "user", "content": user_prompt, "metadata": {"_db_id": "usr_msg_2"}},
    ]

    projection = projector.project(raw_messages, session_id="sess_oversized_prefix")

    # Invariant: projected tokens must strictly be <= effective budget
    assert projection.token_estimate <= projector.effective_input_budget
    assert projection.manifest.projected_tokens <= projector.effective_input_budget
    assert projection.manifest.budget_disposition == "oversized_system_prefix_clamped"

    # Verify both system and user messages are retained (clamped to fit)
    roles = [m.get("role") for m in projection.messages]
    assert "system" in roles
    assert "user" in roles


def test_source_reference_v1_contract_and_digest():
    """SourceReferenceV1 instances from Agent A durability contract are recognized and affect digest staleness."""
    from src.context_projection import (
        SourceReferenceV1,
        compute_source_digest,
        extract_message_id,
    )

    sr1 = SourceReferenceV1(
        owner="test_owner",
        session_id="sess_contract_1",
        message_id="msg_persisted_42",
        revision=1,
        content_digest="sha256:abc123456789",
        provenance={"channel": "web_chat", "actor": "user"},
        format_version=1,
    )

    # Message ID extraction recognizes durable message_id from contract
    extracted_id = extract_message_id(sr1, 0)
    assert extracted_id == "msg_persisted_42"

    # Digest computation incorporates contract fields
    digest_rev1 = compute_source_digest([sr1], session_id="sess_contract_1", owner="test_owner", revision=1)
    assert isinstance(digest_rev1, str) and len(digest_rev1) == 64

    # Revision change produces distinct digest (invalidation)
    sr2 = SourceReferenceV1(
        owner="test_owner",
        session_id="sess_contract_1",
        message_id="msg_persisted_42",
        revision=2,
        content_digest="sha256:def987654321",
        provenance={"channel": "web_chat", "actor": "user"},
        format_version=1,
    )
    digest_rev2 = compute_source_digest([sr2], session_id="sess_contract_1", owner="test_owner", revision=2)
    assert digest_rev1 != digest_rev2

    # Manifest staleness check using contract items
    manifest = ProjectionManifest(
        projection_id="proj_contract_test",
        session_id="sess_contract_1",
        created_at=time.time(),
        source_message_count=1,
        source_message_ids=["msg_persisted_42"],
        source_digest=digest_rev1,
        projected_message_count=1,
        allocated_budget=2048,
        projected_tokens=50,
    )

    assert not manifest.is_stale([sr1], session_id="sess_contract_1", owner="test_owner", revision=1)
    assert manifest.is_stale([sr2], session_id="sess_contract_1", owner="test_owner", revision=2)


def test_two_store_instances_concurrent_reloads(temp_data_dir):
    """Two store instances over the same directory reload and reconcile state without corruption."""
    store1 = EvolvingMemoryStore(data_dir=temp_data_dir)
    mem1 = store1.add_memory("Fact recorded by instance 1", owner="alice")

    store2 = EvolvingMemoryStore(data_dir=temp_data_dir)
    mems_instance2 = store2.list_memories(owner="alice")
    assert len(mems_instance2) == 1
    assert mems_instance2[0].id == mem1.id

    # Instance 2 writes a new memory
    mem2 = store2.add_memory("Fact recorded by instance 2", owner="alice")

    # Instance 1 reloads durable state
    store1.reload()
    mems_instance1 = store1.list_memories(owner="alice")
    assert len(mems_instance1) == 2
    ids = {m.id for m in mems_instance1}
    assert mem1.id in ids and mem2.id in ids


def test_source_deletion_invalidation():
    """Deleting or altering messages in the source sequence invalidates the projection manifest."""
    msgs = [
        {"role": "system", "content": "System prompt."},
        {"role": "user", "content": "Question 1", "metadata": {"_db_id": "m1"}},
        {"role": "assistant", "content": "Answer 1", "metadata": {"_db_id": "m2"}},
        {"role": "user", "content": "Question 2", "metadata": {"_db_id": "m3"}},
    ]

    projector = ContextProjector(context_budget=2048)
    projection = projector.project(msgs, session_id="sess_deletion")
    assert not projection.manifest.is_stale(msgs, session_id="sess_deletion")

    # Simulate deletion of message m2
    msgs_after_deletion = [m for m in msgs if (m.get("metadata") or {}).get("_db_id") != "m2"]
    assert projection.manifest.is_stale(msgs_after_deletion, session_id="sess_deletion")


