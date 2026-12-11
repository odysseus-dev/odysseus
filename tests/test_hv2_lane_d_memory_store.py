"""Evolving memory persistence, deletion authority and writer concurrency.

Covers audit B7 findings 1 (stale writers and explicit import resurrect
deletions), 4 (invalid envelopes overwritten) and 9 (migration failures
reported as success). Everything runs against private temporary directories.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

import src.evolving_memory as em
from src.evolving_memory import (
    EvolvingMemoryStore, MemoryScope, MemoryStatus, MemoryStoreBusy, MemoryStoreUnreadable,
)

ROOT = Path(os.path.abspath(__file__)).parents[1]  # not resolve(): keep the importing tree


def ids(hits):
    return {h.entry.id for h in hits}


def storage(tmp_path):
    return tmp_path / "evolving_memory.json"


# ------------------------------------------------------------- D1: stale writers


def test_stale_writer_cannot_resurrect_committed_deletion(tmp_path):
    first = EvolvingMemoryStore(str(tmp_path))
    deleted = first.add_memory("secret deleted fact", owner="alice")
    stale = EvolvingMemoryStore(str(tmp_path))
    assert first.delete_memory(deleted.id, "alice")
    stale.add_memory("new unrelated fact", owner="alice")  # written from a stale view
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert deleted.id not in ids(reopened.recall("secret deleted fact", "alice"))
    assert deleted.id in reopened._tombstones
    assert reopened.get_entry(deleted.id).status == MemoryStatus.TOMBSTONED
    assert {h.entry.text for h in reopened.recall("new unrelated fact", "alice")} == {"new unrelated fact"}


@pytest.mark.parametrize("stale_operation", ["add", "correct", "contradict", "delete_again", "list", "recall"])
def test_every_stale_operation_respects_another_instances_delete(tmp_path, stale_operation):
    writer = EvolvingMemoryStore(str(tmp_path))
    doomed = writer.add_memory("doomed private fact", owner="alice")
    other = writer.add_memory("unrelated durable fact", owner="alice")
    stale = EvolvingMemoryStore(str(tmp_path))
    assert writer.delete_memory(doomed.id, "alice", reason="first deletion")
    original_info = dict(writer._tombstones[doomed.id])
    if stale_operation == "add":
        stale.add_memory("another fact", owner="alice")
    elif stale_operation == "correct":
        with pytest.raises(ValueError):
            stale.correct_memory(doomed.id, "resurrected text", "alice")
    elif stale_operation == "contradict":
        with pytest.raises(ValueError):
            stale.record_contradiction(doomed.id, other.id, "stale contradiction", owner="alice")
    elif stale_operation == "delete_again":
        assert stale.delete_memory(doomed.id, "alice", reason="second deletion") is True
    elif stale_operation == "list":
        assert doomed.id not in {e.id for e in stale.list_memories("alice")}  # refreshed without reload()
    else:
        assert doomed.id not in ids(stale.recall("doomed private fact", "alice"))
    final = EvolvingMemoryStore(str(tmp_path))
    assert final._tombstones[doomed.id] == original_info, "the original tombstone must be preserved"
    assert final.get_entry(doomed.id).status == MemoryStatus.TOMBSTONED
    assert final.get_entry(other.id).status == MemoryStatus.ACTIVE
    assert doomed.id not in ids(final.recall("doomed private fact", "alice"))


def test_stale_reads_stop_serving_deleted_text_without_reload(tmp_path):
    reader = EvolvingMemoryStore(str(tmp_path))
    fact = reader.add_memory("landlock sandbox convention", owner="alice")
    assert ids(reader.recall("landlock sandbox", "alice")) == {fact.id}
    EvolvingMemoryStore(str(tmp_path)).delete_memory(fact.id, "alice")
    assert reader.recall("landlock sandbox", "alice") == []
    assert reader.list_memories("alice") == []
    assert reader.export_memories("alice") == []


class StaleIndex:
    """A derived vector index that still contains the deleted memory."""
    healthy = True

    def __init__(self, hit_id):
        self.hit_id, self.deleted, self.added = hit_id, [], []

    def search(self, query, k=5):
        return [{"memory_id": self.hit_id, "score": 0.99}]

    def delete(self, memory_id):
        self.deleted.append(memory_id)

    def add(self, memory_id, text):
        self.added.append(memory_id)


def test_stale_derived_index_cannot_resurrect_across_instances(tmp_path):
    reader = EvolvingMemoryStore(str(tmp_path))
    fact = reader.add_memory("indexed private fact", owner="alice")
    EvolvingMemoryStore(str(tmp_path)).delete_memory(fact.id, "alice")
    index = StaleIndex(fact.id)
    assert reader.recall("indexed private fact", "alice", vector_store=index) == []
    summary = reader.reconcile_derived_index(index)
    assert fact.id in index.deleted and fact.id not in index.added and summary["purged_tombstones"] == 1


def test_tombstone_ledger_is_authoritative_over_entry_status(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    live = store.add_memory("ledger wins fact", owner="alice")
    envelope = json.loads(storage(tmp_path).read_text())
    envelope["tombstones"][live.id] = {"deleted_by": "alice", "reason": "ledger only", "deleted_at": 1.0}
    storage(tmp_path).write_text(json.dumps(envelope))  # entry still says ACTIVE
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert reopened.get_entry(live.id).status == MemoryStatus.TOMBSTONED
    assert reopened.recall("ledger wins fact", "alice") == [] and reopened.list_memories("alice") == []
    envelope = json.loads(storage(tmp_path).read_text())
    envelope["tombstones"] = {}
    envelope["entries"][0]["status"] = "tombstoned"  # status says deleted, ledger forgot
    storage(tmp_path).write_text(json.dumps(envelope))
    healed = EvolvingMemoryStore(str(tmp_path))
    assert live.id in healed._tombstones and healed.recall("ledger wins fact", "alice") == []


# ------------------------------------------------------------- D1: concurrent writers


def test_concurrent_threads_with_separate_instances_lose_no_update(tmp_path):
    seed = EvolvingMemoryStore(str(tmp_path))
    doomed = seed.add_memory("thread doomed fact", owner="alice")
    errors, results = [], {}

    def worker(number):
        try:
            store = EvolvingMemoryStore(str(tmp_path))
            if number == 0:
                assert store.delete_memory(doomed.id, "alice")
            results[number] = store.add_memory(f"thread fact number {number}", owner="alice").id
        except BaseException as error:  # pragma: no cover - failure path
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors and len(results) == 8
    final = EvolvingMemoryStore(str(tmp_path))
    assert set(results.values()) <= {e.id for e in final.list_memories("alice")}, "an acknowledged add was lost"
    assert final.get_entry(doomed.id).status == MemoryStatus.TOMBSTONED and doomed.id in final._tombstones
    assert final._generation >= 9


WRITER_SCRIPT = """
import os, sys, time
from src.evolving_memory import EvolvingMemoryStore
directory, number, doomed, barrier = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
store = EvolvingMemoryStore(directory)           # every process holds a view loaded before any write
open(os.path.join(barrier, f'ready-{number}'), 'w').close()
deadline = time.time() + 30
while not os.path.exists(os.path.join(barrier, 'go')) and time.time() < deadline:
    time.sleep(0.005)
if number == 0:
    assert store.delete_memory(doomed, 'alice')
for item in range(8):
    store.add_memory(f'process {number} fact {item}', owner='alice')
"""


def test_concurrent_processes_lose_no_update_and_keep_the_tombstone(tmp_path):
    """All writers load their state first, then write together: every view is stale."""
    seed = EvolvingMemoryStore(str(tmp_path))
    doomed = seed.add_memory("process doomed fact", owner="alice")
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    processes = [subprocess.Popen([sys.executable, "-B", "-c", WRITER_SCRIPT, str(tmp_path), str(n), doomed.id,
                                   str(barrier)], cwd=ROOT, env=environment, stderr=subprocess.PIPE)
                 for n in range(4)]
    deadline = time.time() + 60
    while len(list(barrier.glob("ready-*"))) < 4 and time.time() < deadline:
        assert all(p.poll() is None for p in processes), "a writer exited before the barrier"
        time.sleep(0.01)
    (barrier / "go").write_text("")
    for process in processes:
        _, stderr = process.communicate(timeout=120)
        assert process.returncode == 0, stderr.decode()
    final = EvolvingMemoryStore(str(tmp_path))
    texts = {e.text for e in final.list_memories("alice")}
    assert texts == {f"process {n} fact {i}" for n in range(4) for i in range(8)}, "an acknowledged add was lost"
    assert final.get_entry(doomed.id).status == MemoryStatus.TOMBSTONED and doomed.id in final._tombstones


def test_writer_lock_is_bounded_and_failure_leaves_state_intact(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path), lock_timeout=0.2)
    store.add_memory("existing fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    descriptor = os.open(store.lock_path, os.O_RDWR | os.O_CREAT)
    em.fcntl.flock(descriptor, em.fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with pytest.raises(MemoryStoreBusy):
            store.add_memory("blocked fact", owner="alice")
        assert time.monotonic() - started < 5
    finally:
        os.close(descriptor)
    assert storage(tmp_path).read_bytes() == before and len(store.list_memories("alice")) == 1
    store.add_memory("after release", owner="alice")  # not wedged


def test_constructor_auto_migrate_is_not_a_reentrant_lock_deadlock(tmp_path):
    (tmp_path / "memory.json").write_text(json.dumps([{"id": "m1", "owner": "alice", "text": "legacy fact"}]))
    store = EvolvingMemoryStore(str(tmp_path), auto_migrate=True, lock_timeout=2)
    assert {e.id for e in store.list_memories("alice")} == {"m1"}


def test_unsupported_platform_fails_writes_closed_but_reads_work(tmp_path, monkeypatch):
    store = EvolvingMemoryStore(str(tmp_path))
    fact = store.add_memory("readable fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    monkeypatch.setattr(em, "fcntl", None)
    assert ids(store.recall("readable fact", "alice")) == {fact.id}
    with pytest.raises(MemoryStoreUnreadable, match="cross-process writer lock"):
        store.add_memory("unsafe write", owner="alice")
    assert storage(tmp_path).read_bytes() == before


# ------------------------------------------------------------- D1: explicit import


def legacy(tmp_path, items):
    (tmp_path / "memory.json").write_text(json.dumps(items))


def test_import_cannot_resurrect_a_tombstoned_id(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    deleted = store.add_memory("deleted private fact", owner="alice")
    assert store.delete_memory(deleted.id, "alice")
    legacy(tmp_path, [{"id": deleted.id, "owner": "alice", "text": "deleted private fact"}])
    assert store.migrate_legacy_file() == 0
    assert deleted.id not in ids(store.recall("deleted private fact", "alice"))
    assert store.get_entry(deleted.id).status == MemoryStatus.TOMBSTONED


def test_import_honors_a_ledger_id_whose_entry_is_gone(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("anchor fact", owner="alice")
    envelope = json.loads(storage(tmp_path).read_text())
    envelope["tombstones"]["ghost-id"] = {"deleted_by": "alice", "reason": "erased entry", "deleted_at": 1.0}
    storage(tmp_path).write_text(json.dumps(envelope))
    fresh = EvolvingMemoryStore(str(tmp_path))
    legacy(tmp_path, [{"id": "ghost-id", "owner": "alice", "text": "ghost text"}])
    assert fresh.migrate_legacy_file() == 0 and fresh.recall("ghost text", "alice") == []


def test_import_never_replaces_existing_records_and_is_idempotent(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    original = store.add_memory("original wording", owner="alice")
    corrected = store.correct_memory(original.id, "corrected wording", "alice")
    legacy(tmp_path, [
        {"id": original.id, "owner": "alice", "text": "original wording"},        # existing id (superseded)
        {"id": "legacy-1", "owner": "alice", "text": "imported fact one"},
        {"owner": "alice", "text": "imported fact without id"},                     # deterministic id
        {"id": "legacy-3", "owner": "alice", "text": "imported fact one"},          # duplicate text
        "not an object", {"id": "legacy-4", "owner": "alice", "text": "   "},
    ])
    assert store.migrate_legacy_file() == 2
    assert store.get_entry(original.id).status == MemoryStatus.SUPERSEDED
    assert store.get_entry(corrected.id).status == MemoryStatus.ACTIVE
    assert store.migrate_legacy_file() == 0, "a repeated import must not add anything"
    active = {e.text for e in store.list_memories("alice")}
    assert active == {"corrected wording", "imported fact one", "imported fact without id"}
    assert len(EvolvingMemoryStore(str(tmp_path))._memories) == len(store._memories) == 4


def test_import_does_not_reintroduce_deleted_text_under_another_id(tmp_path):
    """Design choice, not a reproduced path: text the owner deleted stays deleted."""
    store = EvolvingMemoryStore(str(tmp_path))
    deleted = store.add_memory("Deleted   Private FACT", owner="alice")
    store.delete_memory(deleted.id, "alice")
    legacy(tmp_path, [{"id": "old-id", "owner": "alice", "text": "deleted private fact"},
                      {"id": "bob-id", "owner": "bob", "text": "deleted private fact"}])
    assert store.migrate_legacy_file() == 1  # only bob's own, never alice's deleted text
    assert store.recall("deleted private fact", "alice") == []


# ------------------------------------------------------------- D3: strict envelopes

VALID_ENTRY = {
    "id": "e1", "text": "fact", "memory_type": "fact", "scope": "user", "owner": "alice",
    "status": "active", "version": 1, "provenance": {"source_type": "user_explicit", "confidence": 1.0},
}


def envelope(**overrides):
    data = {"version": 1, "entries": [dict(VALID_ENTRY)], "tombstones": {}}
    data.update(overrides)
    return data


INVALID = {
    "list": "[]", "string": '"x"', "null": "null", "empty-file": "", "truncated": '{"version":1,"entries":[',
    "invalid-utf8": b"\xff\xfe\x00bad", "nan": '{"version":1,"entries":[],"tombstones":{},"generation":NaN}',
    "missing-version": json.dumps({"entries": [], "tombstones": {}}),
    "future-version": json.dumps(envelope(version=2)),
    "bool-version": json.dumps(envelope(version=True)),
    "entries-not-list": json.dumps(envelope(entries={})),
    "tombstones-list": json.dumps(envelope(tombstones=[])),
    "tombstone-not-object": json.dumps(envelope(tombstones={"e1": "gone"})),
    "negative-generation": json.dumps(envelope(generation=-1)),
    "entry-not-object": json.dumps(envelope(entries=["x"])),
    "unknown-status": json.dumps(envelope(entries=[{**VALID_ENTRY, "status": "deleted"}])),
    "unknown-scope": json.dumps(envelope(entries=[{**VALID_ENTRY, "scope": "everyone"}])),
    "unknown-type": json.dumps(envelope(entries=[{**VALID_ENTRY, "memory_type": "gossip"}])),
    "owner-not-string": json.dumps(envelope(entries=[{**VALID_ENTRY, "owner": 7}])),
    "missing-id": json.dumps(envelope(entries=[{k: v for k, v in VALID_ENTRY.items() if k != "id"}])),
    "bad-provenance": json.dumps(envelope(entries=[{**VALID_ENTRY, "provenance": {"source_type": "rumor"}}])),
    "confidence-out-of-range": json.dumps(envelope(entries=[{**VALID_ENTRY, "provenance": {
        "source_type": "user_explicit", "confidence": 7}}])),
    "duplicate-ids": json.dumps(envelope(entries=[dict(VALID_ENTRY), dict(VALID_ENTRY)])),
}


@pytest.mark.parametrize("name", INVALID)
def test_invalid_primary_envelope_fails_closed_and_is_never_overwritten(tmp_path, name):
    path = storage(tmp_path)
    content = INVALID[name]
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    original = path.read_bytes()
    with pytest.raises(MemoryStoreUnreadable):
        EvolvingMemoryStore(str(tmp_path))
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp.*"))


def test_corruption_after_load_blocks_writes_and_preserves_bytes(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("healthy fact", owner="alice")
    storage(tmp_path).write_text("[]")  # another actor damages the primary file
    for operation in (lambda: store.add_memory("must not overwrite", owner="alice"),
                      lambda: store.list_memories("alice"), store.reload):
        with pytest.raises(MemoryStoreUnreadable):
            operation()
    assert storage(tmp_path).read_text() == "[]"


def test_missing_file_is_a_fresh_store_but_disappearance_after_load_fails_closed(tmp_path):
    fresh = EvolvingMemoryStore(str(tmp_path))  # missing is not corrupt
    assert fresh.list_memories("alice") == [] and not storage(tmp_path).exists()
    fresh.add_memory("first fact", owner="alice")
    data = json.loads(storage(tmp_path).read_text())
    assert (data["version"], data["generation"]) == (1, 1)
    storage(tmp_path).unlink()
    with pytest.raises(MemoryStoreUnreadable, match="disappeared"):
        fresh.recall("first fact", "alice")
    with pytest.raises(MemoryStoreUnreadable, match="disappeared"):
        fresh.add_memory("would recreate from empty", owner="alice")
    assert not storage(tmp_path).exists()


def test_restoring_an_older_file_cannot_silently_revive_deletions(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    fact = store.add_memory("restorable fact", owner="alice")
    older = storage(tmp_path).read_bytes()
    store.delete_memory(fact.id, "alice")
    storage(tmp_path).write_bytes(older)  # an older generation replaces the file
    with pytest.raises(MemoryStoreUnreadable, match="regressed"):
        store.recall("restorable fact", "alice")


# ------------------------------------------------------------- D3: upgrade and fault windows


def test_existing_candidate_files_without_generation_load_and_upgrade(tmp_path):
    """A file written by the earlier candidate (no generation) is an upgrade, not corruption."""
    entry = dict(VALID_ENTRY, pinned=False, uses=0, metadata={}, conflicting_ids=[], tombstone_info=None,
                 project_id=None, supersedes_id=None, superseded_by=None, created_at=1.0, updated_at=1.0)
    entry["provenance"] = {"source_type": "user_explicit", "confidence": 1.0, "observed_at": 1.0, "recorded_at": 1.0}
    deleted = dict(entry, id="e2", text="old deleted", status="tombstoned", tombstone_info={"deleted_by": "alice"})
    storage(tmp_path).write_text(json.dumps({"version": 1, "updated_at": 2.0, "entries": [entry, deleted],
                                             "tombstones": {"e2": {"deleted_by": "alice"}}}))
    store = EvolvingMemoryStore(str(tmp_path))
    assert store._generation == 0 and {e.id for e in store.list_memories("alice")} == {"e1"}
    store.add_memory("new fact", owner="alice")
    upgraded = json.loads(storage(tmp_path).read_text())
    assert upgraded["generation"] == 1 and "e2" in upgraded["tombstones"] and len(upgraded["entries"]) == 3
    again = EvolvingMemoryStore(str(tmp_path))  # repeated initialization is stable
    assert again._generation == 1 and {e.id for e in again.list_memories("alice")} >= {"e1"}
    assert again.recall("old deleted", "alice") == []


@pytest.mark.parametrize("operation", ["add", "correct", "delete", "contradict", "migrate"])
def test_os_replace_failure_preserves_live_and_durable_state(tmp_path, monkeypatch, operation):
    store = EvolvingMemoryStore(str(tmp_path))
    first = store.add_memory("original fact", owner="alice")
    second = store.add_memory("second fact", owner="alice")
    legacy(tmp_path, [{"id": "l1", "owner": "alice", "text": "legacy fact"}])
    live = {k: e.to_dict() for k, e in store._memories.items()}
    ledger, generation = copy.deepcopy(store._tombstones), store._generation
    before = storage(tmp_path).read_bytes()

    def fail(*args):
        raise OSError("synthetic replace failure")
    monkeypatch.setattr(em.os, "replace", fail)
    with pytest.raises(MemoryStoreUnreadable):
        {"add": lambda: store.add_memory("new fact", owner="alice"),
         "correct": lambda: store.correct_memory(first.id, "corrected", "alice"),
         "delete": lambda: store.delete_memory(first.id, "alice"),
         "contradict": lambda: store.record_contradiction(first.id, second.id, "x", owner="alice"),
         "migrate": store.migrate_legacy_file}[operation]()
    assert storage(tmp_path).read_bytes() == before
    assert {k: e.to_dict() for k, e in store._memories.items()} == live
    assert (store._tombstones, store._generation) == (ledger, generation)
    assert not list(tmp_path.glob("*.tmp.*"))
    monkeypatch.undo()
    store.add_memory("recovers afterwards", owner="alice")  # not wedged


def test_temp_file_fsync_failure_leaves_everything_unchanged(tmp_path, monkeypatch):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("durable fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    monkeypatch.setattr(em.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("fsync failed")))
    with pytest.raises(MemoryStoreUnreadable):
        store.add_memory("never durable", owner="alice")
    assert storage(tmp_path).read_bytes() == before and not list(tmp_path.glob("*.tmp.*"))


def test_leftover_temp_file_from_a_crashed_writer_is_ignored(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("durable fact", owner="alice")
    leftover = tmp_path / "evolving_memory.json.tmp.1.2"
    leftover.write_text('{"version":1,"entries":[')  # torn write never replaced the store
    reopened = EvolvingMemoryStore(str(tmp_path))
    reopened.add_memory("second fact", owner="alice")
    assert {e.text for e in reopened.list_memories("alice")} == {"durable fact", "second fact"}


def test_directory_fsync_failure_after_replace_converges_to_disk(tmp_path, monkeypatch):
    store = EvolvingMemoryStore(str(tmp_path))
    fact = store.add_memory("to be deleted", owner="alice")
    other = EvolvingMemoryStore(str(tmp_path))

    def fail(directory):
        raise OSError("directory fsync failed")
    monkeypatch.setattr(em, "_fsync_directory", fail)
    with pytest.raises(MemoryStoreUnreadable, match="durability is unconfirmed"):
        store.delete_memory(fact.id, "alice")
    monkeypatch.undo()
    # The rename is visible, so memory must match disk rather than diverge from it.
    assert store.get_entry(fact.id).status == MemoryStatus.TOMBSTONED
    assert other.get_entry(fact.id).status == MemoryStatus.TOMBSTONED
    assert EvolvingMemoryStore(str(tmp_path)).recall("to be deleted", "alice") == []
    assert not list(tmp_path.glob("*.tmp.*"))


# ------------------------------------------------------------- D3: migration failures


def test_unparseable_legacy_file_is_a_reported_failure_not_zero_imports(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("existing fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    (tmp_path / "memory.json").write_text("{bad-json")
    with pytest.raises(MemoryStoreUnreadable):
        store.migrate_legacy_file()
    assert storage(tmp_path).read_bytes() == before
    assert (tmp_path / "memory.json").read_text() == "{bad-json"


def test_legacy_file_that_is_not_a_list_is_a_reported_failure(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    (tmp_path / "memory.json").write_text(json.dumps({"id": "m1", "text": "wrong shape"}))
    with pytest.raises(MemoryStoreUnreadable, match="list"):
        store.migrate_legacy_file()
    assert not storage(tmp_path).exists()


def test_missing_legacy_file_is_a_legitimate_empty_import(tmp_path):
    assert EvolvingMemoryStore(str(tmp_path)).migrate_legacy_file() == 0


def test_auto_migrate_failure_does_not_become_an_empty_store(tmp_path):
    (tmp_path / "memory.json").write_text("{bad-json")
    with pytest.raises(MemoryStoreUnreadable):
        EvolvingMemoryStore(str(tmp_path), auto_migrate=True)


# ------------------------------------------------------------- transition matrix


@pytest.mark.parametrize("prior", ["absent", "active", "superseded", "disputed", "tombstoned", "ledger_only"])
@pytest.mark.parametrize("operation", ["correct", "contradict", "delete", "recall"])
def test_operation_matrix_over_prior_states(tmp_path, prior, operation):
    """Each operation from each prior state: outcome, public result, preserved fields."""
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("matrix subject fact", owner="alice")
    partner = store.add_memory("matrix partner fact", owner="alice")
    subject_id = target.id
    if prior == "absent":
        subject_id = "missing-id"
    elif prior == "superseded":
        store.correct_memory(target.id, "matrix subject fact revised", "alice")
    elif prior == "disputed":
        store.record_contradiction(target.id, partner.id, "setup", owner="alice")
    elif prior == "tombstoned":
        store.delete_memory(target.id, "alice")
    elif prior == "ledger_only":
        data = json.loads(storage(tmp_path).read_text())
        data["tombstones"][target.id] = {"deleted_by": "alice", "reason": "ledger", "deleted_at": 1.0}
        storage(tmp_path).write_text(json.dumps(data))
        store.reload()
    deleted = prior in {"tombstoned", "ledger_only"}
    ledger_before = dict(store._tombstones.get(subject_id) or {})
    partner_before = store.get_entry(partner.id).to_dict()

    if operation == "correct":
        if prior == "absent":
            with pytest.raises(KeyError):
                store.correct_memory(subject_id, "x", "alice")
        elif deleted:
            with pytest.raises(ValueError):
                store.correct_memory(subject_id, "x", "alice")
        else:
            assert store.correct_memory(subject_id, "x", "alice").version >= 2
    elif operation == "contradict":
        if prior == "absent":
            with pytest.raises(KeyError):
                store.record_contradiction(subject_id, partner.id, "r", owner="alice")
        elif deleted:
            with pytest.raises(ValueError):
                store.record_contradiction(subject_id, partner.id, "r", owner="alice")
            assert store.get_entry(partner.id).to_dict() == partner_before, "partner untouched on refusal"
        else:
            store.record_contradiction(subject_id, partner.id, "r", owner="alice")
    elif operation == "delete":
        result = store.delete_memory(subject_id, "alice")
        assert result is (prior != "absent")
        if deleted:
            assert dict(store._tombstones.get(subject_id) or {}) == ledger_before
    else:
        assert (subject_id in ids(store.recall("matrix subject fact", "alice"))) is (prior in {"active"})

    # Invariants across every cell: deletion is never undone and stays durable.
    final = EvolvingMemoryStore(str(tmp_path))
    if deleted or (operation == "delete" and prior != "absent"):
        assert subject_id in final._tombstones and subject_id not in ids(final.recall("matrix subject fact", "alice"))
    assert final.get_entry(partner.id) is not None


# ------------------------------------------------------------- strict loader and the write path agree
#
# A store that accepts a value at the write boundary must be able to read it back
# under the strict loader added for D3, or one bad call would make the primary
# file permanently unreadable for every owner. The original code accepted these
# values unvalidated, so these tests fail there (negative control) and protect
# this fix.


@pytest.mark.parametrize("kwargs", [
    {"message_id": 12}, {"session_id": 3}, {"action_id": 9}, {"message_id": 12, "session_id": 3, "action_id": 9},
])
def test_integer_identities_are_stringified_and_round_trip(tmp_path, kwargs):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("fact with a row identity", owner="alice", **kwargs)
    reopened = EvolvingMemoryStore(str(tmp_path))  # must load
    provenance = reopened.get_entry(entry.id).provenance
    assert provenance.source_message_id == (str(kwargs["message_id"]) if "message_id" in kwargs else None)
    assert provenance.source_session_id == (str(kwargs["session_id"]) if "session_id" in kwargs else None)
    corrected = reopened.correct_memory(entry.id, "corrected fact", "alice", message_id=77, session_id=5)
    assert EvolvingMemoryStore(str(tmp_path)).get_entry(corrected.id).provenance.source_message_id == "77"


@pytest.mark.parametrize("kwargs", [
    {"project_id": 7}, {"message_id": 1.5}, {"message_id": True}, {"session_id": ["x"]},
    {"action_id": {"a": 1}}, {"evidence_text": 5},
])
def test_invalid_field_types_are_rejected_before_anything_is_written(tmp_path, kwargs):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("existing fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    with pytest.raises(ValueError):
        store.add_memory("bad call", owner="alice", **kwargs)
    assert storage(tmp_path).read_bytes() == before and not list(tmp_path.glob("*.tmp.*"))
    EvolvingMemoryStore(str(tmp_path)).add_memory("next write succeeds", owner="alice")  # still readable and writable


def test_truthy_pinned_is_stored_as_a_boolean(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("pinned fact", owner="alice", pinned=1)
    assert EvolvingMemoryStore(str(tmp_path)).get_entry(entry.id).pinned is True


def test_store_refuses_to_replace_itself_with_bytes_its_own_loader_rejects(tmp_path, monkeypatch):
    """Backstop: even a bug elsewhere cannot make the primary file unreadable."""
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("healthy fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    original = em.VersionedMemoryEntry.to_dict
    monkeypatch.setattr(em.VersionedMemoryEntry, "to_dict", lambda self: {**original(self), "status": "bogus"})
    with pytest.raises(MemoryStoreUnreadable, match="Failed to persist"):
        store.add_memory("poisons the file", owner="alice")
    monkeypatch.undo()
    assert storage(tmp_path).read_bytes() == before and not list(tmp_path.glob("*.tmp.*"))
    assert [e.text for e in EvolvingMemoryStore(str(tmp_path)).list_memories("alice")] == ["healthy fact"]
    store.add_memory("recovers", owner="alice")


async def test_provider_remember_with_a_wrong_typed_project_id_cannot_poison_the_store(tmp_path):
    from src.evolving_memory_provider import EvolvingMemoryProvider
    provider = EvolvingMemoryProvider(EvolvingMemoryStore(str(tmp_path)), authorized_owner="alice")
    await provider.remember("first fact", owner="alice")
    before = storage(tmp_path).read_bytes()
    with pytest.raises(ValueError):
        await provider.remember("project fact", owner="alice", metadata={"project_id": 7})
    assert storage(tmp_path).read_bytes() == before
    await provider.remember("second fact", owner="alice")
    assert {e.text for e in EvolvingMemoryStore(str(tmp_path)).list_memories("alice")} == {"first fact", "second fact"}
