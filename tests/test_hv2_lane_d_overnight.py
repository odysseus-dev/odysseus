"""B7 owner binding, conservative legacy access and interruption regressions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from src.evolving_memory import EvolvingMemoryStore, MemoryScope, MemoryStatus, MemoryStoreUnreadable
from src.evolving_memory_provider import EvolvingMemoryProvider


METHODS = ("remember", "correct", "recall", "list_memories", "delete")
OMITTED = object()


def call(provider, method, target, owner=OMITTED):
    kwargs = {} if owner is OMITTED else {"owner": owner}
    args = {
        "remember": ("new searchable private fact",),
        "correct": (target, "corrected searchable private fact"),
        "recall": ("searchable private fact",),
        "list_memories": (),
        "delete": (target,),
    }
    return asyncio.run(getattr(provider, method)(*args[method], **kwargs))


def assert_success(result, method, owner):
    if method in ("remember", "correct"):
        assert result.owner == owner
    elif method == "recall":
        assert result and {hit.memory.owner for hit in result} == {owner}
    elif method == "list_memories":
        assert result and {record.owner for record in result} == {owner}
    else:
        assert result is True


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("owner", [OMITTED, "alice"])
def test_bound_provider_uses_trusted_owner_for_omitted_and_matching_arguments(tmp_path, method, owner):
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("searchable private fact", "alice")
    store.add_memory("searchable private fact", "bob")
    provider = EvolvingMemoryProvider(store, authorized_owner="alice")
    result = call(provider, method, target.id, owner)
    assert_success(result, method, "alice")
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert not reopened.list_memories("default_user")
    if method == "correct":
        assert reopened.get_entry(target.id).status == MemoryStatus.SUPERSEDED
        assert reopened.get_entry(result.id).supersedes_id == target.id
    elif method == "delete":
        assert reopened.get_entry(target.id).status == MemoryStatus.TOMBSTONED
        assert reopened.get_entry(target.id).tombstone_info["deleted_by"] == "alice"


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("owner", ["bob", "", "Alice", "alice ", 7, False])
def test_bound_provider_rejects_conflicts_before_store_or_index_access(tmp_path, method, owner):
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("searchable private fact", "bob")
    before = Path(store.storage_path).read_bytes()
    guarded_store = Mock(wraps=store)
    index = Mock(healthy=True)
    provider = EvolvingMemoryProvider(guarded_store, index, authorized_owner="alice")
    with pytest.raises(PermissionError):
        call(provider, method, target.id, owner)
    assert Path(store.storage_path).read_bytes() == before
    assert guarded_store.mock_calls == []
    assert index.mock_calls == []


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("owner", [OMITTED, None, "", 7, False])
def test_unbound_provider_requires_explicit_valid_owner(tmp_path, method, owner):
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("searchable private fact", "alice")
    before = Path(store.storage_path).read_bytes()
    with pytest.raises(PermissionError):
        call(EvolvingMemoryProvider(store), method, target.id, owner)
    assert Path(store.storage_path).read_bytes() == before


@pytest.mark.parametrize("method", METHODS)
def test_unbound_provider_retains_explicit_owner_compatibility(tmp_path, method):
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("searchable private fact", "alice")
    assert_success(call(EvolvingMemoryProvider(store), method, target.id, "alice"), method, "alice")


def test_metadata_cannot_select_owner_or_enable_publication(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    provider = EvolvingMemoryProvider(store, authorized_owner="alice")
    record = asyncio.run(provider.remember("metadata private fact", metadata={
        "owner": "bob", "authorized_owner": "bob", "scope": "global",
        "source_actor": "bob", "execution_authority": True,
    }))
    entry = store.get_entry(record.id)
    assert entry.owner == entry.provenance.source_actor == "alice"
    assert entry.scope == MemoryScope.USER
    assert store.list_memories("bob") == []
    assert store.privacy.auto_learning_enabled is False
    before = Path(store.storage_path).read_bytes()
    with pytest.raises(PermissionError):
        asyncio.run(EvolvingMemoryProvider(store).remember("no trusted owner", metadata={"owner": "alice"}))
    assert Path(store.storage_path).read_bytes() == before


@pytest.mark.parametrize("method", ["correct", "delete"])
def test_bound_omitted_owner_cannot_mutate_foreign_id(tmp_path, method):
    store = EvolvingMemoryStore(str(tmp_path))
    target = store.add_memory("foreign searchable private fact", "bob")
    before = Path(store.storage_path).read_bytes()
    with pytest.raises(PermissionError):
        call(EvolvingMemoryProvider(store, authorized_owner="alice"), method, target.id)
    assert Path(store.storage_path).read_bytes() == before


@pytest.mark.parametrize("method", METHODS)
def test_concurrent_bound_providers_keep_owner_and_denials_isolated(tmp_path, method):
    store = EvolvingMemoryStore(str(tmp_path))
    targets = {owner: store.add_memory("searchable private fact", owner).id for owner in ("alice", "bob")}
    gate = threading.Barrier(4)

    def operation(owner, conflict):
        provider = EvolvingMemoryProvider(EvolvingMemoryStore(str(tmp_path)), authorized_owner=owner)
        gate.wait(timeout=10)
        if conflict:
            with pytest.raises(PermissionError):
                call(provider, method, targets[owner], "bob" if owner == "alice" else "alice")
        else:
            assert_success(call(provider, method, targets[owner]), method, owner)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(operation, owner, conflict)
                   for owner in ("alice", "bob") for conflict in (False, True)]
        for future in futures:
            future.result(timeout=20)
    fresh = EvolvingMemoryStore(str(tmp_path))
    assert {e.owner for e in fresh._memories.values()} == {"alice", "bob"}
    if method in ("correct", "delete"):
        expected = MemoryStatus.SUPERSEDED if method == "correct" else MemoryStatus.TOMBSTONED
        assert all(fresh.get_entry(target).status == expected for target in targets.values())


@pytest.mark.parametrize("method", METHODS)
def test_owner_binding_in_new_process_and_parent_reload(tmp_path, method):
    store = EvolvingMemoryStore(str(tmp_path))
    alice = store.add_memory("searchable private fact", "alice")
    bob = store.add_memory("searchable private fact", "bob")
    bob_before = store.get_entry(bob.id).to_dict()
    script = """
import sys
from pathlib import Path
from tests.test_hv2_lane_d_overnight import call, assert_success
from src.evolving_memory import EvolvingMemoryStore
from src.evolving_memory_provider import EvolvingMemoryProvider
store = EvolvingMemoryStore(sys.argv[1])
provider = EvolvingMemoryProvider(store, authorized_owner='alice')
before = Path(store.storage_path).read_bytes()
try:
    call(provider, sys.argv[2], sys.argv[3], 'bob')
except PermissionError:
    pass
else:
    raise AssertionError('foreign owner accepted after restart')
assert Path(store.storage_path).read_bytes() == before
assert_success(call(provider, sys.argv[2], sys.argv[3]), sys.argv[2], 'alice')
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path), method, alice.id],
                   check=True, timeout=30, capture_output=True, text=True)
    store.reload()
    assert store.get_entry(bob.id).to_dict() == bob_before
    assert not store.list_memories("default_user")
    if method == "delete":
        assert store.recall("searchable private fact", "alice") == []
        assert store.get_entry(alice.id).status == MemoryStatus.TOMBSTONED


@pytest.mark.parametrize("legacy_owner", [None, "", OMITTED])
def test_ownerless_legacy_records_fail_closed_without_claim_or_data_loss(tmp_path, legacy_owner):
    row = {"id": "legacy", "text": "ownerless historical phrase"}
    if legacy_owner is not OMITTED:
        row["owner"] = legacy_owner
    legacy = tmp_path / "memory.json"
    legacy.write_text(json.dumps([row]))
    store = EvolvingMemoryStore(str(tmp_path), auto_migrate=True)
    legacy_bytes = legacy.read_bytes()
    before = Path(store.storage_path).read_bytes()
    original = store.get_entry("legacy").to_dict()
    assert original["owner"] == ""
    for owner in ("", None, "alice", "bob"):
        with pytest.raises(PermissionError):
            store.correct_memory("legacy", "claimed text", owner)
        with pytest.raises(PermissionError):
            store.delete_memory("legacy", owner)
        with pytest.raises(PermissionError):
            store.record_contradiction("legacy", "legacy", "claim", owner=owner)
        assert store.list_memories(owner) == []
        assert store.export_memories(owner) == []
        assert store.recall("historical phrase", owner) == []
        if owner is not None:  # None deliberately retains trusted diagnostic lookup.
            assert store.get_entry("legacy", owner=owner) is None
        assert not store.get_entry("legacy").is_retrievable_for(owner)
    assert Path(store.storage_path).read_bytes() == before
    reopened = EvolvingMemoryStore(str(tmp_path), auto_migrate=True)
    assert reopened.migrate_legacy_file() == 0
    assert reopened.get_entry("legacy").to_dict() == original
    assert Path(store.storage_path).read_bytes() == before
    assert legacy.read_bytes() == legacy_bytes


@pytest.mark.parametrize("historical_scope", [MemoryScope.GLOBAL, MemoryScope.SESSION])
def test_historical_scope_does_not_block_user_duplicate_or_resurrect_tombstone(tmp_path, historical_scope):
    store = EvolvingMemoryStore(str(tmp_path))
    historical = store.add_memory("historical duplicate phrase", "alice")
    path = Path(store.storage_path)
    payload = json.loads(path.read_text())
    payload["entries"][0]["scope"] = historical_scope.value
    path.write_text(json.dumps(payload))
    store.reload()
    original = store.get_entry(historical.id).to_dict()
    personal = store.add_memory("historical duplicate phrase", "alice")
    assert personal.id != historical.id and personal.scope == MemoryScope.USER
    duplicate = store.add_memory("HISTORICAL duplicate phrase", "alice")
    assert duplicate.id == personal.id and duplicate.uses == 1
    store.delete_memory(personal.id, "alice")
    replacement = store.add_memory("historical duplicate phrase", "alice")
    assert replacement.id not in (historical.id, personal.id)
    bob = store.add_memory("historical duplicate phrase", "bob")
    assert {hit.entry.id for hit in store.recall("duplicate phrase", "bob")} == {bob.id}
    fresh = EvolvingMemoryStore(str(tmp_path))
    assert fresh.get_entry(historical.id).to_dict() == original
    assert fresh.get_entry(personal.id).status == MemoryStatus.TOMBSTONED
    assert personal.id in fresh._tombstones


def test_supported_scope_and_project_are_part_of_duplicate_identity(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    user = store.add_memory("same text", "alice", scope=MemoryScope.USER, project_id="p")
    project = store.add_memory("same text", "alice", scope=MemoryScope.PROJECT, project_id="p")
    other_project = store.add_memory("same text", "alice", scope=MemoryScope.PROJECT, project_id="q")
    assert len({user.id, project.id, other_project.id}) == 3
    assert store.add_memory("SAME TEXT", "alice", scope=MemoryScope.PROJECT, project_id="p").id == project.id
    assert store.get_entry(user.id).uses == store.get_entry(other_project.id).uses == 0
    assert store.get_entry(project.id).uses == 1


@pytest.mark.parametrize("primary_state", ["absent", "healthy", "corrupt"])
def test_leftovers_are_not_a_recovery_authority(tmp_path, primary_state):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("original primary fact", "alice")
    primary = Path(store.storage_path)
    valid_looking = tmp_path / "evolving_memory.json.tmp.123.100"
    valid_looking.write_bytes(primary.read_bytes())
    malformed = tmp_path / "evolving_memory.json.tmp.123.101"
    malformed.write_bytes(b'{"partially_written":')
    leftovers = {p: p.read_bytes() for p in (valid_looking, malformed)}
    if primary_state == "absent":
        primary.unlink()
        reopened = EvolvingMemoryStore(str(tmp_path))
        assert reopened.list_memories("alice") == []
        assert not primary.exists()
    elif primary_state == "corrupt":
        primary.write_bytes(b"corrupt primary")
        with pytest.raises(MemoryStoreUnreadable):
            EvolvingMemoryStore(str(tmp_path))
        assert primary.read_bytes() == b"corrupt primary"
    else:
        before = primary.read_bytes()
        assert len(EvolvingMemoryStore(str(tmp_path)).list_memories("alice")) == 1
        assert primary.read_bytes() == before
    assert all(p.read_bytes() == raw for p, raw in leftovers.items())


@pytest.mark.parametrize("stage", ["before_replace", "after_replace"])
@pytest.mark.skipif(os.name != "posix", reason="POSIX writer and SIGKILL boundary")
def test_interrupted_write_never_promotes_or_sweeps_unattributed_files(tmp_path, stage):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("acknowledged original", "alice")
    path = Path(store.storage_path)
    before = path.read_bytes()
    unrelated = tmp_path / "evolving_memory.json.tmp.123.456"
    unrelated.write_bytes(b"unrelated user bytes")
    target = tmp_path / "unrelated-target"
    target.write_bytes(b"symlink target bytes")
    link = tmp_path / "evolving_memory.json.tmp.123.457"
    link.symlink_to(target)
    directory = tmp_path / "evolving_memory.json.tmp.123.458"
    directory.mkdir()
    script = """
import sys
import src.evolving_memory as em
store = em.EvolvingMemoryStore(sys.argv[1])
def interrupted(*args):
    print('INTERRUPTED', flush=True)
    sys.stdin.read()
    raise AssertionError('parent must kill writer')
if sys.argv[2] == 'before_replace':
    em.os.replace = interrupted
else:
    em._fsync_directory = interrupted
store.add_memory('unacknowledged candidate', 'alice')
raise AssertionError('write must not acknowledge')
"""
    child = subprocess.Popen([sys.executable, "-B", "-c", script, str(tmp_path), stage],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([child.stdout], [], [], 15)[0], "writer failed to reach boundary"
        assert child.stdout.readline().strip() == "INTERRUPTED"
    finally:
        child.kill()
        child.communicate(timeout=10)
    assert child.returncode < 0
    orphaned = {p: p.read_bytes() for p in tmp_path.glob("evolving_memory.json.tmp.*")
                if p.is_file() and not p.is_symlink() and p != unrelated}
    assert bool(orphaned) is (stage == "before_replace")
    reopened = EvolvingMemoryStore(str(tmp_path))
    assert {entry.text for entry in reopened.list_memories("alice")} == (
        {"acknowledged original"} if stage == "before_replace"
        else {"acknowledged original", "unacknowledged candidate"})
    if stage == "before_replace":
        assert path.read_bytes() == before
    reopened.add_memory("subsequent acknowledged write", "alice")
    assert unrelated.read_bytes() == b"unrelated user bytes"
    assert target.read_bytes() == b"symlink target bytes" and link.is_symlink()
    assert directory.is_dir()
    assert all(p.read_bytes() == raw for p, raw in orphaned.items())
