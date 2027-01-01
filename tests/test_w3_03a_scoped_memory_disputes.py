"""Qualification for owner and project boundaries on evolving memory disputes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from src import evolving_memory
from src.agent_runtime.project_authority import (
    Conflict,
    add_project_member,
    bind_session_project,
    create_project,
    revoke_project_member,
    verify_project_membership,
)
from src.evolving_memory import EvolvingMemoryStore, MemoryScope, MemorySourceType, MemoryStatus
from src.evolving_memory_provider import EvolvingMemoryProvider
from src.memory import MemoryStoreUnreadable


@pytest.fixture
def project_authority(tmp_path):
    with closing(sqlite3.connect(tmp_path / "projects.sqlite")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, owner TEXT NOT NULL)")
        create_project(db, "p1", "admin", "Same project label")
        create_project(db, "p2", "admin", "Same project label")
        sessions = {("alice", "p1"): "s1", ("alice", "p2"): "s2", ("bob", "p1"): "s3"}
        for (owner, project), session in sessions.items():
            add_project_member(db, project, owner)
            db.execute("INSERT INTO sessions VALUES (?, ?)", (session, owner))
            bind_session_project(db, session, project, owner)
        db.commit()

        def verify(owner, project):
            try:
                binding = verify_project_membership(db, owner, project, sessions.get((owner, project)))
            except Conflict:
                return False
            return binding.session_id is not None

        yield db, verify


def add_claim(store, text, project=None, *, owner="alice", **fields):
    scope = MemoryScope.USER if project is None else MemoryScope.PROJECT
    return store.add_memory(text, owner, scope=scope, project_id=project, **fields)


class StaleIndex:
    healthy = True

    def __init__(self, *ids):
        self.ids = ids
        self.queries = []
        self.deletes = []

    def search(self, query, k):
        self.queries.append(query)
        return [{"memory_id": entry_id, "text": "untrusted vector payload", "score": 1}
                for entry_id in self.ids[:k]]

    def add(self, memory_id, text):
        pass

    def delete(self, memory_id):
        self.deletes.append(memory_id)


@pytest.mark.parametrize("other_owner,other_project", [
    ("alice", "p2"), ("alice", None), ("bob", "p1"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_contradiction_denies_cross_scope_pairs_without_mutation(tmp_path, other_owner, other_project, reverse):
    writer = EvolvingMemoryStore(str(tmp_path))
    first = add_claim(writer, "explicit claim", "p1", session_id="s1", message_id=17)
    stale = EvolvingMemoryStore(str(tmp_path))
    second = add_claim(writer, "extracted claim", other_project, owner=other_owner,
                       source_type=MemorySourceType.AGENT_EXTRACTED, confidence=0.9)
    path = Path(writer.storage_path)
    before = path.read_bytes()
    left, right = (second, first) if reverse else (first, second)

    with pytest.raises(PermissionError):
        stale.record_contradiction(left.id, right.id, "do not cross scopes", owner="alice")

    assert path.read_bytes() == before
    assert stale.get_entry(first.id) == first
    assert stale.get_entry(second.id) == second


@pytest.mark.asyncio
async def test_scoped_reads_and_duplicate_remember_project_historical_disputes(tmp_path, project_authority):
    db, verify = project_authority
    store = EvolvingMemoryStore(str(tmp_path))
    first = add_claim(store, "release color teal", "p1", session_id="s1", message_id=17, action_id="a1")
    local = add_claim(store, "release color green", "p1", source_type=MemorySourceType.AGENT_EXTRACTED)
    other_project = add_claim(store, "release color blue", "p2")
    other_owner = add_claim(store, "release color red", "p1", owner="bob")
    personal = add_claim(store, "release color grey")
    first, local = store.record_contradiction(first.id, local.id, "same-project dispute", owner="alice")

    # Seed an envelope a prior writer could read, with unsupported historical relationships.
    path = Path(store.storage_path)
    historical = [other_project.id, local.id, other_owner.id, personal.id, "missing-target"]
    envelope = json.loads(path.read_bytes())
    for entry in envelope["entries"]:
        if entry["id"] == first.id:
            entry["conflicting_ids"] = historical
        elif entry["id"] == personal.id:
            entry["conflicting_ids"] = [first.id]
    path.write_text(json.dumps(envelope), encoding="utf-8")
    before_reads = path.read_bytes()

    reopened = EvolvingMemoryStore(str(tmp_path))
    index = StaleIndex(other_project.id, other_owner.id, local.id, first.id)
    base = EvolvingMemoryProvider(reopened, index)
    project = base.for_scope("alice", project_id="p1", verify_project=verify)
    lexical = EvolvingMemoryProvider(reopened).for_scope("alice", project_id="p1", verify_project=verify)

    listed = {record.id: record for record in await project.list_memories()}
    assert set(listed) == {first.id, personal.id}
    assert "conflicting_ids" not in listed[personal.id].metadata
    assert "conflicting_ids" not in (await base.for_scope("alice").list_memories())[0].metadata
    vec = {hit.memory.id: hit.memory for hit in await project.recall("release color")}
    key = {hit.memory.id: hit.memory for hit in await lexical.recall("release color")}
    assert set(vec) == set(key) == set(listed)
    assert path.read_bytes() == before_reads

    remembered = await project.remember(first.text, metadata={"project_id": "p1"})
    for record in (listed[first.id], vec[first.id], key[first.id], remembered):
        assert (record.id, record.owner, record.text, record.session_id) == (first.id, "alice", first.text, "s1")
        assert record.metadata["conflicting_ids"] == [local.id]
        assert record.metadata["provenance"] == first.provenance.to_dict()
        assert record.metadata["untrusted_context"] is True
        assert record.metadata["execution_authority"] is False

    listed[first.id].metadata["conflicting_ids"].append("caller-change")
    reread = {record.id: record for record in await project.list_memories()}
    assert reread[first.id].metadata["conflicting_ids"] == [local.id]
    legacy = {record.id: record for record in await base.for_owner("alice").list_memories()}
    assert legacy[first.id].metadata["conflicting_ids"] == historical
    persisted = EvolvingMemoryStore(str(tmp_path)).get_entry(first.id)
    assert persisted.conflicting_ids == historical and persisted.uses == first.uses + 1

    revoke_project_member(db, "p1", "alice")
    db.commit()
    queries = list(index.queries)
    with pytest.raises(PermissionError, match="unavailable or revoked"):
        await project.recall("release color")
    assert index.queries == queries


@pytest.mark.asyncio
async def test_scoped_metadata_cannot_supply_dispute_ids_after_write_or_correction(tmp_path, project_authority):
    _, verify = project_authority
    store = EvolvingMemoryStore(str(tmp_path))
    foreign = add_claim(store, "foreign record", "p2")
    provider = EvolvingMemoryProvider(store).for_scope("alice", project_id="p1", verify_project=verify)
    saved = await provider.remember("release color teal", metadata={
        "project_id": "p1",
        "conflicting_ids": [foreign.id],
        "note": "caller metadata is preserved",
    })
    corrected = await provider.correct(saved.id, "release color green")
    for record in (saved, corrected, *(await provider.list_memories())):
        assert "conflicting_ids" not in record.metadata
        assert record.metadata["note"] == "caller metadata is preserved"
    assert corrected.metadata["supersedes_id"] == saved.id
    assert corrected.metadata["provenance"]["source_message_id"] is None

    reopened = EvolvingMemoryStore(str(tmp_path))
    reread = EvolvingMemoryProvider(reopened).for_scope("alice", project_id="p1", verify_project=verify)
    hits = await reread.recall("release color")
    assert [hit.memory.id for hit in hits] == [corrected.id]
    assert "conflicting_ids" not in hits[0].memory.metadata
    assert reopened.get_entry(saved.id).superseded_by == corrected.id
    assert reopened.get_entry(foreign.id) == foreign


@pytest.mark.asyncio
async def test_same_project_dispute_keeps_provenance_and_atomicity_across_correction_and_deletion(
    tmp_path, project_authority, monkeypatch,
):
    _, verify = project_authority
    store = EvolvingMemoryStore(str(tmp_path))
    explicit = add_claim(store, "release color teal", "p1", session_id="s1", message_id=17)
    extracted = add_claim(store, "release color green", "p1", source_type=MemorySourceType.AGENT_EXTRACTED,
                          confidence=0.9, session_id="s1", message_id=18)
    path = Path(store.storage_path)
    before = path.read_bytes()

    def fail_replace(*args):
        raise OSError("pre-replace dispute failure")

    with monkeypatch.context() as patch:
        patch.setattr(evolving_memory.os, "replace", fail_replace)
        with pytest.raises(MemoryStoreUnreadable, match="pre-replace dispute failure"):
            store.record_contradiction(explicit.id, extracted.id, "same-project dispute", owner="alice")
    assert path.read_bytes() == before
    assert store.get_entry(explicit.id) == explicit and store.get_entry(extracted.id) == extracted
    assert not list(path.parent.glob(path.name + ".tmp.*"))

    explicit_after, disputed = store.record_contradiction(explicit.id, extracted.id, "same-project dispute", owner="alice")
    assert explicit_after.status is MemoryStatus.ACTIVE
    assert explicit_after.provenance == explicit.provenance
    assert explicit_after.conflicting_ids == [extracted.id]
    assert disputed.status is MemoryStatus.DISPUTED and disputed.conflicting_ids == [explicit.id]
    assert disputed.provenance.source_message_id == extracted.provenance.source_message_id
    assert disputed.provenance.confidence == 0.3

    reopened = EvolvingMemoryStore(str(tmp_path))
    index = StaleIndex(explicit.id, extracted.id)
    provider = EvolvingMemoryProvider(reopened, index).for_scope("alice", project_id="p1", verify_project=verify)
    assert (await provider.list_memories())[0].metadata["conflicting_ids"] == [extracted.id]
    corrected = await provider.correct(explicit.id, "release color amber")
    assert corrected.metadata["supersedes_id"] == explicit.id
    assert [hit.memory.id for hit in await provider.recall("release color")] == [corrected.id]
    assert await provider.delete(corrected.id)
    assert set(index.deletes) == {explicit.id, corrected.id}
    assert await provider.recall("release color") == []

    reloaded = EvolvingMemoryStore(str(tmp_path))
    assert reloaded.get_entry(extracted.id) == disputed
    parent, child = reloaded.get_entry(explicit.id), reloaded.get_entry(corrected.id)
    assert parent.superseded_by == child.id and child.supersedes_id == parent.id
    assert all(entry.status is MemoryStatus.TOMBSTONED and not entry.text for entry in (parent, child))


def test_scoped_recall_across_concurrent_dispute_observes_complete_snapshots(tmp_path):
    writer = EvolvingMemoryStore(str(tmp_path))
    first = add_claim(writer, "release color teal")
    second = add_claim(writer, "release color green", source_type=MemorySourceType.AGENT_EXTRACTED)
    reader = EvolvingMemoryStore(str(tmp_path))
    reading, committed = Event(), Event()

    class PausedIndex(StaleIndex):
        def search(self, query, k):
            reading.set()
            assert committed.wait(timeout=5)
            return super().search(query, k)

    provider = EvolvingMemoryProvider(reader, PausedIndex(first.id, second.id)).for_scope("alice")
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(lambda: asyncio.run(provider.recall("release color")))
        try:
            assert reading.wait(timeout=5)
            writer.record_contradiction(first.id, second.id, "concurrent dispute", owner="alice")
        finally:
            committed.set()
        before = {hit.memory.id: hit.memory for hit in pending.result(timeout=5)}

    assert set(before) == {first.id, second.id}
    assert all("conflicting_ids" not in record.metadata for record in before.values())
    after = asyncio.run(provider.recall("release color"))
    assert [hit.memory.id for hit in after] == [first.id]
    assert after[0].memory.metadata["conflicting_ids"] == [second.id]
