"""Context projection invalidation, grouping, protection and detachment.

Covers audit B7 findings 5 (source-reference and digest gaps), 6 (final budget
splits native exchanges), 7 (aliasing of raw structures) and 8 (protected
anchors shortened), plus the provider owner binding. Synthetic messages only.
"""
from dataclasses import dataclass, replace
import copy
import json

import pytest

from src.context_projection import (
    BLOCKED_DISPOSITION, ContextProjector, ProjectionManifest, SourceReferenceV1, as_source_reference,
    compute_source_digest, extract_message_id, partition_exchanges, validate_tool_structure,
)


def call(call_id, name="lookup", arguments="{}"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def assistant(calls, content="preparation", **extra):
    return {"role": "assistant", "content": content, "tool_calls": calls, **extra}


def tool(call_id, content="result", name="lookup"):
    return {"role": "tool", "tool_call_id": call_id, "name": name, "content": content}


# ------------------------------------------------------------------ digest invalidation


BASE = [{"role": "assistant", "content": None, "metadata": {"_db_id": 12},
         "tool_calls": [call("call1", arguments='{"q":"old"}')]},
        {"role": "tool", "tool_call_id": "call1", "name": "lookup", "content": "answer"}]


def mutated(path):
    changed = copy.deepcopy(BASE)
    path(changed)
    return changed


@pytest.mark.parametrize("name, edit", [
    ("arguments", lambda m: m[0]["tool_calls"][0]["function"].__setitem__("arguments", '{"q":"corrected"}')),
    ("function-name", lambda m: m[0]["tool_calls"][0]["function"].__setitem__("name", "other")),
    ("call-id", lambda m: m[0]["tool_calls"][0].__setitem__("id", "call2")),
    ("call-type", lambda m: m[0]["tool_calls"][0].__setitem__("type", "custom")),
    ("provider-opaque-field", lambda m: m[0]["tool_calls"][0].__setitem__("extra_content", {"sig": "x"})),
    ("tool-call-id", lambda m: m[1].__setitem__("tool_call_id", "call9")),
    ("tool-name", lambda m: m[1].__setitem__("name", "renamed")),
    ("tool-content", lambda m: m[1].__setitem__("content", "different")),
    ("top-level-field", lambda m: m[0].__setitem__("reasoning_content", "hidden chain")),
    ("nested-metadata", lambda m: m[0]["metadata"].__setitem__("provenance", {"origin": {"depth": 2}})),
    ("protected-flag", lambda m: m[0].__setitem__("_protected", True)),
])
def test_digest_changes_for_every_projection_relevant_field(name, edit):
    assert compute_source_digest(BASE) != compute_source_digest(mutated(edit))


def test_digest_is_stable_for_equal_content_and_ignores_volatile_history_coordinates():
    assert compute_source_digest(BASE) == compute_source_digest(copy.deepcopy(BASE))
    coordinated = copy.deepcopy(BASE)
    coordinated[0]["_history_coord"] = 7
    coordinated[0]["metadata"]["_history_id"] = "volatile"
    assert compute_source_digest(BASE) == compute_source_digest(coordinated)


def test_projection_goes_stale_when_a_native_call_argument_changes():
    projection = ContextProjector(context_budget=2048).project(BASE, session_id="s")
    assert not projection.manifest.is_stale(BASE, session_id="s")
    assert projection.manifest.is_stale(mutated(
        lambda m: m[0]["tool_calls"][0]["function"].__setitem__("arguments", '{"q":"corrected"}')), session_id="s")


# ------------------------------------------------------------------ source references


@dataclass(frozen=True)
class AgentASourceReferenceV1:
    """Shape of Agent A's src/agent_runtime/durability/sources.py class (provenance is a string)."""
    owner: str
    session_id: str
    message_id: str
    revision: int | None
    content_digest: str
    provenance: str = "existing_persisted_row"
    format_version: int = 1


AgentASourceReferenceV1.__name__ = "SourceReferenceV1"


REFERENCE = AgentASourceReferenceV1("alice", "session", "message", None, "d1")


@pytest.mark.parametrize("change", [
    {"owner": "bob"}, {"session_id": "other"}, {"message_id": "m2"}, {"revision": 1}, {"revision": 0},
    {"content_digest": "d2"}, {"provenance": "edited"},
])
def test_agent_a_references_invalidate_on_every_field(change):
    assert compute_source_digest([REFERENCE]) != compute_source_digest([replace(REFERENCE, **change)])


def test_unknown_legacy_revision_is_not_the_number_zero_or_one():
    digests = {compute_source_digest([replace(REFERENCE, revision=r)]) for r in (None, 0, 1)}
    assert len(digests) == 3
    assert compute_source_digest([REFERENCE], revision=None) != compute_source_digest([REFERENCE], revision=0)


def test_serialized_and_class_references_agree_and_both_invalidate():
    serialized = {"format_version": 1, "owner": "alice", "session_id": "session", "message_id": "message",
                  "revision": None, "content_digest": "d1", "provenance": "existing_persisted_row"}
    assert compute_source_digest([serialized]) == compute_source_digest([REFERENCE]) == compute_source_digest(
        [SourceReferenceV1("alice", "session", "message", None, "d1", "existing_persisted_row")])
    changed = {**serialized, "revision": 2, "content_digest": "new"}
    assert compute_source_digest([serialized]) != compute_source_digest([changed])
    mapping_provenance = {**serialized, "provenance": {}}
    assert compute_source_digest([mapping_provenance]) != compute_source_digest([serialized])
    assert extract_message_id(serialized, 0) == extract_message_id(REFERENCE, 0) == "message"


@pytest.mark.parametrize("bad", [
    {"owner": ""}, {"owner": 5}, {"session_id": None}, {"message_id": ""}, {"revision": "1"}, {"revision": True},
    {"revision": -1}, {"content_digest": ""}, {"format_version": 2}, {"format_version": True}, {"provenance": 7},
])
def test_malformed_references_fail_closed_never_hashed_as_messages(bad):
    serialized = {"format_version": 1, "owner": "alice", "session_id": "s", "message_id": "m",
                  "revision": None, "content_digest": "d", "provenance": "p", **bad}
    with pytest.raises(ValueError):
        compute_source_digest([serialized])
    stale = ProjectionManifest("p", "s", 0.0, 1, ["m"], "digest", 1, 100, 10)
    assert stale.is_stale([serialized], session_id="s") is True


def test_ordinary_messages_are_never_mistaken_for_references():
    chat = {"role": "user", "content": "hi", "message_id": "m1", "content_digest": "x", "format_version": 1}
    assert as_source_reference(chat) is None and as_source_reference({"role": "user"}) is None
    assert extract_message_id(chat, 3) == "m1"


# ------------------------------------------------------------------ detached projections


def test_returned_projection_never_aliases_raw_history():
    raw = [
        {"role": "system", "content": [{"type": "text", "text": "anchor"}], "metadata": {"source": "trusted"}},
        {"role": "user", "content": [{"type": "text", "text": "original"}], "metadata": {"nested": {"k": ["v"]}}},
        assistant([call("c1", arguments='{"q":"x"}')], metadata={"_db_id": "a1"}),
        tool("c1", "result text", name="lookup"),
        {"role": "user", "content": "follow up"},
    ]
    snapshot, digest = copy.deepcopy(raw), compute_source_digest(raw, session_id="s")
    projection = ContextProjector(context_budget=4096).project(raw, session_id="s")
    for message in projection.messages:
        message.get("metadata", {})["injected"] = "changed"
        if isinstance(message.get("content"), list):
            message["content"][0]["text"] = "changed"
        for native in message.get("tool_calls") or []:
            native["function"]["arguments"] = "changed"
            native["id"] = "changed"
        if "metadata" in message:
            message["metadata"].setdefault("nested", {}).setdefault("k", []).append("changed")
    assert raw == snapshot, "mutating the projection changed raw history"
    assert compute_source_digest(raw, session_id="s") == digest
    assert not projection.manifest.is_stale(raw, session_id="s")


def test_compacted_projection_is_detached_too():
    raw = [{"role": "user" if i % 2 == 0 else "assistant", "content": [{"type": "text", "text": f"turn {i} " * 80}],
            "metadata": {"_db_id": f"m{i}", "tags": ["a"]}} for i in range(14)]
    snapshot = copy.deepcopy(raw)
    projection = ContextProjector(context_budget=1024, reserve_tokens=128).project(raw)
    assert projection.manifest.summary_manifest is not None
    for message in projection.messages:
        message.get("metadata", {}).get("tags", []).append("changed")
        if isinstance(message.get("content"), list):
            message["content"][0]["text"] = "changed"
    assert raw == snapshot


# ------------------------------------------------------------------ tool exchanges under the hard budget


def structure_ok(messages):
    return validate_tool_structure(messages) == []


def test_final_budget_removes_whole_exchanges_not_individual_records():
    raw = [
        {"role": "user", "content": "Earlier request"},
        assistant([call("call1")], "preparation " * 2000),
        tool("call1", "result " * 300),
        {"role": "user", "content": "Current request"},
    ]
    projected = ContextProjector(context_budget=1024, reserve_tokens=128, tool_output_max_tokens=200).project(raw)
    assert projected.token_estimate <= projected.manifest.allocated_budget
    assert structure_ok(projected.messages) and projected.manifest.tool_structure_issues == []
    assert not any(m["role"] == "tool" for m in projected.messages)
    assert projected.messages[-1]["content"] == "Current request"


def test_multiple_calls_and_results_are_one_unit():
    calls = [call("a"), call("b"), call("c")]
    raw = [
        {"role": "user", "content": "Earlier request"},
        assistant(calls, "plan " * 1500),
        tool("a", "first " * 100), tool("b", "second " * 100), tool("c", "third " * 100),
        {"role": "user", "content": "Current request"},
    ]
    spans = partition_exchanges(raw)
    assert [kind for kind, _ in spans] == ["plain", "exchange", "plain"]
    assert spans[1][1] == [1, 2, 3, 4]
    projected = ContextProjector(context_budget=1024, reserve_tokens=128).project(raw)
    assert structure_ok(projected.messages)
    kept_results = [m for m in projected.messages if m["role"] == "tool"]
    kept_calls = [c["id"] for m in projected.messages for c in m.get("tool_calls") or []]
    assert len(kept_results) in (0, 3) and (kept_calls == ["a", "b", "c"]) == (len(kept_results) == 3)


@pytest.mark.parametrize("budget", range(512, 2049, 128))
@pytest.mark.parametrize("filler", [50, 400, 1500])
def test_no_budget_ever_produces_an_orphan_or_split_exchange(budget, filler):
    raw = [{"role": "system", "content": "anchor"},
           {"role": "user", "content": "first"},
           assistant([call("x1"), call("x2")], "thinking " * filler), tool("x1", "r1 " * filler), tool("x2", "r2 " * filler),
           {"role": "user", "content": "second"},
           assistant([call("y1")], "more " * filler), tool("y1", "r3 " * filler),
           {"role": "user", "content": "current"}]
    projected = ContextProjector(context_budget=budget, reserve_tokens=128).project(raw)
    assert structure_ok(projected.messages), validate_tool_structure(projected.messages)
    assert projected.messages[-1]["content"] == "current"
    assert projected.token_estimate <= projected.manifest.allocated_budget or projected.blocked


def test_provider_native_call_fields_survive_projection_unmodified():
    opaque = {**call("c1", arguments='{"q":1}'), "extra_content": {"thought_signature": "sig"}}
    raw = [{"role": "user", "content": "hi"}, assistant([opaque]), tool("c1"), {"role": "user", "content": "now"}]
    projected = ContextProjector(context_budget=4096).project(raw)
    assert [m for m in projected.messages if m["role"] == "assistant"][0]["tool_calls"] == [opaque]


def test_preexisting_unmatched_results_are_reported_not_rewritten():
    raw = [{"role": "system", "content": "anchor"}, {"role": "user", "content": "run it"},
           {"role": "assistant", "content": "Running..."}, tool("call_987", "output"),
           {"role": "user", "content": "verdict?"}]
    projected = ContextProjector(context_budget=2048).project(raw)
    assert any(m["role"] == "tool" for m in projected.messages), "source shape is not silently repaired"
    assert projected.manifest.tool_structure_issues == ["orphan tool result at index 3"]
    assert ProjectionManifest.from_dict(projected.manifest.to_dict()).tool_structure_issues == \
        projected.manifest.tool_structure_issues


# ------------------------------------------------------------------ protected context


def test_protected_prefix_is_preserved_or_the_projection_is_blocked():
    raw = [{"role": "system", "content": "REQUIRED instructions " * 2000, "_protected": True},
           {"role": "user", "content": "current request"}]
    projected = ContextProjector(context_budget=1024).project(raw)
    assert projected.messages[0]["content"] == raw[0]["content"], "protected text must never be shortened"
    assert projected.manifest.budget_disposition == BLOCKED_DISPOSITION and projected.blocked
    assert projected.token_estimate > projected.manifest.allocated_budget, "tokens are reported honestly"
    assert projected.messages[-1]["content"] == "current request"


def test_protected_context_that_fits_is_kept_intact_while_unprotected_text_is_clamped():
    document = "active document line " * 60
    raw = [{"role": "system", "content": "unprotected persona " * 600},
           {"role": "system", "content": document, "_protected": True},
           {"role": "user", "content": "current request"}]
    projected = ContextProjector(context_budget=1024, reserve_tokens=128).project(raw)
    assert not projected.blocked and projected.token_estimate <= projected.manifest.allocated_budget
    assert projected.manifest.budget_disposition == "oversized_system_prefix_clamped"
    protected = [m for m in projected.messages if m.get("_protected")]
    assert [m["content"] for m in protected] == [document]
    assert [m["role"] for m in projected.messages][-1] == "user"


def test_protected_record_inside_the_summarized_slice_is_carried_not_summarized_away():
    raw = [{"role": "system", "content": "anchor"}, {"role": "user", "content": "start"}]
    raw.append({"role": "user", "content": "PINNED DOCUMENT " * 30, "_protected": True, "metadata": {"_db_id": "doc"}})
    for i in range(14):
        raw.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 80,
                    "metadata": {"_db_id": f"t{i}"}})
    projected = ContextProjector(context_budget=2048, reserve_tokens=128, min_recent_turns=4).project(raw)
    assert projected.manifest.summary_manifest is not None
    assert any(m.get("_protected") and m["content"] == raw[2]["content"] for m in projected.messages)


def test_blocked_projection_keeps_only_required_unmodified_records():
    raw = [{"role": "system", "content": "unprotected persona"},
           {"role": "system", "content": "PROTECTED " * 3000, "_protected": True},
           {"role": "user", "content": "older"}, {"role": "assistant", "content": "older reply"},
           {"role": "user", "content": "current request"}]
    projected = ContextProjector(context_budget=1024).project(raw)
    assert projected.blocked
    assert [m["content"] for m in projected.messages] == [raw[1]["content"], "current request"]


# ------------------------------------------------------------------ authority classification preserved


def test_summaries_stay_untrusted_context_without_execution_authority():
    raw = [{"role": "system", "content": "anchor"}] + [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 80, "metadata": {"_db_id": f"m{i}"}}
        for i in range(14)]
    projected = ContextProjector(context_budget=1024, reserve_tokens=128).project(raw, summary_override="model text")
    summary = next(m for m in projected.messages if (m.get("metadata") or {}).get("compacted"))
    assert summary["metadata"]["untrusted_context"] is True and summary["metadata"]["execution_authority"] is False
    manifest = projected.manifest.summary_manifest
    assert manifest.untrusted_context is True and manifest.execution_authority is False
    forged = manifest.to_dict() | {"execution_authority": True, "untrusted_context": False}
    restored = type(manifest).from_dict(forged)
    assert restored.execution_authority is False and restored.untrusted_context is True


# ------------------------------------------------------------------ provider owner binding


async def test_provider_owner_binding_is_read_only_and_per_request(tmp_path):
    from src.evolving_memory import EvolvingMemoryStore
    from src.evolving_memory_provider import EvolvingMemoryProvider
    store = EvolvingMemoryStore(str(tmp_path))
    store.add_memory("bob private plans", owner="bob")
    shared = EvolvingMemoryProvider(store, authorized_owner="alice")
    with pytest.raises(AttributeError):
        shared.authorized_owner = "bob"
    assert shared.authorized_owner == "alice"
    with pytest.raises(ValueError):
        EvolvingMemoryProvider(store, authorized_owner="")
    bobs = shared.for_owner("bob")
    assert bobs.authorized_owner == "bob" and shared.authorized_owner == "alice"
    assert await shared.handle_tool_call("evolving_memory_recall", {"query": "private plans"}) == []
    assert [h["text"] for h in await bobs.handle_tool_call("evolving_memory_recall", {"query": "private plans"})] \
        == ["bob private plans"]
    with pytest.raises(PermissionError):
        await shared.handle_tool_call("evolving_memory_recall", {"query": "plans", "owner": "bob"})
    with pytest.raises(PermissionError):
        await EvolvingMemoryProvider(store).handle_tool_call("evolving_memory_recall", {"query": "x"})


# ------------------------------------------------------------------ protected members of a tool exchange


def test_one_protected_member_protects_its_whole_exchange_under_budget_pressure():
    pinned = tool("p1", "PINNED RESULT " * 30)
    pinned["_protected"] = True
    raw = [{"role": "system", "content": "unprotected persona " * 600},
           {"role": "user", "content": "older request"},
           assistant([call("p1")], "calling the pinned lookup"), pinned,
           {"role": "user", "content": "current request"}]
    projected = ContextProjector(context_budget=1024, reserve_tokens=128).project(raw)
    assert not projected.blocked and structure_ok(projected.messages), validate_tool_structure(projected.messages)
    kept = {m["role"]: m for m in projected.messages if m["role"] in ("assistant", "tool")}
    assert kept["assistant"]["content"] == "calling the pinned lookup", "the call of a protected result is protected"
    assert kept["tool"]["content"] == pinned["content"]
    assert projected.messages[-1]["content"] == "current request"


def test_blocked_projection_keeps_a_protected_exchange_whole_and_in_order():
    pinned = tool("p1", "PINNED RESULT " * 3000)
    pinned["_protected"] = True
    raw = [{"role": "system", "content": "persona"}, {"role": "user", "content": "older"},
           assistant([call("p1")], "calling the pinned lookup"), pinned,
           {"role": "user", "content": "current request"}]
    projected = ContextProjector(context_budget=1024).project(raw)
    assert projected.blocked and structure_ok(projected.messages)
    assert [m["role"] for m in projected.messages] == ["assistant", "tool", "user"]
    assert projected.messages[1]["content"] == pinned["content"]


def test_protected_exchange_in_the_summarized_slice_is_carried_whole():
    """A protected tool result must keep its call (and vice versa) through summarization."""
    pinned_result = tool("keep1", "PINNED TOOL RESULT " * 40)
    pinned_result["_protected"] = True
    raw = [{"role": "system", "content": "anchor"}, {"role": "user", "content": "start"},
           assistant([call("keep1")], "calling the pinned lookup"), pinned_result]
    for i in range(14):
        raw.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 80,
                    "metadata": {"_db_id": f"t{i}"}})
    projected = ContextProjector(context_budget=2048, reserve_tokens=128, min_recent_turns=4).project(raw)
    assert projected.manifest.summary_manifest is not None, "the older slice must have been summarized"
    assert structure_ok(projected.messages), validate_tool_structure(projected.messages)
    kept = {m["role"]: m for m in projected.messages if m["role"] in ("assistant", "tool")
            and (m.get("tool_calls") or m.get("tool_call_id"))}
    assert kept["assistant"]["content"] == "calling the pinned lookup"
    assert kept["tool"]["content"] == pinned_result["content"]


def test_unflagged_result_of_a_protected_call_is_never_bounded():
    huge = "RESULT LINE " * 2000  # far beyond tool_output_max_tokens
    raw = [{"role": "user", "content": "run the pinned tool"},
           assistant([call("p9")], "calling", _protected=True), tool("p9", huge),
           {"role": "user", "content": "what did it return?"}]
    projected = ContextProjector(context_budget=16384, reserve_tokens=128, tool_output_max_tokens=100).project(raw)
    assert [m for m in projected.messages if m["role"] == "tool"][0]["content"] == huge
    assert projected.manifest.truncated_tools == [] and structure_ok(projected.messages)
    # Control: the same result of an unprotected call is bounded, with a recorded handle.
    raw[1] = assistant([call("p9")], "calling")
    bounded = ContextProjector(context_budget=16384, reserve_tokens=128, tool_output_max_tokens=100).project(raw)
    assert len(bounded.manifest.truncated_tools) == 1
