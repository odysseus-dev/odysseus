"""Final owner and scope contract regressions for Lane D."""
import asyncio
import json
import threading

import pytest

from src.evolving_memory import (
    EvolvingMemoryStore,
    MemoryScope,
    MemorySourceType,
    MemoryStatus,
)
from src.evolving_memory_provider import EvolvingMemoryProvider


def envelope_path(tmp_path):
    return tmp_path / "evolving_memory.json"


def seed_historical_scope(store, path, entry, scope):
    payload = json.loads(path.read_text())
    next(item for item in payload["entries"] if item["id"] == entry.id)["scope"] = scope.value
    path.write_text(json.dumps(payload))
    store.reload()


@pytest.mark.parametrize("scope", [MemoryScope.GLOBAL, MemoryScope.SESSION])
def test_add_rejects_unsupported_scope_before_duplicate_shortcut(tmp_path, scope):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("same owner fact", owner="alice")
    before = envelope_path(tmp_path).read_bytes()

    with pytest.raises(ValueError, match="unsupported for writes"):
        store.add_memory("same owner fact", owner="alice", scope=scope)

    assert envelope_path(tmp_path).read_bytes() == before
    assert store.get_entry(entry.id).uses == 0


@pytest.mark.parametrize("scope", [MemoryScope.GLOBAL, MemoryScope.SESSION])
def test_historical_unsupported_scope_cannot_be_corrected_or_contradicted(tmp_path, scope):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("historical fact", owner="alice")
    partner = store.add_memory("partner fact", owner="alice")
    path = envelope_path(tmp_path)
    seed_historical_scope(store, path, entry, scope)
    before = path.read_bytes()

    with pytest.raises(ValueError, match="unsupported"):
        store.correct_memory(entry.id, "corrected fact", "alice")
    with pytest.raises(ValueError, match="cannot participate"):
        store.record_contradiction(entry.id, partner.id, "conflict", owner="alice")

    assert path.read_bytes() == before
    assert store.get_entry(entry.id).status == MemoryStatus.ACTIVE


@pytest.mark.parametrize("scope", [MemoryScope.GLOBAL, MemoryScope.SESSION])
def test_default_add_cannot_bump_duplicate_historical_unsupported_entry(tmp_path, scope):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("historical duplicate", owner="alice")
    path = envelope_path(tmp_path)
    seed_historical_scope(store, path, entry, scope)
    before = store.get_entry(entry.id).to_dict()

    personal = store.add_memory("historical duplicate", owner="alice")

    assert personal.id != entry.id and personal.scope == MemoryScope.USER
    assert store.get_entry(entry.id).to_dict() == before
    assert store.get_entry(entry.id).uses == 0
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert reopened.get_entry(entry.id).to_dict() == before
    assert reopened.get_entry(personal.id).scope == MemoryScope.USER


def test_contradiction_requires_owner_and_refuses_cross_owner_without_mutation(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    alice = store.add_memory("alice explicit fact", owner="alice")
    bob = store.add_memory("bob extracted fact", owner="bob", source_type=MemorySourceType.AGENT_EXTRACTED)
    before = envelope_path(tmp_path).read_bytes()

    with pytest.raises(PermissionError):
        store.record_contradiction(alice.id, bob.id, "missing owner")
    with pytest.raises(PermissionError):
        store.record_contradiction(alice.id, bob.id, "cross-owner", owner="alice")

    assert envelope_path(tmp_path).read_bytes() == before
    assert store.get_entry(alice.id).status == MemoryStatus.ACTIVE
    assert store.get_entry(bob.id).status == MemoryStatus.ACTIVE
    assert not alice.conflicting_ids and not bob.conflicting_ids


@pytest.mark.parametrize("owner", ["alice", "bob"])
@pytest.mark.parametrize("reverse", [False, True])
def test_same_owner_contradiction_succeeds_in_either_argument_order(tmp_path, reverse, owner):
    store = EvolvingMemoryStore(str(tmp_path))
    first = store.add_memory("first extracted claim", owner=owner, source_type=MemorySourceType.AGENT_EXTRACTED)
    second = store.add_memory("second extracted claim", owner=owner, source_type=MemorySourceType.AGENT_EXTRACTED)
    left, right = (second, first) if reverse else (first, second)

    updated_left, updated_right = store.record_contradiction(
        left.id, right.id, "competing claims", owner=owner
    )

    assert updated_left.id == left.id and updated_right.id == right.id
    assert updated_left.status == updated_right.status == MemoryStatus.DISPUTED
    assert right.id in updated_left.conflicting_ids
    assert left.id in updated_right.conflicting_ids
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert reopened.get_entry(left.id).status == MemoryStatus.DISPUTED
    assert reopened.get_entry(right.id).status == MemoryStatus.DISPUTED


def test_stale_and_concurrent_contradiction_authorization_isolation(tmp_path):
    initial = EvolvingMemoryStore(str(tmp_path))
    alice_a = initial.add_memory("alice claim a", owner="alice", source_type=MemorySourceType.AGENT_EXTRACTED)
    alice_b = initial.add_memory("alice claim b", owner="alice", source_type=MemorySourceType.AGENT_EXTRACTED)
    bob_a = initial.add_memory("bob claim a", owner="bob", source_type=MemorySourceType.AGENT_EXTRACTED)
    bob_b = initial.add_memory("bob claim b", owner="bob", source_type=MemorySourceType.AGENT_EXTRACTED)
    alice_stale = EvolvingMemoryStore(str(tmp_path))
    bob_stale = EvolvingMemoryStore(str(tmp_path))
    unauthorized_stale = EvolvingMemoryStore(str(tmp_path))
    before_denial = envelope_path(tmp_path).read_bytes()

    with pytest.raises(PermissionError):
        unauthorized_stale.record_contradiction(alice_a.id, bob_b.id, "cross-owner", owner="alice")
    assert envelope_path(tmp_path).read_bytes() == before_denial
    assert unauthorized_stale._generation == initial._generation

    start = threading.Barrier(3)
    errors = []

    def contradict(store, left, right, owner):
        try:
            start.wait(timeout=5)
            store.record_contradiction(left.id, right.id, "concurrent", owner=owner)
        except BaseException as exc:  # pragma: no cover - exercised only on thread failure
            errors.append(exc)

    workers = [
        threading.Thread(target=contradict, args=(alice_stale, alice_a, alice_b, "alice")),
        threading.Thread(target=contradict, args=(bob_stale, bob_a, bob_b, "bob")),
    ]
    for worker in workers:
        worker.start()
    start.wait(timeout=5)
    for worker in workers:
        worker.join(timeout=10)

    assert not errors and all(not worker.is_alive() for worker in workers)
    final = EvolvingMemoryStore(str(tmp_path))
    assert final._generation == initial._generation + 2
    assert final.get_entry(alice_a.id).status == final.get_entry(alice_b.id).status == MemoryStatus.DISPUTED
    assert final.get_entry(bob_a.id).status == final.get_entry(bob_b.id).status == MemoryStatus.DISPUTED
    assert bob_b.id not in final.get_entry(alice_a.id).conflicting_ids
    assert alice_a.id not in final.get_entry(bob_b.id).conflicting_ids


def test_concurrent_cross_owner_denials_preserve_both_records(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    alice = store.add_memory("alice explicit claim", owner="alice")
    bob = store.add_memory("bob extracted claim", owner="bob", source_type=MemorySourceType.AGENT_EXTRACTED)
    instances = [EvolvingMemoryStore(str(tmp_path)), EvolvingMemoryStore(str(tmp_path))]
    # Make both loaded views stale before the concurrent authorization checks.
    store.add_memory("independent later fact", owner="alice")
    before = envelope_path(tmp_path).read_bytes()
    originals = {entry.id: store.get_entry(entry.id).to_dict() for entry in (alice, bob)}
    barrier = threading.Barrier(2)
    def denied(instance, owner, left, right):
        barrier.wait(timeout=5)
        with pytest.raises(PermissionError):
            instance.record_contradiction(left, right, "unauthorized", owner=owner)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(denied, instances[0], "alice", alice.id, bob.id),
                   executor.submit(denied, instances[1], "bob", bob.id, alice.id)]
        for future in futures:
            future.result(timeout=10)
    assert envelope_path(tmp_path).read_bytes() == before
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert reopened._generation == store._generation
    assert {key: reopened.get_entry(key).to_dict() for key in originals} == originals


def test_owner_scoped_reads_hide_historical_global_records_everywhere(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("alice global historic phrase", owner="alice")
    path = envelope_path(tmp_path)
    seed_historical_scope(store, path, entry, MemoryScope.GLOBAL)

    assert not store.get_entry(entry.id).is_retrievable_for("bob")
    assert store.get_entry(entry.id).is_retrievable_for("alice")
    assert store.recall("alice global historic phrase", "bob") == []
    assert store.list_memories("bob") == []
    assert store.export_memories("bob") == []
    assert store.get_entry(entry.id, owner="bob") is None
    assert store.get_entry(entry.id, owner="alice").id == entry.id
    # Unscoped get_entry remains an explicit trusted store-level lookup.
    assert store.get_entry(entry.id).id == entry.id

    class HistoricalVectorHit:
        healthy = True

        def search(self, query, k=5):
            return [{"memory_id": entry.id, "score": 1.0}]

    assert store.recall("anything", "bob", vector_store=HistoricalVectorHit()) == []


def test_legacy_tool_binding_hides_historical_global_even_from_its_owner(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("alice historical private phrase", owner="alice")
    path = envelope_path(tmp_path)
    seed_historical_scope(store, path, entry, MemoryScope.GLOBAL)
    bob_provider = EvolvingMemoryProvider(store, authorized_owner="bob")
    alice_provider = EvolvingMemoryProvider(store, authorized_owner="alice")

    assert asyncio.run(bob_provider.handle_tool_call(
        "evolving_memory_recall", {"query": "historical private phrase"}
    )) == []
    with pytest.raises(PermissionError):
        asyncio.run(bob_provider.handle_tool_call(
            "evolving_memory_recall", {"query": "historical private phrase", "owner": "alice"}
        ))
    assert asyncio.run(alice_provider.handle_tool_call(
        "evolving_memory_recall", {"query": "historical private phrase"}
    )) == []
    assert asyncio.run(alice_provider.recall(
        "historical private phrase"
    ))[0].memory.id == entry.id


@pytest.mark.parametrize("scope", [MemoryScope.GLOBAL, MemoryScope.SESSION])
def test_legacy_import_rejects_unsupported_scope_atomically_even_for_duplicate_id(tmp_path, scope):
    store = EvolvingMemoryStore(str(tmp_path))
    existing = store.add_memory("existing fact", owner="alice")
    before = envelope_path(tmp_path).read_bytes()
    legacy = tmp_path / "memory.json"
    legacy.write_text(json.dumps([
        {"id": "new-id", "owner": "alice", "text": "would import"},
        {"id": existing.id, "owner": "alice", "text": "duplicate", "scope": scope.value},
    ]))

    with pytest.raises(ValueError, match="does not support"):
        store.migrate_legacy_file()

    assert envelope_path(tmp_path).read_bytes() == before
    assert store.get_entry("new-id") is None

