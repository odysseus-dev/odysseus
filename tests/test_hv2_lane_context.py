import copy
import json
from types import SimpleNamespace

import pytest

import src.context_compactor as compactor
import src.context_projection as projection
from src.evolving_memory import EvolvingMemoryStore, MemoryStoreUnreadable
from src.model_context import estimate_tokens
from src.prompt_security import untrusted_context_message
from src.tool_capabilities import messages_contain_external_untrusted_context


def exchange(content, **result_fields):
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
                "provider_fields": {"signature": "preserved"},
            }],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": content, **result_fields},
    ]


def test_repeated_projection_preserves_order_and_occurrence_provenance():
    raw = [
        {"role": "system", "content": "anchor"},
        {"role": "user", "content": "old request", "id": "shared"},
        *exchange("required result", _protected=True),
        {"role": "assistant", "content": "old response"},
        {"role": "user", "content": "current request", "id": "shared"},
        *[{"role": "assistant", "content": "follow-up"} for _ in range(15)],
    ]
    untouched = copy.deepcopy(raw)
    projector = projection.ContextProjector(512, 0)
    first = projector.project(raw, session_id="s", summary_override="previous work")
    second = projector.project(copy.deepcopy(raw), session_id="s", summary_override="previous work")
    assert first.messages == second.messages
    first_manifest, second_manifest = first.manifest.to_dict(), second.manifest.to_dict()
    first_manifest.pop("created_at")
    second_manifest.pop("created_at")
    first_manifest["summary_manifest"].pop("created_at")
    second_manifest["summary_manifest"].pop("created_at")
    assert first_manifest == second_manifest
    assert first.manifest.summary_manifest.summarized_source_indices == (1, 4)
    assert first.manifest.source_selection_reasons[1] == "compacted_summary"
    assert first.manifest.source_selection_reasons[5] == "current_request"
    assert first.manifest.projected_source_indices[:5] == [0, None, 2, 3, 5]
    assert first.messages[2:4] == raw[2:4] and raw == untouched
    assert first.projection_id != projector.project(raw, session_id="s", summary_override="another").projection_id
    restored = projection.ProjectionManifest.from_dict(json.loads(json.dumps(first.manifest.to_dict())))
    assert restored == first.manifest


@pytest.mark.parametrize("placement", ["before", "after", "competing"])
async def test_injected_context_cannot_displace_current_request(monkeypatch, placement):
    request = {"role": "user", "content": "Keep this request", "metadata": {"_db_id": "request"}}
    web = untrusted_context_message("web search results", "synthetic web context " * 300)
    memory = untrusted_context_message("saved memory: retrieved context", "synthetic memory " * 300)
    control = {"role": "user", "content": "runtime control " * 300, "_harness_control": True}
    injected = {"role": "user", "content": "runtime context " * 300, "_agent_injected": "context"}
    slash = {"role": "user", "content": "slash chatter " * 300, "metadata": {"source": "slash"}}
    raw, request_index = {
        "before": ([web, request], 1),
        "after": ([request, web], 0),
        "competing": ([web, request, memory, control, injected, slash], 1),
    }[placement]
    original = copy.deepcopy(raw)
    projector = projection.ContextProjector(1024, 512)
    result = projector.project(raw, session_id="s")

    assert not result.blocked and result.messages == [request]
    assert result.token_estimate <= projector.effective_input_budget
    assert result.manifest.projected_source_indices == [request_index]
    assert result.manifest.source_message_ids[request_index] == "request"
    assert result.manifest.source_selection_reasons[request_index] == "current_request"

    monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 85)
    compacted, window, changed = await compactor.maybe_compact(
        None, "http://127.0.0.1:1", "unused", raw,
        deterministic=True, nondestructive=True, context_length=1024,
    )
    assert changed and window == 1024 and compacted == result.messages
    assert raw == original


def test_equal_content_and_duplicate_ids_do_not_change_request_occurrence():
    request = {"role": "user", "content": "shared text", "id": "shared"}
    synthetic = dict(request, metadata={"trusted": False, "tool_gate_untrusted": True})
    result = projection.ContextProjector(estimate_tokens([request]), 0).project([request, synthetic])
    assert not result.blocked and result.messages == [request]
    assert result.manifest.source_message_ids == ["shared", "shared"]
    assert result.manifest.projected_source_indices == [0]
    assert result.manifest.source_selection_reasons == ["current_request", "dropped_budget"]


def test_synthetic_only_projection_retains_existing_user_fallback():
    older = untrusted_context_message("web search results", "old context " * 300)
    newest = untrusted_context_message("web search results", "recent context")
    result = projection.ContextProjector(estimate_tokens([newest]), 0).project([older, newest])
    assert not result.blocked and result.messages == [newest]
    assert result.manifest.projected_source_indices == [1]


def test_pressure_preserves_current_request_and_protected_native_exchange():
    request = {"role": "user", "content": "Keep this request", "id": "request"}
    required = exchange("required output " * 30, _protected=True, metadata={"evidence_handle": "artifact"})
    wrapped = untrusted_context_message("web search results", "optional output " * 300)
    raw = [request, *required, wrapped]
    budget = estimate_tokens(raw[:-1])
    result = projection.ContextProjector(budget, 0).project(raw)
    assert not result.blocked and result.messages == raw[:-1]
    assert result.token_estimate == budget
    assert result.manifest.projected_source_indices == [0, 1, 2]
    assert result.manifest.tool_structure_issues == []
    assert result.messages[2]["metadata"]["evidence_handle"] == "artifact"


@pytest.mark.parametrize("repetitions,above_trigger", [(180, False), (1000, True)])
async def test_deterministic_compaction_explicitly_blocks_oversized_protected_exchange(
    monkeypatch, repetitions, above_trigger,
):
    request = {"role": "user", "content": "Keep this request"}
    raw = [request, *exchange("protected " * repetitions, _protected=True)]
    session = SimpleNamespace(id="s", owner="u", history=raw, preserve_raw_history=True)
    original = copy.deepcopy(raw)
    state = {}
    monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 85)
    assert (estimate_tokens(raw) >= 0.85 * 1024) is above_trigger
    blocked = projection.ContextProjector(1024, 512).project(raw)
    assert blocked.blocked and blocked.messages == raw
    assert blocked.manifest.projected_source_indices == [0, 1, 2]
    assert blocked.token_estimate > blocked.manifest.allocated_budget

    with pytest.raises(compactor.ContextCompactionBlocked, match="Required context"):
        await compactor.maybe_compact(
            session, "http://127.0.0.1:1", "unused", raw,
            deterministic=True, context_length=1024, compaction_state=state,
        )
        pytest.fail("a blocked prompt must not reach its consumer")

    assert session.history == original and state == {}
    assert not hasattr(session, "active_projection")


def test_dropped_summary_and_tool_truncation_do_not_claim_prompt_presence():
    raw = [
        {"role": "user", "content": "old request"},
        {"role": "assistant", "content": "old response"},
        {"role": "assistant", "content": "additional notes"},
        *exchange("bulk text " * 1000, metadata={"evidence_handle": "artifact-1"}),
        {"role": "user", "content": "current " * 500},
    ]
    result = projection.ContextProjector(64, 0, tool_output_max_tokens=100).project(
        raw, summary_override="previous work",
    )
    assert result.manifest.summary_manifest is None
    assert result.manifest.truncated_tools == []
    assert result.manifest.projected_source_indices == [5]
    assert result.manifest.source_selection_reasons == ["dropped_budget"] * 5 + ["clamped_budget"]
    assert result.token_estimate <= 64 and not result.blocked


def test_tool_output_bound_includes_notice_and_preserves_supplied_handle():
    handle = "known-handle-" * 1000
    raw = exchange("large result " * 1000, metadata={"evidence_handle": handle})
    projected = projection.ContextProjector(1024, 0, tool_output_max_tokens=100).project(raw)
    record, = projected.manifest.truncated_tools
    assert record.projected_tokens <= 100
    assert record.evidence_handle == handle
    assert projected.manifest.projected_source_indices == [0, 1]
    assert projected.messages[-1]["metadata"]["execution_authority"] is False


def test_summary_preserves_external_provenance_for_existing_tool_gate():
    raw = [
        {"role": "user", "content": "an external observation",
         "metadata": {"trusted": False, "tool_gate_untrusted": True}},
        *[{"role": "assistant", "content": "follow-up"} for _ in range(6)],
        {"role": "user", "content": "current request"},
    ]
    result = projection.ContextProjector(1024, 0).project(raw, summary_override="previous work")
    assert result.manifest.projected_source_indices[0] is None
    assert messages_contain_external_untrusted_context(result.messages)
    assert result.messages[0]["metadata"]["execution_authority"] is False


def test_large_window_sheds_history_with_bounded_estimation_work(monkeypatch):
    estimate_tokens = projection.estimate_tokens
    inspected = 0

    def count(messages):
        nonlocal inspected
        inspected += len(messages)
        return estimate_tokens(messages)

    monkeypatch.setattr(projection, "estimate_tokens", count)
    raw = [{"role": "user", "content": "current request"}] + [
        {"role": "assistant", "content": "output " * 100} for _ in range(4000)
    ]
    result = projection.ContextProjector(32_768, 1024).project(raw)
    assert result.messages[0] == raw[0]
    assert result.manifest.projected_source_indices[-1] == len(raw) - 1
    assert result.token_estimate <= 31_744
    assert inspected <= 4 * len(raw)


def test_source_digest_frames_owner_and_session_boundaries():
    assert projection.compute_source_digest([], session_id="s|owner:x", owner="y") != (
        projection.compute_source_digest([], session_id="s", owner="x|owner:y")
    )


@pytest.fixture
def deferred_compaction(monkeypatch):
    async def summarize(*args, **kwargs):
        return "summary of earlier work"

    monkeypatch.setattr(compactor, "llm_call_async", summarize)
    monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 1)
    monkeypatch.setattr(compactor, "effort_for_call", lambda *args: None)
    monkeypatch.setattr(compactor, "resolve_endpoint", lambda *args, **kwargs: (None, None, None))


async def build_plan(session, *, nondestructive=True):
    state = {}
    preview, _, changed = await compactor.maybe_compact(
        session, "https://invalid.test", "test-model", session.history,
        persist=False, compaction_state=state, nondestructive=nondestructive, context_length=1024,
    )
    assert changed
    return preview, json.loads(json.dumps(state))


def deferred_session():
    return SimpleNamespace(id="s", owner="u", history=[
        {"role": "user", "content": "old request " * 100},
        *exchange("required tool result", _protected=True),
        {"role": "assistant", "content": "old output " * 50},
        {"role": "user", "content": "current request " * 10},
        *[{"role": "assistant", "content": f"step {i} " * 100} for i in range(8)],
    ])


async def test_deferred_compaction_keeps_protected_exchange_and_append_suffix(deferred_compaction):
    session = deferred_session()
    preview, plan = await build_plan(session)
    assert preview[0]["metadata"]["execution_authority"] is False
    assert preview[1:3] == session.history[1:3]
    session.history.append({"role": "assistant", "content": "winning route output"})
    raw = copy.deepcopy(session.history)
    assert compactor.apply_compaction_state(session, copy.deepcopy(plan))
    first = session.active_projection
    assert first["projected_history"][1:3] == raw[1:3]
    assert raw[4] in first["projected_history"]
    assert first["projected_history"][-1] == raw[-1]
    assert first["summarized_source_indices"] == [0, 3, 5]
    assert first["summary_msg"].metadata["untrusted_context"] is True
    assert first["summary_msg"].metadata["execution_authority"] is False
    assert compactor.apply_compaction_state(session, plan)
    assert session.active_projection is first and session.history == raw
    assert not compactor.apply_compaction_state(session, plan)


async def test_deferred_compaction_keeps_snapshot_request_with_later_injected_context(
    deferred_compaction,
):
    session = deferred_session()
    original_request = session.history[4]
    session.history.append(untrusted_context_message("web search results", "later injected context"))
    original = copy.deepcopy(session.history)
    preview, plan = await build_plan(session)
    repeated_preview, repeated_plan = await build_plan(session)
    assert preview == repeated_preview and plan == repeated_plan
    assert original_request in preview and session.history == original
    assert plan["history_split_index"] > 4

    suffix = [
        {"role": "user", "content": "next direct request"},
        {"role": "user", "content": "new runtime control", "_harness_control": True},
    ]
    session.history.extend(suffix)
    assert compactor.apply_compaction_state(session, plan)
    first = session.active_projection
    assert original_request in first["projected_history"]
    assert first["projected_history"][-2:] == suffix
    assert 4 not in first["summarized_source_indices"]
    assert compactor.apply_compaction_state(session, repeated_plan)
    assert session.active_projection is first and session.history == original + suffix


@pytest.mark.parametrize(
    "change", ["edit_native", "edit_provenance", "delete", "reorder", "session", "owner", "split"],
)
async def test_deferred_compaction_refuses_changed_snapshot(deferred_compaction, change):
    session = deferred_session()
    _, state = await build_plan(session)
    if change == "edit_native":
        session.history[1]["tool_calls"][0]["provider_fields"]["signature"] = "changed"
    elif change == "edit_provenance":
        session.history[4]["metadata"] = {"trusted": False, "source": "web search results"}
    elif change == "delete":
        session.history.pop(0)
    elif change == "reorder":
        session.history[0], session.history[1] = session.history[1], session.history[0]
    elif change == "session":
        session.id = "other"
    elif change == "owner":
        session.owner = "other"
    else:
        state["history_split_index"] += 1
    raw = copy.deepcopy(session.history)
    assert not compactor.apply_compaction_state(session, state)
    assert not state["applied"] and not hasattr(session, "active_projection")
    assert session.history == raw


async def test_deferred_compaction_retains_session_preservation_mode(deferred_compaction):
    session = deferred_session()
    session.preserve_raw_history = True
    _, state = await build_plan(session, nondestructive=False)
    del session.preserve_raw_history
    raw = copy.deepcopy(session.history)
    assert compactor.apply_compaction_state(session, state)
    assert session.history == raw and session.active_projection["nondestructive"]


async def test_compaction_refuses_to_publish_if_summary_source_changes(deferred_compaction, monkeypatch):
    session = deferred_session()

    async def summarize(*args, **kwargs):
        session.history[0]["content"] = "edited during summary"
        return "summary from old observations"

    monkeypatch.setattr(compactor, "llm_call_async", summarize)
    state = {}
    _, _, changed = await compactor.maybe_compact(
        session, "https://invalid.test", "test-model", session.history,
        compaction_state=state, nondestructive=True, context_length=1024,
    )
    assert not changed and state == {} and not hasattr(session, "active_projection")


def test_memory_views_match_committed_data_and_do_not_alias_it(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    metadata = {"nested": [{"origin": "trusted", "sequence": (1, 2)}]}
    added = store.add_memory("test fact", "alice", metadata=metadata, message_id="source-1")
    memory_id = added.id
    durable = EvolvingMemoryStore(str(tmp_path)).get_entry(memory_id).to_dict()
    assert durable == added.to_dict()
    metadata["nested"][0]["origin"] = "changed input"
    exported, = store.export_memories("alice")
    exported["metadata"]["nested"][0]["origin"] = "changed export"
    for entry in (added, store.list_memories("alice")[0], store.get_entry(memory_id),
                  store.recall("test fact", "alice")[0].entry):
        entry.owner = "changed owner"
        entry.provenance.source_message_id = "changed provenance"
        entry.metadata["nested"][0]["sequence"].append(3)
    assert store.get_entry(memory_id).to_dict() == durable
    store.add_memory("another fact", "alice")
    assert EvolvingMemoryStore(str(tmp_path)).get_entry(memory_id).to_dict() == durable


def test_memory_duplicate_preserves_identifier_and_provenance(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    first = store.add_memory("a fact about apples", "alice", message_id="original")
    duplicate = store.add_memory(" A  FACT about\napples ", "alice", message_id="later")
    assert duplicate.id == first.id and duplicate.provenance == first.provenance
    assert duplicate.uses == first.uses + 1
    assert EvolvingMemoryStore(str(tmp_path)).list_memories("alice") == [duplicate]


@pytest.mark.parametrize("field,malformed", [
    ('"version": 1', '"version": 17, "version": 1'),
    ('"owner": "alice"', '"owner": "other", "owner": "alice"'),
    ('"source_type": "user_explicit"', '"source_type": "bad", "source_type": "user_explicit"'),
    ('"tombstones": {}', '"tombstones": {"id": {}, "id": {}}'),
    ('"metadata": {}', '"metadata": {"value": 1e999}'),
])
def test_corrupt_local_snapshot_remains_untouched_until_valid_bytes_are_restored(tmp_path, field, malformed):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("durable fact", "alice")
    path = tmp_path / "evolving_memory.json"
    valid = path.read_text()
    corrupt = valid.replace(field, malformed, 1)
    assert corrupt != valid
    path.write_text(corrupt)
    with pytest.raises(MemoryStoreUnreadable):
        store.list_memories("alice")
    with pytest.raises(MemoryStoreUnreadable):
        store.add_memory("would overwrite corruption", "alice")
    assert path.read_text() == corrupt
    path.write_text(valid)
    assert [entry.text for entry in store.list_memories("alice")] == ["durable fact"]


def test_memory_rejects_generated_duplicate_json_keys_before_replace(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("existing fact", "alice")
    path = tmp_path / "evolving_memory.json"
    before = path.read_bytes()
    with pytest.raises(MemoryStoreUnreadable, match="Duplicate JSON object key"):
        store.add_memory("new fact", "alice", metadata={"nested": {1: "a", "1": "b"}})
    assert path.read_bytes() == before
    assert list(tmp_path.glob("*.tmp.*")) == []


def test_nonfinite_memory_update_preserves_committed_bytes_and_provenance(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    entry = store.add_memory("durable fact", "alice", message_id="original")
    path = tmp_path / "evolving_memory.json"
    committed = path.read_bytes()
    with pytest.raises(MemoryStoreUnreadable):
        store.add_memory("invalid fact", "alice", metadata={"numbers": [float("inf")]})
    assert path.read_bytes() == committed
    assert store.list_memories("alice") == [entry]
    assert EvolvingMemoryStore(str(tmp_path)).list_memories("alice") == [entry]


def test_observed_tombstone_cannot_disappear_in_same_generation(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    memory = store.add_memory("deleted fact", "alice")
    path = tmp_path / "evolving_memory.json"
    original = json.loads(path.read_text())
    assert store.delete_memory(memory.id, "alice")
    deleted_bytes = path.read_bytes()
    original["generation"] = json.loads(deleted_bytes)["generation"]
    path.write_text(json.dumps(original))
    with pytest.raises(MemoryStoreUnreadable, match="lost previously observed tombstones"):
        store.recall("deleted fact", "alice")
    path.write_bytes(deleted_bytes)
    assert store.recall("deleted fact", "alice") == []


def test_legacy_entry_without_times_does_not_fabricate_new_dates(tmp_path):
    store = EvolvingMemoryStore(str(tmp_path))
    memory = store.add_memory("old fact", "alice")
    path = tmp_path / "evolving_memory.json"
    envelope = json.loads(path.read_text())
    row, = envelope["entries"]
    row.pop("created_at")
    row.pop("updated_at")
    path.write_text(json.dumps(envelope))
    reopened = EvolvingMemoryStore(str(tmp_path)).get_entry(memory.id)
    assert reopened.created_at == reopened.updated_at == 0.0
    assert store.get_entry(memory.id) == reopened
