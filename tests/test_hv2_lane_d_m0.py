"""M0-D privacy, lineage deletion, index failures and detached source context."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.context_compactor as cc
import src.evolving_memory as em
from src.context_projection import (
    ContextProjector, NonDestructiveProjectionStore, SourceReferenceV1,
    compute_source_digest,
)
from src.evolving_memory import EvolvingMemoryStore, MemoryScope, MemoryStatus
from src.evolving_memory_provider import EvolvingMemoryProvider
from src.memory import MemoryStoreUnreadable
from src.memory_vector import MemoryVectorStore


def payload(store):
    return Path(store.storage_path).read_bytes()


def lineage(store):
    a = store.add_memory("private version one", "alice", evidence_text="private evidence",
                         metadata={"nested": {"secret": "private metadata"}})
    b = store.correct_memory(a.id, "private version two", "alice", reason="private correction reason")
    c = store.correct_memory(a.id, "private branch three", "alice")
    return a, b, c


@pytest.mark.parametrize("target", [0, 1, 2])
def test_deletion_scrubs_branched_versions_and_sensitive_fields(tmp_path, target):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    untouched = store.add_memory("contradiction partner", "alice")
    store.record_contradiction(versions[1].id, untouched.id, "conflict", owner="alice")
    partner = store.get_entry(untouched.id).to_dict()
    assert store.delete_memory(versions[target].id, "alice", reason="private deletion reason")
    for secret in (b"private version", b"private branch", b"private evidence", b"private metadata",
                   b"private correction reason", b"private deletion reason"):
        assert secret not in payload(store)
    for version in versions:
        gone = store.get_entry(version.id, "alice")
        assert gone.text == "" and gone.status == MemoryStatus.TOMBSTONED
        assert gone.metadata == {} and gone.provenance.evidence_text is None
        assert gone.provenance.source_message_id is None
        assert store._tombstones[version.id]["text_digests"]
    assert store.get_entry(untouched.id).to_dict() == partner
    original_evidence = copy.deepcopy(store._tombstones)
    assert store.delete_memory(versions[target].id, "alice", reason="another secret")
    assert store._tombstones == original_evidence
    restarted = EvolvingMemoryStore(str(tmp_path))
    assert restarted.recall("private", "alice") == []
    assert not any(e.id in {v.id for v in versions} for e in restarted.list_memories("alice"))


def test_delete_restart_in_fresh_process(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    store.delete_memory(versions[1].id, "alice")
    code = '''import sys
from src.evolving_memory import EvolvingMemoryStore, MemoryStatus
s = EvolvingMemoryStore(sys.argv[1])
assert s.recall("private", "alice") == []
assert all(e.text == "" and e.status == MemoryStatus.TOMBSTONED for e in s._memories.values())
'''
    subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path)], check=True,
                   cwd=Path(__file__).resolve().parents[1], env=os.environ.copy(), timeout=15)


@pytest.mark.parametrize("foreign", ["owner", "project", "scope"])
def test_cyclic_links_cannot_cross_deletion_identity(tmp_path, foreign):
    store = EvolvingMemoryStore(str(tmp_path))
    a = store.add_memory("private version one", "alice", scope=MemoryScope.PROJECT, project_id="p")
    b = store.correct_memory(a.id, "private version two", "alice")
    options = {"owner": "alice", "scope": MemoryScope.PROJECT, "project_id": "p"}
    options[{"owner": "owner", "project": "project_id", "scope": "scope"}[foreign]] = {
        "owner": "bob", "project": "q", "scope": MemoryScope.USER}[foreign]
    other = store.add_memory("unrelated protected fact", **options)
    data = json.loads(payload(store))
    for entry in data["entries"]:
        if entry["id"] == a.id:
            entry["supersedes_id"] = b.id  # cycle
        if entry["id"] == other.id:
            entry["supersedes_id"] = a.id  # corrupt foreign link
    Path(store.storage_path).write_text(json.dumps(data))
    store.delete_memory(a.id, "alice")
    assert store.get_entry(a.id).text == store.get_entry(b.id).text == ""
    assert store.get_entry(other.id).text == "unrelated protected fact"
    before = payload(store)
    with pytest.raises(PermissionError):
        store.delete_memory(a.id, "bob")
    assert payload(store) == before


def test_old_tombstones_load_without_payload_and_explicit_delete_persists_scrub(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    data = json.loads(payload(store))
    data["tombstones"][versions[1].id] = {"deleted_at": 12.0, "deleted_by": "alice",
        "reason": "private deletion reason", "arbitrary": "private ledger payload"}
    data["tombstones"]["orphan"] = {"reason": "private orphan payload", "deleted_by": "alice"}
    Path(store.storage_path).write_text(json.dumps(data))
    old_bytes = payload(store)
    loaded = EvolvingMemoryStore(str(tmp_path))
    assert payload(loaded) == old_bytes, "constructor must not rewrite storage"
    assert all(e.text == "" for e in loaded._memories.values())
    assert all("reason" not in info and "arbitrary" not in info for info in loaded._tombstones.values())
    loaded.delete_memory(versions[0].id, "alice")
    assert b"private" not in payload(loaded)
    assert loaded._tombstones[versions[1].id]["deleted_at"] == 12.0


def test_legacy_import_cannot_reintroduce_any_deleted_version(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    store.delete_memory(versions[-1].id, "alice")
    legacy = [{"id": f"old-{i}", "owner": "alice", "text": v.text.upper().replace(" ", "   ")}
              for i, v in enumerate(versions)]
    legacy.append({"id": "bob-old", "owner": "bob", "text": versions[0].text})
    path = tmp_path / "memory.json"
    path.write_text(json.dumps(legacy))
    original = path.read_bytes()
    loaded = EvolvingMemoryStore(str(tmp_path))
    assert loaded.migrate_legacy_file() == 1
    assert loaded.migrate_legacy_file() == 0
    assert loaded.recall("private", "alice") == []
    assert loaded.recall("private", "bob")
    assert path.read_bytes() == original


class Index:
    healthy = True

    def __init__(self):
        self.rows = {}
        self.fail = False

    def add(self, memory_id, text):
        self.rows[memory_id] = text

    def delete(self, memory_id):
        if self.fail:
            raise OSError("synthetic index failure")
        self.rows.pop(memory_id, None)

    def search(self, query, k):
        return [{"memory_id": key, "score": 1.0} for key in self.rows][:k]


@pytest.mark.parametrize("failure", [None, "raise", "offline"])
async def test_provider_purges_all_versions_and_reports_index_failure(tmp_path, failure):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    index = Index()
    for version in versions:
        index.add(version.id, version.text)
    provider = EvolvingMemoryProvider(store, index, authorized_owner="alice")
    if failure:
        index.fail = failure == "raise"
        index.healthy = failure != "offline"
        with pytest.raises(MemoryStoreUnreadable, match="Primary deletion committed"):
            await provider.delete(versions[1].id)
        assert store.recall("private", "alice", vector_store=index) == []
        assert b"private" not in payload(store)
    index.fail, index.healthy = False, True
    assert await provider.delete(versions[1].id)
    assert index.rows == {}
    # A stale index cannot resurrect content, even if it returns all deleted IDs.
    for version in versions:
        index.add(version.id, version.text)
    restarted = EvolvingMemoryStore(str(tmp_path))
    assert restarted.recall("private", "alice", vector_store=index) == []
    assert restarted.reconcile_derived_index(index)["failed_tombstones"] == 0
    assert index.rows == {}


def test_real_vector_api_purges_every_collection_and_reports_partial_failure():
    index = MemoryVectorStore.__new__(MemoryVectorStore)
    index._healthy = True
    first, second = Mock(), Mock()
    index._collections_for_delete = lambda: [first, second]
    index.delete("id")
    first.delete.assert_called_once_with(ids=["id"])
    second.delete.assert_called_once_with(ids=["id"])
    first.delete.side_effect = OSError("injected")
    with pytest.raises(RuntimeError, match="incomplete"):
        index.delete("id")
    assert second.delete.call_count == 2
    index._healthy = False
    with pytest.raises(RuntimeError, match="unavailable"):
        index.delete("id")


@pytest.mark.parametrize("boundary", ["replace", "file_fsync", "directory_fsync"])
def test_delete_failure_boundaries(tmp_path, monkeypatch, boundary):
    store = EvolvingMemoryStore(str(tmp_path))
    versions = lineage(store)
    original = payload(store)
    def fail(*args):
        raise OSError("injected deletion failure")
    if boundary == "replace":
        monkeypatch.setattr(em.os, "replace", fail)
    elif boundary == "file_fsync":
        monkeypatch.setattr(em.os, "fsync", fail)
    else:
        monkeypatch.setattr(em, "_fsync_directory", fail)
    with pytest.raises(MemoryStoreUnreadable):
        store.delete_memory(versions[1].id, "alice")
    if boundary == "directory_fsync":
        assert b"private" not in payload(store)
        assert store.get_entry(versions[0].id).text == ""
        assert EvolvingMemoryStore(str(tmp_path)).recall("private", "alice") == []
    else:
        assert payload(store) == original
        assert store.get_entry(versions[0].id).text == versions[0].text
        assert list(tmp_path.glob("*.tmp.*")) == []


@pytest.mark.parametrize("text", ["", "   ", None, 123])
def test_empty_corrections_fail_without_superseding(tmp_path, text):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("valid fact", "alice")
    before = payload(store)
    with pytest.raises(ValueError):
        store.correct_memory(entry.id, text, "alice")
    assert payload(store) == before and store.get_entry(entry.id).status == MemoryStatus.ACTIVE


def test_invalid_project_and_self_contradiction_fail_without_writes(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    with pytest.raises(ValueError, match="project_id"):
        store.add_memory("unscoped project", "alice", scope=MemoryScope.PROJECT)
    entry = store.add_memory("valid fact", "alice")
    before = payload(store)
    with pytest.raises(ValueError, match="distinct"):
        store.record_contradiction(entry.id, entry.id, "reason", owner="alice")
    assert payload(store) == before


@pytest.mark.parametrize("budget,reserve", [(64, 0), (512, 500), (512, 512), (512, 1024)])
def test_context_capacity_is_never_invented(budget, reserve):
    projector = ContextProjector(context_budget=budget, reserve_tokens=reserve)
    assert projector.effective_input_budget == max(0, budget - reserve)
    result = projector.project([{"role": "user", "content": "request " * 200}])
    assert result.blocked or result.token_estimate <= max(0, budget - reserve)


@pytest.mark.parametrize("budget,reserve", [(0, 0), (-1, 0), (512, -1)])
def test_invalid_context_budgets_raise(budget, reserve):
    with pytest.raises(ValueError):
        ContextProjector(context_budget=budget, reserve_tokens=reserve)


@pytest.mark.parametrize("record", [None, {}, {"content": "missing role"}])
def test_missing_or_unresolved_source_records_cannot_become_prompt_messages(record):
    with pytest.raises(ValueError):
        ContextProjector().project([record], session_id="s")


def test_unresolved_references_preserve_manifest_but_block_model_submission():
    reference = SourceReferenceV1("alice", "s", "m", None, "digest")
    projection = ContextProjector().project([reference], session_id="s")
    assert projection.blocked and projection.messages == []
    assert projection.manifest.source_message_ids == ["m"]
    assert projection.manifest.selection_reasons["m"] == "unresolved_source_reference"
    assert not projection.manifest.is_stale([reference], session_id="s")


@pytest.mark.parametrize("binding", [{"owner": "bob"}, {"session_id": "wrong"}])
def test_reference_mismatch_fails_closed(binding):
    reference = SourceReferenceV1("alice", "s", "m", None, "digest")
    with pytest.raises(ValueError, match="does not match"):
        compute_source_digest([reference], **binding)
    assert compute_source_digest([reference], owner="alice", session_id="s")


def test_nondestructive_compaction_and_cache_are_detached():
    raw = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}",
            "metadata": {"nested": [i]}} for i in range(6)]
    session = SimpleNamespace(id="s", history=copy.deepcopy(raw))
    assert cc._update_session_history(session, 3, "summary", nondestructive=True)
    session.active_projection["projected_history"][-1]["metadata"]["nested"].append("mutated")
    assert session.history == raw
    projection = ContextProjector().project(raw, session_id="s")
    cache = NonDestructiveProjectionStore()
    cache.save_projection("s", projection)
    projection.messages[-1]["metadata"]["nested"].append("caller mutation")
    cached = cache.get_projection("s")
    cached.messages[-1]["metadata"]["nested"].append("consumer mutation")
    assert cache.get_projection("s").messages[-1]["metadata"]["nested"] == [5]
    with pytest.raises(ValueError, match="session"):
        cache.save_projection("other", projection)
    assert NonDestructiveProjectionStore().get_projection("s") is None


@pytest.mark.parametrize("handle", [None, "evidence://owned/result-1"])
def test_bounded_tools_only_cite_supplied_evidence(handle):
    metadata = {} if handle is None else {"evidence_handle": handle}
    raw = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "call", "type": "function", "function": {"name": "tool", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call", "content": "large output " * 2000, "metadata": metadata},
        {"role": "user", "content": "continue"}]
    original = copy.deepcopy(raw)
    projection = ContextProjector(context_budget=4096, tool_output_max_tokens=100).project(raw)
    assert projection.manifest.projected_tokens <= projection.manifest.allocated_budget
    assert raw == original
    assert projection.manifest.truncated_tools[0].evidence_handle == (handle or "")
    text = next(m["content"] for m in projection.messages if m["role"] == "tool")
    assert (handle in text) if handle else ("no evidence handle supplied" in text)
    assert "evidence://tools/call" not in text


@pytest.mark.parametrize("value", [None, False, 123, ["invented"], {"text": "invented"}])
async def test_tool_correction_does_not_coerce_malformed_values_into_memories(tmp_path, value):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("existing valid fact", "alice")
    before = payload(store)
    provider = EvolvingMemoryProvider(store, authorized_owner="alice")
    with pytest.raises(ValueError):
        await provider.handle_tool_call("evolving_memory_correct", {"memory_id": entry.id, "corrected_text": value})
    assert payload(store) == before


async def test_tool_recall_preserves_provenance_and_never_claims_authority(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("provenance fact", "alice", message_id="row-1", session_id="s",
                             metadata={"execution_authority": True, "untrusted_context": False})
    provider = EvolvingMemoryProvider(store, authorized_owner="alice")
    hits = await provider.handle_tool_call("evolving_memory_recall", {"query": "provenance"})
    assert hits[0]["provenance"] == entry.provenance.to_dict()
    assert hits[0]["scope"] == "user" and hits[0]["project_id"] is None
    assert hits[0]["execution_authority"] is False and hits[0]["untrusted_context"] is True
    record = (await provider.recall("provenance"))[0].memory
    assert record.metadata["execution_authority"] is False
    assert record.metadata["untrusted_context"] is True


@pytest.mark.parametrize("value", [-1, True, 1.5, "2", None])
def test_invalid_result_limits_are_rejected(tmp_path, value):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("bounded fact", "alice")
    index = Mock(healthy=True)
    with pytest.raises(ValueError):
        store.recall("bounded", "alice", top_k=value, vector_store=index)
    with pytest.raises(ValueError):
        store.list_memories("alice", limit=value)
    assert index.mock_calls == []


def test_zero_limits_return_no_records_and_do_not_query_index(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("bounded fact", "alice")
    index = Mock(healthy=True)
    assert store.recall("bounded", "alice", top_k=0, vector_store=index) == []
    assert store.list_memories("alice", limit=0) == []
    assert index.mock_calls == []


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -0.2, "0.8", None, True, 0.001])
def test_invalid_or_below_threshold_vector_scores_are_not_promoted(tmp_path, score):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("alpha", "alice")
    index = Mock(healthy=True)
    index.search.return_value = [{"memory_id": entry.id, "score": score}]
    assert store.recall("unrelated", "alice", vector_store=index) == []


def test_zero_vector_score_is_not_replaced_with_default(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("alpha", "alice")
    index = Mock(healthy=True)
    index.search.return_value = [{"memory_id": entry.id, "score": 0.0}]
    hits = store.recall("unrelated", "alice", min_score=0.0, vector_store=index)
    assert len(hits) == 1 and hits[0].score == 0.0


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -1, True, "0.1"])
def test_invalid_minimum_score_is_rejected(tmp_path, score):
    store = EvolvingMemoryStore(str(tmp_path))
    with pytest.raises(ValueError):
        store.recall("query", "alice", min_score=score)


def test_export_includes_every_live_memory_past_default_listing_limit(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    expected = {store.add_memory(f"exportable fact {i}", "alice").id for i in range(102)}
    deleted = store.add_memory("removed fact", "alice")
    store.delete_memory(deleted.id, "alice")
    store.add_memory("foreign fact", "bob")
    assert len(store.list_memories("alice")) == 100
    assert {record["id"] for record in store.export_memories("alice")} == expected


def test_legacy_import_does_not_fabricate_memories_from_malformed_records(tmp_path):
    rows = [{"text": None, "owner": "alice"}, {"text": {"nested": "invented"}, "owner": "alice"},
            {"text": 123, "owner": "alice"}, {"text": "invalid owner", "owner": ["alice"]},
            {"text": "real legacy fact", "owner": "alice", "id": "known"}]
    path = tmp_path / "memory.json"
    path.write_text(json.dumps(rows))
    before = path.read_bytes()
    store = EvolvingMemoryStore(str(tmp_path), auto_migrate=True)
    assert list(store._memories) == ["known"]
    assert store.migrate_legacy_file() == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf"), -float("inf")])
def test_invalid_lock_timeouts_raise_before_filesystem_activity(tmp_path, timeout):
    directory = tmp_path / "not-created"
    with pytest.raises(ValueError, match="lock_timeout"):
        EvolvingMemoryStore(str(directory), lock_timeout=timeout)
    assert not directory.exists()


def test_repeated_sanitized_delete_avoids_another_durable_write(tmp_path, monkeypatch):
    store = EvolvingMemoryStore(str(tmp_path), lock_timeout=0)
    entry = store.add_memory("private fact", "alice")
    assert store.delete_memory(entry.id, "alice")
    original, generation = payload(store), store._generation
    replace = Mock(side_effect=AssertionError("unchanged deletion must not replace the file"))
    monkeypatch.setattr(em.os, "replace", replace)
    assert store.delete_memory(entry.id, "alice")
    assert replace.mock_calls == [] and payload(store) == original and store._generation == generation


def test_memory_primary_and_temporary_files_are_private_under_permissive_umask(tmp_path, monkeypatch):
    store = EvolvingMemoryStore(str(tmp_path))
    previous = os.umask(0)
    try:
        store.add_memory("private fact", "alice")
        assert Path(store.storage_path).stat().st_mode & 0o777 == 0o600
        def inspect_then_fail(source, destination):
            assert Path(source).stat().st_mode & 0o777 == 0o600
            raise OSError("injected before rename")
        monkeypatch.setattr(em.os, "replace", inspect_then_fail)
        with pytest.raises(MemoryStoreUnreadable):
            store.add_memory("never committed", "alice")
        assert list(tmp_path.glob("*.tmp.*")) == []
    finally:
        os.umask(previous)


@pytest.mark.parametrize("symlink", [False, True])
def test_preexisting_temporary_path_is_not_followed_overwritten_or_deleted(tmp_path, monkeypatch, symlink):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("existing fact", "alice")
    before = payload(store)
    monkeypatch.setattr(em.time, "time_ns", lambda: 12)
    collision = Path(f"{store.storage_path}.tmp.{os.getpid()}.12")
    target = tmp_path / "unrelated"
    target.write_text("preserved unrelated content")
    if symlink:
        collision.symlink_to(target)
    else:
        collision.write_text("preserved collision content")
    with pytest.raises(MemoryStoreUnreadable):
        store.add_memory("must not escape into collision", "alice")
    assert payload(store) == before and target.read_text() == "preserved unrelated content"
    assert collision.exists()
    assert collision.is_symlink() if symlink else collision.read_text() == "preserved collision content"


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), -float("inf"), True, "0.8", None])
async def test_malformed_confidence_cannot_be_promoted_to_certain_memory(tmp_path, confidence):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("existing fact", "alice")
    before = payload(store)
    with pytest.raises(ValueError, match="confidence"):
        store.add_memory("new fact", "alice", confidence=confidence)
    provider = EvolvingMemoryProvider(store, authorized_owner="alice")
    with pytest.raises(ValueError, match="confidence"):
        await provider.remember("new fact", metadata={"confidence": confidence})
    assert payload(store) == before


@pytest.mark.parametrize("fail_write", [False, True])
def test_explicit_historical_scrub_preserves_live_facts_and_reports_failure(tmp_path, monkeypatch, fail_write):
    store = EvolvingMemoryStore(str(tmp_path))
    old = store.add_memory("historical erased payload", "alice", metadata={"secret": "historical erased metadata"})
    live = store.add_memory("live fact preserved", "bob")
    live_before = store.get_entry(live.id).to_dict()
    data = json.loads(payload(store))
    data["tombstones"][old.id] = {"deleted_by": "alice", "deleted_at": 5.0, "reason": "historical erased reason"}
    Path(store.storage_path).write_text(json.dumps(data))
    store = EvolvingMemoryStore(str(tmp_path))
    original = payload(store)
    if fail_write:
        monkeypatch.setattr(em.os, "replace", Mock(side_effect=OSError("injected scrub failure")))
        with pytest.raises(MemoryStoreUnreadable):
            store.scrub_deleted_payloads()
        assert payload(store) == original and store._deletion_scrub_required
        monkeypatch.undo()
    assert store.scrub_deleted_payloads() is True
    assert b"historical erased" not in payload(store)
    assert store.get_entry(live.id).to_dict() == live_before
    original, generation = payload(store), store._generation
    assert store.scrub_deleted_payloads() is False
    assert payload(store) == original and store._generation == generation
    assert EvolvingMemoryStore(str(tmp_path)).scrub_deleted_payloads() is False
