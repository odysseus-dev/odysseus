import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from src import evolving_memory
from src.evolving_memory import EvolvingMemoryStore, MemoryScope, MemoryStatus
from src.evolving_memory_provider import EvolvingMemoryProvider
from src.memory import MemoryStoreUnreadable


QUERY = "scope fixture phrase"


class DerivedIndex:
    healthy = True

    def __init__(self, hit_ids=()):
        self.hits = list(hit_ids)
        self.adds = []
        self.deletes = []
        self.fail = False

    def search(self, query, k):
        return [{"memory_id": memory_id, "text": "untrusted stale index payload", "score": 1.0}
                for memory_id in self.hits[:k]]

    def add(self, memory_id, text):
        self.adds.append((memory_id, text))
        if self.fail:
            raise OSError("index add unavailable")

    def delete(self, memory_id):
        self.deletes.append(memory_id)
        if self.fail:
            raise OSError("index purge unavailable")
        self.hits = [hit for hit in self.hits if hit != memory_id]


@pytest.fixture
def legacy_store(tmp_path):
    memory_path = tmp_path / "memory.json"
    memory_path.write_text(json.dumps([
        {"id": "ownerless", "text": QUERY},
        {"id": "historical-global", "owner": "alice", "text": QUERY + " global"},
        {"id": "historical-session", "owner": "alice", "text": QUERY + " session"},
        {"id": "personal", "owner": "alice", "text": QUERY + " personal"},
    ]), encoding="utf-8")
    store = EvolvingMemoryStore(str(tmp_path))
    alternate = store.add_memory(QUERY + " alternate", "alice", scope=MemoryScope.PROJECT, project_id="p2")
    other_owner = store.add_memory(QUERY + " other owner", "bob", scope=MemoryScope.PROJECT, project_id="p1")
    current = store.add_memory(QUERY + " current", "alice", scope=MemoryScope.PROJECT, project_id="p1")
    assert store.migrate_legacy_file() == 4
    # Model two historical scopes that the accepted JSON loader can still read.
    path = Path(store.storage_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["generation"]
    for entry in data["entries"]:
        if entry["id"] in ("historical-global", "historical-session"):
            entry["scope"] = entry["id"].split("-")[1]
    path.write_text(json.dumps(data), encoding="utf-8")
    return EvolvingMemoryStore(str(tmp_path)), current.id, alternate.id, other_owner.id


def record_ids(records):
    return {record.id for record in records}


def hit_ids(hits):
    return {hit.memory.id for hit in hits}


@pytest.mark.asyncio
async def test_scoped_reads_filter_primary_and_derived_before_limits(legacy_store):
    store, current, alternate, other_owner = legacy_store
    index = DerivedIndex([alternate, other_owner, "historical-global", "historical-session", "orphan", current])
    base = EvolvingMemoryProvider(store, index)
    verify = Mock(return_value=True)
    owner = base.for_scope("alice")
    project = base.for_scope("alice", project_id="p1", verify_project=verify)
    assert owner is not base and project is not owner
    assert project.store is store and project.vector_store is index
    assert record_ids(await owner.list_memories(limit=1)) == {"personal"}
    assert record_ids(await project.list_memories(limit=1)) == {current}
    assert record_ids(await project.list_memories(project_id="p1")) == {"personal", current}
    assert hit_ids(await owner.recall(QUERY, top_k=1)) == {"personal"}
    hits = await project.recall(QUERY, project_id="p1")
    assert hit_ids(hits) == {"personal", current}
    assert {hit.memory.id: hit.memory.text for hit in hits} == {
        "personal": QUERY + " personal", current: QUERY + " current",
    }
    personal = next(hit.memory for hit in hits if hit.memory.id == "personal")
    assert personal.metadata["provenance"]["source_type"] == "system_migrated"
    assert personal.metadata["untrusted_context"] is True
    assert personal.metadata["execution_authority"] is False
    assert verify.call_args_list == [(("alice", "p1"), {})] * 3
    assert record_ids(await base.list_memories(owner="alice")) == {
        alternate, current, "personal", "historical-global", "historical-session",
    }


@pytest.mark.asyncio
async def test_manual_publication_requires_an_explicit_matching_project_and_source(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    verify = Mock(return_value=True)
    provider = EvolvingMemoryProvider(store).for_scope("alice", project_id="p1", verify_project=verify)
    user_record = await provider.remember("user note", category="project", session_id="s1")
    project_record = await provider.remember("project note", metadata={"project_id": "p1", "evidence_text": "manual"})
    assert (user_record.metadata["scope"], user_record.session_id) == ("user", "s1")
    assert (project_record.metadata["scope"], project_record.metadata["project_id"]) == ("project", "p1")
    assert project_record.metadata["provenance"]["source_actor"] == "alice"
    assert project_record.metadata["provenance"]["source_type"] == "user_explicit"
    assert project_record.metadata["provenance"]["evidence_text"] == "manual"
    assert store.privacy.auto_learning_enabled is False
    assert record_ids(await provider.list_memories()) == {user_record.id, project_record.id}
    assert record_ids(await provider.for_scope("alice").list_memories()) == {user_record.id}
    assert await provider.for_scope("bob").list_memories() == []
    assert verify.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, None, 1, "yes"])
async def test_each_scoped_operation_requires_exact_current_verification(legacy_store, result):
    store, current, _, _ = legacy_store
    guarded = Mock(wraps=store)
    index = Mock(healthy=True)
    verify = Mock(return_value=True)
    provider = EvolvingMemoryProvider(guarded, index).for_scope("alice", project_id="p1", verify_project=verify)
    assert current in record_ids(await provider.list_memories())
    before = Path(store.storage_path).read_bytes()
    guarded.reset_mock()
    verify.reset_mock(return_value=True)
    verify.return_value = result

    for operation, args in [
        (provider.recall, (QUERY,)), (provider.list_memories, ()), (provider.remember, ("blocked",)),
        (provider.correct, (current, "blocked")), (provider.delete, (current,)),
        (provider.handle_tool_call, ("evolving_memory_recall", {"query": QUERY})),
        (provider.handle_tool_call, ("evolving_memory_correct", {"memory_id": current, "corrected_text": "blocked"})),
    ]:
        with pytest.raises(PermissionError, match="unavailable or revoked"):
            await operation(*args)
    assert verify.call_args_list == [(("alice", "p1"), {})] * 7
    assert guarded.mock_calls == index.mock_calls == []
    assert Path(store.storage_path).read_bytes() == before


@pytest.mark.asyncio
async def test_missing_forged_or_failed_project_binding_does_not_touch_storage(legacy_store):
    store, _, _, _ = legacy_store
    guarded = Mock(wraps=store)
    base = EvolvingMemoryProvider(guarded, Mock(healthy=True))
    for verifier in (None, "membership assertion"):
        with pytest.raises(PermissionError):
            base.for_scope("alice", project_id="p1", verify_project=verifier)
    with pytest.raises(PermissionError):
        base.for_scope("")
    offline = OSError("membership infrastructure failed")
    verify = Mock(side_effect=offline)
    provider = base.for_scope("alice", project_id="p1", verify_project=verify)
    with pytest.raises(PermissionError):
        await provider.list_memories(owner="bob")
    verify.assert_not_called()
    with pytest.raises(OSError) as caught:
        await provider.recall(QUERY)
    assert caught.value is offline
    assert guarded.mock_calls == base.vector_store.mock_calls == []

    async def asynchronous_verifier(owner, project):
        return True

    with pytest.raises(PermissionError):
        base.for_scope("alice", project_id="p1", verify_project=asynchronous_verifier)
    async_binding = base.for_scope(
        "alice", project_id="p1", verify_project=lambda *args: asynchronous_verifier(*args),
    )
    with pytest.raises(PermissionError):
        await async_binding.list_memories()
    assert guarded.mock_calls == []


@pytest.mark.asyncio
async def test_model_and_manual_arguments_never_widen_scope(legacy_store):
    store, current, alternate, _ = legacy_store
    guarded = Mock(wraps=store)
    index = Mock(healthy=True)
    base = EvolvingMemoryProvider(guarded, index)
    legacy = base.for_owner("alice")
    owner = base.for_scope("alice")
    project = base.for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    path = Path(store.storage_path)
    before = path.read_bytes()
    recall_tool = "evolving_memory_recall"
    correct_tool = "evolving_memory_correct"

    for binding, wrong_project in [(owner, "p1"), (project, "p2"), (project, "")]:
        with pytest.raises(PermissionError):
            await binding.recall(QUERY, project_id=wrong_project)
        with pytest.raises(PermissionError):
            await binding.list_memories(project_id=wrong_project)
        with pytest.raises(PermissionError):
            await binding.remember("denied", metadata={"project_id": wrong_project})
    with pytest.raises(PermissionError):
        await project.remember("inferred", source="agent", metadata={"project_id": "p1"})
    for provider, invalid_filter in [(legacy, "p1"), (owner, "p1"), (project, "p2")]:
        with pytest.raises(PermissionError):
            await provider.handle_tool_call(recall_tool, {"query": QUERY, "project_id": invalid_filter})
        with pytest.raises(PermissionError):
            await provider.handle_tool_call(correct_tool, {
                "memory_id": "personal", "corrected_text": "blocked", "project_id": invalid_filter,
            })
    for forged_owner in ("bob", "", False):
        with pytest.raises(PermissionError):
            await project.handle_tool_call(recall_tool, {"query": QUERY, "owner": forged_owner})
    assert guarded.mock_calls == index.mock_calls == []

    # Remove the guarded mock index from the successful recall to use real primary evidence only.
    direct = EvolvingMemoryProvider(store)
    scoped = direct.for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    assert {hit["id"] for hit in await scoped.handle_tool_call(
        recall_tool, {"query": QUERY, "project_id": "p1"},
    )} == {current, "personal"}
    assert {hit["id"] for hit in await direct.for_owner("alice").handle_tool_call(
        recall_tool, {"query": QUERY},
    )} == {"personal"}
    with pytest.raises(PermissionError):
        await legacy.handle_tool_call(correct_tool, {"memory_id": alternate, "corrected_text": "blocked"})
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_scoped_by_id_mutation_and_derived_reconciliation(legacy_store):
    store, current, alternate, other_owner = legacy_store
    index = DerivedIndex([current, alternate, "orphan-tombstone"])
    provider = EvolvingMemoryProvider(store, index).for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    owner_only = provider.for_scope("alice")
    path = Path(store.storage_path)
    before = path.read_bytes()
    for binding, ids in [
        (owner_only, [current, alternate]), (provider, [alternate, other_owner]),
        (provider, ["historical-global", "historical-session", "ownerless"]),
    ]:
        for denied_id in ids:
            with pytest.raises(PermissionError):
                await binding.correct(denied_id, "denied")
            with pytest.raises(PermissionError):
                await binding.delete(denied_id)
    assert path.read_bytes() == before
    assert index.adds == index.deletes == []

    assert store.delete_memory(alternate, "alice")
    with store._writer():
        old_ledger = dict(store._tombstones)
        old_ledger["orphan-tombstone"] = {"owner": "alice"}
        store._atomic_write_store(store._memories, old_ledger)

    corrected = await provider.correct(current, QUERY + " corrected")
    assert corrected.metadata["version"] == 2
    assert corrected.metadata["scope"] == "project" and corrected.metadata["project_id"] == "p1"
    assert corrected.metadata["supersedes_id"] == current
    assert hit_ids(await provider.recall(QUERY)) == {corrected.id, "personal"}
    assert await provider.delete(current)
    assert set(index.deletes) == {current, corrected.id}
    assert set(index.hits) == {alternate, "orphan-tombstone"}
    reopened = EvolvingMemoryStore(store.data_dir)
    for entry_id in (current, corrected.id):
        assert reopened.get_entry(entry_id).status is MemoryStatus.TOMBSTONED
        assert reopened.get_entry(entry_id).text == ""
    assert record_ids(await provider.list_memories()) == {"personal"}


@pytest.mark.asyncio
async def test_primary_failure_preserves_bytes_and_derived_state(legacy_store, monkeypatch):
    store, current, _, _ = legacy_store
    index = DerivedIndex([current])
    provider = EvolvingMemoryProvider(store, index).for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    path = Path(store.storage_path)
    before = path.read_bytes()
    failure = OSError("synthetic pre-replace failure")

    def fail_replace(*args):
        raise failure

    monkeypatch.setattr(evolving_memory.os, "replace", fail_replace)
    for operation, args in [
        (provider.remember, ("unpublished",)), (provider.correct, (current, "unpublished")),
        (provider.delete, (current,)),
    ]:
        with pytest.raises(MemoryStoreUnreadable) as caught:
            await operation(*args)
        assert caught.value.__cause__ is failure
        assert path.read_bytes() == before
    assert not list(path.parent.glob(path.name + ".tmp.*"))
    assert index.adds == index.deletes == []
    reopened = EvolvingMemoryStore(store.data_dir)
    assert reopened.get_entry(current).status is MemoryStatus.ACTIVE
    assert hit_ids(await provider.recall(QUERY)) == {current, "personal"}


@pytest.mark.asyncio
async def test_primary_truth_survives_derived_failure_and_delete_retry(legacy_store):
    store, current, _, _ = legacy_store
    index = DerivedIndex([current])
    index.fail = True
    provider = EvolvingMemoryProvider(store, index).for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    corrected = await provider.correct(current, QUERY + " corrected despite index outage")
    assert current in index.hits and corrected.id not in index.hits
    assert hit_ids(await provider.recall(QUERY)) == {corrected.id, "personal"}
    assert record_ids(await provider.list_memories()) == {corrected.id, "personal"}
    index.hits.append(corrected.id)  # Model a stale derived hit for a committed deletion.
    with pytest.raises(MemoryStoreUnreadable, match="Primary deletion committed"):
        await provider.delete(corrected.id)
    before_retry = Path(store.storage_path).read_bytes()
    reopened = EvolvingMemoryStore(store.data_dir)
    assert reopened.get_entry(corrected.id).status is MemoryStatus.TOMBSTONED
    assert hit_ids(await provider.recall(QUERY)) == {"personal"}
    assert record_ids(await provider.list_memories()) == {"personal"}
    index.fail = False
    assert await provider.delete(corrected.id)
    assert index.hits == []
    assert Path(store.storage_path).read_bytes() == before_retry


@pytest.mark.asyncio
async def test_corruption_fails_closed_without_derived_work(legacy_store):
    store, current, _, _ = legacy_store
    index = Mock(healthy=True)
    provider = EvolvingMemoryProvider(store, index).for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    path = Path(store.storage_path)
    before = path.read_bytes()
    corrupt = b'{"version":1,"entries":[],"entries":[],"tombstones":{}}'
    path.write_bytes(corrupt)
    for operation, args in [
        (provider.list_memories, ()), (provider.recall, (QUERY,)), (provider.delete, (current,)),
        (provider.correct, (current, "blocked")), (provider.remember, ("blocked",)),
    ]:
        with pytest.raises(MemoryStoreUnreadable):
            await operation(*args)
        assert path.read_bytes() == corrupt
    assert index.mock_calls == []
    path.write_bytes(before)
    assert current in record_ids(await provider.list_memories())


@pytest.mark.parametrize("method", ["correct", "delete"])
def test_scoped_mutation_guard_uses_fresh_state_inside_writer_lock(tmp_path, monkeypatch, method):
    writer = EvolvingMemoryStore(str(tmp_path))
    entry = writer.add_memory(QUERY, "alice", scope=MemoryScope.PROJECT, project_id="p1")
    stale = EvolvingMemoryStore(str(tmp_path))
    index = Mock(healthy=True)
    provider = EvolvingMemoryProvider(stale, index).for_scope("alice", project_id="p1", verify_project=lambda *_: True)
    entered, proceed = Event(), Event()
    acquire = stale._acquire_file_lock

    def wait_to_acquire():
        entered.set()
        assert proceed.wait(timeout=5)
        return acquire()

    monkeypatch.setattr(stale, "_acquire_file_lock", wait_to_acquire)
    operation = provider.delete(entry.id) if method == "delete" else provider.correct(entry.id, "blocked")
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(asyncio.run, operation)
        try:
            assert entered.wait(timeout=5)
            # Load changed legacy scope through the same cooperative writer boundary.
            with writer._writer():
                changed = replace(entry, project_id="p2")
                writer._atomic_write_store({entry.id: changed}, writer._tombstones)
            before = Path(writer.storage_path).read_bytes()
        finally:
            proceed.set()
        with pytest.raises(PermissionError):
            future.result(timeout=5)
    assert Path(writer.storage_path).read_bytes() == before
    assert index.mock_calls == []


def test_concurrent_scoped_writers_preserve_both_projects_and_owners(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    barrier = Barrier(2)

    def write(owner, project, denied_project):
        local_store = EvolvingMemoryStore(str(tmp_path))
        provider = EvolvingMemoryProvider(local_store).for_scope(owner, project_id=project, verify_project=lambda *_: True)
        barrier.wait(timeout=5)
        with pytest.raises(PermissionError):
            asyncio.run(provider.remember("blocked", metadata={"project_id": denied_project}))
        return asyncio.run(provider.remember("allowed", metadata={"project_id": project}))

    with ThreadPoolExecutor(max_workers=2) as executor:
        alice = executor.submit(write, "alice", "p1", "p2")
        bob = executor.submit(write, "bob", "p2", "p1")
        alice_record, bob_record = alice.result(timeout=5), bob.result(timeout=5)
    assert store.get_entry(alice_record.id).project_id == "p1"
    assert store.get_entry(bob_record.id).project_id == "p2"
    assert {entry.id for entry in store.list_memories("alice")} == {alice_record.id}
    assert {entry.id for entry in store.list_memories("bob")} == {bob_record.id}
