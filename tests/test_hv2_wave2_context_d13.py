import asyncio
from base64 import b64encode
from copy import deepcopy
import hashlib
import json
from unittest.mock import Mock

import pytest

from src.context_compactor import ContextCompactionBlocked
from src.context_projection import ProjectionManifest, compute_source_digest, project_d13_snapshot


def fixture_digest(value):
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def call(call_id, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "fixture_lookup", "arguments": arguments},
    }


def fixture_snapshot():
    rows = [
        ("system", "fixture anchor", None),
        ("user", "same text", {}),
        ("assistant", "", {"tool_calls": [call("a", '{ "n": 1 }'), call("b", "{}")]}),
        ("tool", "result b", {"tool_call_id": "b", "trusted": False,
                              "source": "tool output", "tool_gate_untrusted": True}),
        ("tool", "résultat a", {"tool_call_id": "a"}),
        ("user", "same text", {"_tool_approval_chat_session_granted": True}),
        ("assistant", "", {"tool_calls": [call("c", "{}")]}),
        ("tool", "result c", {"tool_call_id": "c"}),
        ("user", "wrapper", {"trusted": False, "source": "background tool",
                             "tool_gate_untrusted": True}),
        ("user", "later genuine row", {}),
        ("user", "/setup", {"source": "slash"}),
    ]
    snapshot = {
        "format_version": 1,
        "owner": "alice",
        "session_id": "session-1",
        "session_incarnation": "a" * 32,
        "request_id": "request-1",
        "project_id": "project-1",
        "project_revision": 3,
        "records": [],
        "current_request_index": 5,
        "protected_indices": [3],
    }
    for index, (role, body, metadata) in enumerate(rows):
        message_id = f"message-{index:02}"
        envelope = {
            "version": 1, "owner": "alice", "session_id": "session-1",
            "message_id": message_id, "revision": None,
            "role": role, "content": body, "metadata": metadata,
        }
        reference = {
            "owner": "alice", "session_id": "session-1", "message_id": message_id,
            "revision": None, "content_digest": fixture_digest(envelope),
            "provenance": "existing_persisted_row", "format_version": 1,
            "session_incarnation": "a" * 32, "message_incarnation": f"{index + 1:032x}",
        }
        message = {"role": role, "content": body}
        for field in ("tool_calls", "tool_call_id", "name", "reasoning_content"):
            if metadata is not None and field in metadata:
                message[field] = metadata[field]
        snapshot["records"].append({
            "reference": reference, "body": body, "metadata": metadata,
            "message": message,
        })
    snapshot["snapshot_digest"] = fixture_digest(snapshot)
    return snapshot


FIXTURE_DIGEST = "dd5ce81604dab75734c4ee7e3177ec08254cb8f116fc0fc076c229115c645d1e"


def rehash(snapshot):
    snapshot.pop("snapshot_digest")
    snapshot["snapshot_digest"] = fixture_digest(snapshot)


def refresh_reference(snapshot, index):
    record = snapshot["records"][index]
    reference = record["reference"]
    reference["content_digest"] = fixture_digest({
        "version": 1, "owner": reference["owner"], "session_id": reference["session_id"],
        "message_id": reference["message_id"], "revision": None,
        "role": record["message"]["role"], "content": record["body"], "metadata": record["metadata"],
    })
    rehash(snapshot)


def with_native_field(snapshot, index, key, value):
    row = snapshot["records"][index]
    row["metadata"][key] = value
    row["message"][key] = value
    refresh_reference(snapshot, index)


def count(messages):
    return 1 + len(messages)


@pytest.mark.parametrize(("cap", "positions", "dropped"), [
    (11, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], []),
    (8, [0, 2, 3, 4, 5, 8, 9], [1, 6, 7]),
    (6, [0, 2, 3, 4, 5], [1, 6, 7, 8, 9]),
])
def test_frozen_fixture_projection_and_manifest(cap, positions, dropped):
    snapshot = fixture_snapshot()
    original = deepcopy(snapshot)
    references = [row["reference"] for row in original["records"]]
    expected_reasons = [
        "system_anchor", "recency_window", "protected_context", "protected_context",
        "protected_context", "current_request", "recency_window", "recency_window",
        "recency_window", "recency_window", "excluded_ui",
    ]
    for index in dropped:
        expected_reasons[index] = "dropped_budget"

    projection = project_d13_snapshot(snapshot, input_budget=cap, measure_input_tokens=count)
    manifest = projection.manifest
    assert snapshot["snapshot_digest"] == manifest.snapshot_digest == FIXTURE_DIGEST
    assert manifest.projected_source_indices == positions
    assert manifest.source_message_ids == [f"message-{i:02}" for i in range(11)]
    assert manifest.source_selection_reasons == expected_reasons
    assert manifest.selection_reasons == dict(zip(manifest.source_message_ids, expected_reasons))
    assert manifest.source_message_count == 11 and manifest.projected_message_count == len(positions)
    assert manifest.session_id == "session-1"
    assert manifest.budget_disposition == "within_budget" and not projection.blocked
    assert manifest.allocated_budget == manifest.projected_tokens == cap
    assert projection.token_estimate == cap
    assert projection.projection_id == "proj_" + fixture_digest(["proj", 1, FIXTURE_DIGEST, cap, positions, cap])
    assert manifest.source_digest == compute_source_digest(references, owner="alice", session_id="session-1")
    assert not manifest.is_stale(references, owner="alice")
    assert manifest.summary_manifest is None and manifest.truncated_tools == []
    assert manifest.tool_structure_issues == []
    assert ProjectionManifest.from_dict(json.loads(json.dumps(manifest.to_dict()))) == manifest
    assert project_d13_snapshot(snapshot, input_budget=cap, measure_input_tokens=count) == projection
    old_manifest = manifest.to_dict()
    del old_manifest["snapshot_digest"]
    assert ProjectionManifest.from_dict(old_manifest).to_dict() == old_manifest

    expected = []
    for index in positions:
        row = deepcopy(original["records"][index])
        message = row["message"]
        if row["metadata"] is not None:
            message["metadata"] = row["metadata"]
            message["metadata"].pop("_tool_approval_chat_session_granted", None)
        expected.append(message)
    assert projection.messages == expected
    by_source = dict(zip(positions, projection.messages))
    assert by_source[2]["tool_calls"][0]["function"]["arguments"] == '{ "n": 1 }'
    assert [by_source[i]["tool_call_id"] for i in (3, 4)] == ["b", "a"]
    assert by_source[4]["content"] == "résultat a"
    assert by_source[3]["metadata"] == original["records"][3]["metadata"]
    assert by_source[5]["metadata"] == {}
    assert snapshot == original

    by_source[2]["tool_calls"][0]["function"]["arguments"] = "changed prompt"
    assert by_source[2]["metadata"]["tool_calls"][0]["function"]["arguments"] == '{ "n": 1 }'
    by_source[2]["metadata"]["tool_calls"][0]["function"]["name"] = "changed metadata"
    assert snapshot == original


def test_unbound_snapshot_preserves_exact_identity_and_does_not_need_a_later_user():
    snapshot = fixture_snapshot()
    snapshot["project_id"] = snapshot["project_revision"] = None
    snapshot["records"] = snapshot["records"][:6]
    snapshot["current_request_index"] = 1
    rehash(snapshot)
    projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    assert projection.manifest.projected_source_indices == [0, 1, 2, 3, 4]
    assert projection.manifest.source_selection_reasons[1] == "current_request"
    assert projection.manifest.source_selection_reasons[5] == "dropped_budget"


@pytest.mark.parametrize("protected", [[2], [3], [4], [0, 3, 4]])
def test_any_native_exchange_member_protects_the_whole_unit(protected):
    snapshot = fixture_snapshot()
    snapshot["protected_indices"] = protected
    rehash(snapshot)
    candidates = []

    def measuring(messages):
        candidates.append(deepcopy(messages))
        messages[1].get("tool_calls", [{}])[0]["id"] = "measurement copy mutation"
        return count(messages)

    projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measuring)
    assert [len(candidate) for candidate in candidates] == [10, 9, 7, 6, 5]
    assert [candidate[-1]["content"] for candidate in candidates] == [
        "later genuine row", "later genuine row", "later genuine row", "later genuine row", "same text",
    ]
    assert projection.manifest.projected_source_indices == [0, 2, 3, 4, 5]
    assert projection.messages[1]["tool_calls"][0]["id"] == "a"
    assert projection.messages == candidates[-1]
    assert snapshot["records"][2]["message"]["tool_calls"][0]["id"] == "a"


def test_exact_ids_are_not_stripped_and_result_order_is_preserved():
    snapshot = fixture_snapshot()
    with_native_field(snapshot, 2, "tool_calls", [call(" a", "{}"), call("a", "{}")])
    with_native_field(snapshot, 3, "tool_call_id", "a")
    with_native_field(snapshot, 4, "tool_call_id", " a")
    projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    assert [c["id"] for c in projection.messages[1]["tool_calls"]] == [" a", "a"]
    assert [m["tool_call_id"] for m in projection.messages[2:4]] == ["a", " a"]


def test_multimodal_request_and_measurement_overhead():
    snapshot = fixture_snapshot()
    record = snapshot["records"][5]
    blocks = [
        {"type": "text", "text": "please inspect"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ==", "detail": "high"}},
    ]
    record["body"] = json.dumps(blocks, ensure_ascii=False, separators=(",", ":"))
    record["message"]["content"] = blocks
    record["metadata"]["name"] = record["message"]["name"] = "local user"
    record["metadata"]["reasoning_content"] = record["message"]["reasoning_content"] = "exact spacing "
    refresh_reference(snapshot, 5)

    def count_adapted(messages):
        assert any(isinstance(m["content"], list) for m in messages)
        return count(messages) + 4

    projection = project_d13_snapshot(snapshot, input_budget=10, measure_input_tokens=count_adapted)
    assert projection.manifest.projected_source_indices == [0, 2, 3, 4, 5]
    assert projection.manifest.projected_tokens == 10
    assert projection.messages[-1]["content"] == blocks
    assert projection.messages[-1]["name"] == "local user"
    assert projection.messages[-1]["reasoning_content"] == "exact spacing "
    projection.messages[-1]["content"][1]["image_url"]["detail"] = "low"
    assert record["message"]["content"] == json.loads(record["body"])
    assert project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count).token_estimate == 6
    with pytest.raises(ContextCompactionBlocked, match="Required context"):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count_adapted)


def test_fresh_evidence_changes_projection_identity_even_for_shed_history():
    snapshot = fixture_snapshot()
    first = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    changed = deepcopy(snapshot)
    changed["records"][1]["body"] = changed["records"][1]["message"]["content"] = "edited history"
    refresh_reference(changed, 1)
    references = [record["reference"] for record in changed["records"]]
    assert first.manifest.is_stale(references, owner="alice")
    second = project_d13_snapshot(changed, input_budget=6, measure_input_tokens=count)
    assert first.messages == second.messages
    assert first.projection_id != second.projection_id
    assert first.manifest.snapshot_digest != second.manifest.snapshot_digest

    changed = deepcopy(snapshot)
    changed["project_revision"] += 1
    rehash(changed)
    newer_binding = project_d13_snapshot(changed, input_budget=6, measure_input_tokens=count)
    assert newer_binding.manifest.source_digest == first.manifest.source_digest
    assert newer_binding.projection_id != first.projection_id

    appended = deepcopy(changed["records"][9])
    appended["reference"].update(message_id="append-id", message_incarnation="c" * 32)
    changed["records"].append(appended)
    refresh_reference(changed, -1)
    assert first.manifest.is_stale([row["reference"] for row in changed["records"]], owner="alice")
    continued = project_d13_snapshot(changed, input_budget=6, measure_input_tokens=count)
    assert continued.manifest.source_message_ids[-1] == "append-id"
    assert continued.messages == first.messages


ERASE = object()


@pytest.mark.parametrize(("path", "value"), [
    (("format_version",), ERASE),
    (("format_version",), None),
    (("format_version",), True),
    (("format_version",), 1.0),
    (("format_version",), 2),
    (("extra",), "field"),
    (("records",), []),
    (("records", 1), {"reference": {}}),
    (("records", 1, "extra"), "field"),
    (("records", 1, "reference", "extra"), "field"),
    (("records", 1, "reference", "owner"), "bob"),
    (("records", 1, "reference", "session_id"), "other-session"),
    (("records", 1, "reference", "session_incarnation"), "b" * 32),
    (("records", 1, "reference", "message_incarnation"), ERASE),
    (("records", 1, "reference", "message_incarnation"), None),
    (("records", 1, "reference", "message_incarnation"), "A" * 32),
    (("records", 1, "reference", "revision"), 0),
    (("records", 1, "reference", "format_version"), 1.0),
    (("records", 1, "reference", "provenance"), "fabricated"),
    (("records", 1, "reference", "content_digest"), "0" * 64),
    (("records", 5, "message", "content"), "substituted request"),
    (("records", 5, "message", "metadata"), {}),
    (("records", 5, "message", "extra"), ""),
    (("records", 2, "message", "tool_calls"), []),
    (("project_id",), None),
    (("project_revision",), True),
    (("project_revision",), 0),
    (("current_request_index",), 8),
    (("current_request_index",), 10),
    (("current_request_index",), -1),
    (("current_request_index",), True),
    (("protected_indices",), [3, 3]),
    (("protected_indices",), [4, 3]),
    (("protected_indices",), [3, 5]),
    (("protected_indices",), [3, 10]),
    (("protected_indices",), [3, 11]),
    (("protected_indices",), [False]),
])
def test_rehashed_malformed_snapshots_block_before_counting(path, value):
    snapshot = fixture_snapshot()
    container = snapshot
    for key in path[:-1]:
        container = container[key]
    if value is ERASE:
        del container[path[-1]]
    else:
        container[path[-1]] = value
    rehash(snapshot)
    measure = Mock(return_value=1)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=measure)
    measure.assert_not_called()


@pytest.mark.parametrize("metadata", [
    {"redacted": True}, {"tool_events": [{"result": "incomplete replay"}]},
    {"project_id": "other-project"}, {"owner": "bob"}, {"session_id": "other-session"},
    [], "",
])
def test_even_rehashed_optional_sources_must_have_supported_authoritative_metadata(metadata):
    snapshot = fixture_snapshot()
    snapshot["records"][1]["metadata"] = metadata
    refresh_reference(snapshot, 1)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)


@pytest.mark.parametrize(("metadata", "body"), [
    ({"_agent_injected": True}, "synthetic request"),
    ({"_harness_control": True}, "control"),
    ({"trusted": False, "tool_gate_untrusted": True}, "tool wrapper"),
    ({}, "  "),
    ({"attachments": [{"attachment_id": "missing-bytes"}]}, "reference only"),
    ({}, "[1 inline media payload omitted]"),
])
def test_selected_request_requires_usable_direct_content(metadata, body):
    snapshot = fixture_snapshot()
    record = snapshot["records"][5]
    record["metadata"] = metadata
    record["body"] = record["message"]["content"] = body
    refresh_reference(snapshot, 5)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=count)


@pytest.mark.parametrize("body", [
    '[{"type":"text","text":"first","text":"second"}]',
    '[{"type":"image_url","image_url":{"url":"valid","detail":NaN}}]',
    '[{"type":"image_url","image_url":{"url":"valid","detail":1e999}}]',
])
def test_non_strict_legacy_blocks_are_not_accepted_as_text_or_provider_content(body):
    snapshot = fixture_snapshot()
    snapshot["records"][5]["body"] = body
    snapshot["records"][5]["message"]["content"] = body
    refresh_reference(snapshot, 5)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)


def test_unrecognized_json_block_types_stay_exact_text():
    snapshot = fixture_snapshot()
    body = '[{"type": "user_pasted_schema"}]'
    snapshot["records"][5]["body"] = snapshot["records"][5]["message"]["content"] = body
    refresh_reference(snapshot, 5)
    projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    assert projection.messages[-1]["content"] == body


@pytest.mark.parametrize(("index", "key", "value"), [
    (2, "tool_calls", []),
    (2, "tool_calls", [call(42, "{}")]),
    (2, "tool_calls", [call("  ", "{}")]),
    (2, "tool_calls", [call("a", {})]),
    (2, "tool_calls", [call("a", "{}"), call("a", "{}")]),
    (2, "tool_calls", [{"id": "a", "function": {"name": " ", "arguments": "{}"}}]),
    (2, "tool_calls", [{**call("a", "{}"), "type": "other"}]),
    (2, "tool_calls", [call("a", "{}"), call("b", "{}"), call("unanswered", "{}")]),
    (3, "tool_calls", [call("a", "{}")]),
    (3, "tool_call_id", "a"),
    (4, "tool_call_id", " a"),
    (5, "tool_call_id", "a"),
    (5, "tool_calls", [call("a", "{}")]),
    (6, "tool_calls", [call("b", "{}")]),
    (7, "tool_call_id", None),
    (9, "name", False),
    (9, "reasoning_content", []),
])
def test_altered_native_shapes_block_even_with_fresh_source_hashes(index, key, value):
    snapshot = fixture_snapshot()
    with_native_field(snapshot, index, key, value)
    measure = Mock(return_value=1)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=measure)
    measure.assert_not_called()


def test_duplicate_rows_and_changed_outer_digest_block():
    snapshot = fixture_snapshot()
    snapshot["records"][9] = deepcopy(snapshot["records"][1])
    rehash(snapshot)
    with pytest.raises(ContextCompactionBlocked, match="repeats"):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=count)

    snapshot = fixture_snapshot()
    snapshot["records"][1]["body"] = "modified after capture"
    with pytest.raises(ContextCompactionBlocked, match="snapshot digest"):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=count)


def test_optional_exchange_must_be_contiguous_even_when_it_would_be_shed():
    snapshot = fixture_snapshot()
    records = snapshot["records"]
    records[7], records[8] = records[8], records[7]
    rehash(snapshot)
    with pytest.raises(ContextCompactionBlocked, match="interrupted"):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), {1: "numeric key"}, ("tuple",)])
def test_non_json_snapshot_values_block(bad_value):
    snapshot = fixture_snapshot()
    snapshot["records"][1]["metadata"]["bad_value"] = bad_value
    measure = Mock(return_value=1)
    with pytest.raises(ContextCompactionBlocked):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
    measure.assert_not_called()


@pytest.mark.parametrize("cap", [5, 0, None])
def test_budget_refusal_has_no_result_or_source_mutation(cap):
    snapshot = fixture_snapshot()
    original = deepcopy(snapshot)
    published = []
    measure = Mock(side_effect=count)
    with pytest.raises(ContextCompactionBlocked):
        published.append(project_d13_snapshot(snapshot, input_budget=cap, measure_input_tokens=measure))
    assert published == [] and snapshot == original
    if cap:
        assert [len(args.args[0]) for args in measure.call_args_list] == [10, 9, 7, 6, 5]
    else:
        measure.assert_not_called()


@pytest.mark.parametrize("bad_cap", [-1, False, True, 1.5, "6", [6]])
def test_bad_explicit_arguments_are_programmer_errors(bad_cap):
    with pytest.raises(ValueError) as exc:
        project_d13_snapshot(fixture_snapshot(), input_budget=bad_cap, measure_input_tokens=count)
    assert type(exc.value) is ValueError
    with pytest.raises(ValueError) as exc:
        project_d13_snapshot(fixture_snapshot(), input_budget=6, measure_input_tokens=None)
    assert type(exc.value) is ValueError


@pytest.mark.parametrize("result", [None, -1, 0, True, False, 6.0, "6"])
def test_invalid_measurement_blocks_immediately(result):
    measure = Mock(return_value=result)
    with pytest.raises(ContextCompactionBlocked, match="measurement"):
        project_d13_snapshot(fixture_snapshot(), input_budget=6, measure_input_tokens=measure)
    measure.assert_called_once()


@pytest.mark.parametrize("cause", [
    OSError("counter infrastructure"), asyncio.CancelledError(),
    ContextCompactionBlocked("inherited refusal"), ValueError("operational counter failure"),
])
def test_measurement_exception_and_cancellation_propagate_unchanged(cause):
    snapshot = fixture_snapshot()
    original = deepcopy(snapshot)
    with pytest.raises(type(cause)) as caught:
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=Mock(side_effect=cause))
    assert caught.value is cause and snapshot == original


INLINE_IMAGE = {
    "type": "image_url",
    "image_url": {"url": "data:image/png;base64,YQ==", "detail": "high"},
}


def set_stored_content(snapshot, index, content):
    row = snapshot["records"][index]
    row["body"] = content if isinstance(content, str) else json.dumps(content, separators=(",", ":"))
    row["message"]["content"] = content
    refresh_reference(snapshot, index)


@pytest.mark.parametrize("block", [
    INLINE_IMAGE,
    {"type": "image_url", "image_url": "data:image/png;base64,YQ=="},
    {"type": "input_image", "image_url": "https://fixture.invalid/image.png", "detail": "auto"},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="}},
    {"type": "image", "source": {"type": "url", "url": "https://fixture.invalid/image.png"}},
    {"type": "audio", "audio": {"url": "data:audio/wav;base64,YQ=="}},
    {"type": "input_audio", "input_audio": {"format": "wav", "data": "YQ=="}},
    {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "YQ=="}},
    {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "fixture body"}},
    {"type": "file", "file": {"file_data": "data:application/pdf;base64,YQ==", "filename": "fixture.pdf"}},
])
def test_required_request_preserves_complete_native_media_and_descriptive_metadata(block):
    snapshot = fixture_snapshot()
    row = snapshot["records"][5]
    row["metadata"]["fixture_note"] = {"label": "fixture-media"}
    set_stored_content(snapshot, 5, [block])
    original = deepcopy(snapshot)
    measure = Mock(side_effect=count)

    projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)

    assert projection.manifest.projected_source_indices == [0, 2, 3, 4, 5]
    assert projection.manifest.snapshot_digest == snapshot["snapshot_digest"]
    assert projection.messages[-1]["content"] == [block]
    assert projection.messages[-1]["metadata"] == {"fixture_note": {"label": "fixture-media"}}
    assert measure.call_args.args[0] == projection.messages
    assert projection == project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    projection.messages[-1]["content"][0]["type"] = "changed after return"
    projection.messages[-1]["metadata"]["fixture_note"]["label"] = "changed after return"
    assert snapshot == original


@pytest.mark.parametrize("block", [
    {"type": "image", "attachment_id": "absent-fixture"},
    {"type": "image_url"},
    {"type": "image_url", "image_url": {"url": " "}},
    {"type": "image_url", "image_url": {"url": "/api/uploads/absent-fixture"}},
    {"type": "image_url", "image_url": {"url": "https://"}},
    {"type": "image_url", "image_url": {"url": "https://[invalid"}},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,%%%%"}},
    {"type": "image_url", "image_url": {"url": "data:audio/wav;base64,YQ=="}},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png"}},
    {"type": "input_image", "file_id": "unverified-image"},
    {"type": "audio", "audio": {"url": "missing"}},
    {"type": "input_audio", "input_audio": {"data": "YQ=="}},
    {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": " "}},
    {"type": "file", "file": {"file_id": "unverified-file", "filename": "fixture.pdf"}},
])
def test_unavailable_required_media_blocks_before_measurement_or_publication(block):
    snapshot = fixture_snapshot()
    snapshot["records"][5]["metadata"] = {"attachments": [{"attachment_id": "absent-fixture"}]}
    set_stored_content(snapshot, 5, [block])
    measure = Mock(side_effect=count)
    publish = Mock()
    original = deepcopy(snapshot)

    with pytest.raises(ContextCompactionBlocked, match="required source content is unavailable"):
        publish(project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=measure))

    measure.assert_not_called()
    publish.assert_not_called()
    assert snapshot == original


@pytest.mark.parametrize("content", [
    "", "caption with only attachment metadata", [{"type": "text", "text": "caption"}],
])
def test_missing_mandatory_media_cannot_be_supplied_by_metadata(content):
    snapshot = fixture_snapshot()
    # Row 4 is mandatory through the protected result at row 3.
    snapshot["records"][4]["metadata"]["attachments"] = [{
        "attachment_id": "absent-fixture", "name": "complete-looking.png", "size": 1024,
        "vision": "description alone",
    }]
    set_stored_content(snapshot, 4, content)
    measure = Mock(side_effect=count)
    with pytest.raises(ContextCompactionBlocked, match="required source content is unavailable"):
        project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=measure)
    measure.assert_not_called()


@pytest.mark.parametrize("index", [0, 2, 4, 5])
@pytest.mark.parametrize("unavailable", [
    {"type": "image_url"},
    {"type": "text", "text": "caption [1 inline media payload omitted]"},
])
def test_complete_media_cannot_mask_an_incomplete_block_in_any_mandatory_occurrence(index, unavailable):
    snapshot = fixture_snapshot()
    set_stored_content(snapshot, 5, [INLINE_IMAGE])
    set_stored_content(snapshot, 8, [INLINE_IMAGE])  # The optional user-role wrapper also has an image.
    set_stored_content(snapshot, index, [INLINE_IMAGE, unavailable])
    measure = Mock(side_effect=count)
    with pytest.raises(ContextCompactionBlocked, match="required source content is unavailable"):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
    measure.assert_not_called()


def test_protected_exchange_media_stays_exact_and_whole_under_provider_budget_pressure():
    snapshot = fixture_snapshot()
    set_stored_content(snapshot, 4, [INLINE_IMAGE, {"type": "text", "text": "result a caption"}])
    # An optional incomplete result still belongs to its whole optional exchange.
    set_stored_content(snapshot, 7, [{"type": "image_url"}])
    optional_fitted = project_d13_snapshot(snapshot, input_budget=8, measure_input_tokens=count)
    assert optional_fitted.manifest.projected_source_indices == [0, 2, 3, 4, 5, 8, 9]
    assert optional_fitted.manifest.source_selection_reasons[6:8] == ["dropped_budget"] * 2

    def count_adapted(messages):
        return count(messages) + 4

    fitted = project_d13_snapshot(snapshot, input_budget=10, measure_input_tokens=count_adapted)
    assert fitted.manifest.projected_source_indices == [0, 2, 3, 4, 5]
    assert fitted.token_estimate == 10
    assert [m["tool_call_id"] for m in fitted.messages[2:4]] == ["b", "a"]
    assert fitted.messages[3]["content"] == snapshot["records"][4]["message"]["content"]
    with pytest.raises(ContextCompactionBlocked, match="Required context exceeds"):
        project_d13_snapshot(snapshot, input_budget=9, measure_input_tokens=count_adapted)


def test_complete_media_requires_fresh_snapshot_evidence_and_keeps_cancellation():
    snapshot = fixture_snapshot()
    set_stored_content(snapshot, 5, [INLINE_IMAGE])
    before = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    row = snapshot["records"][5]
    row["body"] = row["body"].replace("YQ==", "Yg==")
    row["message"]["content"] = json.loads(row["body"])
    measure = Mock(side_effect=count)
    with pytest.raises(ContextCompactionBlocked, match="snapshot digest mismatch"):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
    rehash(snapshot)
    with pytest.raises(ContextCompactionBlocked, match="source content digest mismatch"):
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
    measure.assert_not_called()

    refresh_reference(snapshot, 5)
    after = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    assert after.projection_id != before.projection_id
    assert after.manifest.snapshot_digest != before.manifest.snapshot_digest
    assert after.manifest.projected_source_indices == before.manifest.projected_source_indices
    assert before.manifest.is_stale([row["reference"] for row in snapshot["records"]], owner="alice")
    cancellation = asyncio.CancelledError()
    original = deepcopy(snapshot)
    with pytest.raises(asyncio.CancelledError) as caught:
        project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=Mock(side_effect=cancellation))
    assert caught.value is cancellation
    assert snapshot == original


def attachment_block(data=b"a", *, label=None, mime="image/png"):
    kind = "audio" if mime.startswith("audio/") else "image_url"
    block = {
        "type": kind,
        kind: {"url": f"data:{mime};base64,{b64encode(data).decode('ascii')}"},
    }
    if label is not None:
        block["attachment_id"] = label
    return block


def attachment_reference(data=b"a", **fields):
    return {"checksum_sha256": hashlib.sha256(data).hexdigest(), **fields}


# The paired check on the accepted Runtime overlay uses this same contract corpus.
ATTACHMENT_CASES = [
    ("image", [attachment_block(label="a")],
     [attachment_reference(attachment_id="a", mime="image/png", size=1)], True),
    ("empty-declarations", [attachment_block()], [], True),
    ("audio", [attachment_block(label="a", mime="audio/wav")],
     [attachment_reference(attachment_id="a", mime=" Audio/WAV ; channels=1", size=1)], True),
    ("native-base64-image", [{
        "type": "image", "id": " a ", "source": {
            "type": "base64", "media_type": "image/png", "data": "YQ==", "id": "a",
        },
    }], [attachment_reference(id="a", mime='IMAGE/PNG; profile="test;value"')], True),
    ("checksum-aliases", [attachment_block()], [attachment_reference(
        sha256=hashlib.sha256(b"a").hexdigest().upper(), hash=f" {hashlib.sha256(b'a').hexdigest()} ",
    )], True),
    ("two-distinct-payloads", [attachment_block(label="a"), attachment_block(b"b", label="b")],
     [attachment_reference(b"b", id="b"), attachment_reference(id="a")], True),
    ("one-block-missing", [attachment_block(label="a")],
     [attachment_reference(id="a"), attachment_reference(b"b", id="b")], False),
    ("no-inline-bytes", [{"type": "text", "text": "media reference only"}],
     [attachment_reference(id="a")], False),
    ("wrong-second-bytes", [attachment_block(label="a"), attachment_block(b"c", label="b")],
     [attachment_reference(id="a"), attachment_reference(b"b", id="b")], False),
    ("correct-id-wrong-checksum", [attachment_block(label="a")],
     [attachment_reference(b"b", id="a", mime="image/png", size=1)], False),
    ("correct-checksum-wrong-id", [attachment_block(label="a")], [attachment_reference(id="b")], False),
    ("missing-checksum", [attachment_block(label="a")], [{"attachment_id": "a"}], False),
    ("conflicting-checksum-aliases", [attachment_block()],
     [attachment_reference(hash=hashlib.sha256(b"b").hexdigest())], False),
    ("malformed-checksum", [attachment_block()], [{"sha256": "a" * 63}], False),
    ("incorrect-mime", [attachment_block()], [attachment_reference(mime="image/jpeg")], False),
    ("incorrect-size", [attachment_block()], [attachment_reference(size=2)], False),
    ("boolean-size", [attachment_block()], [attachment_reference(size=True)], False),
    ("null-size", [attachment_block()], [attachment_reference(size=None)], False),
    ("invalid-mime-parameter", [attachment_block()], [attachment_reference(mime="image/png;")], False),
    ("duplicate-mime-parameters", [attachment_block()],
     [attachment_reference(mime='image/png; x=1; X="2"')], False),
    ("continued-mime-parameter", [attachment_block()],
     [attachment_reference(mime="image/png; x*=value")], False),
    ("malformed-collection-null", [attachment_block()], None, False),
    ("malformed-collection-object", [attachment_block()], {"sha256": "0" * 64}, False),
    ("malformed-collection-string", [attachment_block()], "a", False),
    ("malformed-entry", [attachment_block()], [None], False),
    ("malformed-entry-field", [attachment_block()], [attachment_reference(name=None)], False),
    ("conflicting-id-aliases", [attachment_block()],
     [attachment_reference(id="a", attachment_id=" a ")], False),
    ("conflicting-nested-id", [{
        "type": "image_url", "attachment_id": "a",
        "image_url": {"url": "data:image/png;base64,YQ==", "id": "b"},
    }], [attachment_reference(id="a")], False),
    ("duplicate-declarations", [attachment_block(), attachment_block()],
     [attachment_reference(id="a"), attachment_reference(attachment_id=" a ")], False),
    ("duplicate-inline-labels-surplus", [attachment_block(label="a"), attachment_block(b"b", label=" a ")],
     [attachment_reference(id="a")], False),
    ("anonymous-identical-payloads", [attachment_block(), attachment_block()],
     [attachment_reference(), attachment_reference()], True),
    ("labelled-identical-payloads", [attachment_block(label="a"), attachment_block(label="b")],
     [attachment_reference(id="b"), attachment_reference(id="a")], True),
    ("reassignment", [attachment_block(), attachment_block(label="a")],
     [attachment_reference(mime="image/png", size=1), attachment_reference(id="b")], True),
    ("reassignment-reversed", [attachment_block(label="a"), attachment_block()],
     [attachment_reference(id="b"), attachment_reference(mime="image/png", size=1)], True),
    ("incomplete-assignment", [attachment_block(label="a"), attachment_block(label="c")],
     [attachment_reference(mime="image/png", size=1), attachment_reference(id="b")], False),
    ("incomplete-assignment-reversed", [attachment_block(label="c"), attachment_block(label="a")],
     [attachment_reference(id="b"), attachment_reference(mime="image/png", size=1)], False),
    ("external-reference", [{
        "type": "image_url", "attachment_id": "a", "image_url": {"url": "https://fixture.invalid/a.png"},
    }], [attachment_reference(id="a")], False),
    ("qualified-and-unqualified-inline", [attachment_block(), {
        "type": "input_audio", "input_audio": {"data": "YQ==", "format": "wav"},
    }], [attachment_reference()], False),
]


def set_attachment_evidence(snapshot, index, media, attachments):
    snapshot["records"][index]["metadata"]["attachments"] = deepcopy(attachments)
    set_stored_content(snapshot, index, deepcopy(media))


@pytest.mark.parametrize("name, media, attachments, complete", ATTACHMENT_CASES,
                         ids=[case[0] for case in ATTACHMENT_CASES])
def test_required_attachment_correspondence(name, media, attachments, complete):
    snapshot = fixture_snapshot()
    set_attachment_evidence(snapshot, 5, media, attachments)
    original = deepcopy(snapshot)
    measure = Mock(side_effect=count)
    if complete:
        projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
        assert projection.messages[-1]["content"] == media
        assert projection.messages[-1]["metadata"]["attachments"] == attachments
        assert projection.manifest.projected_source_indices == [0, 2, 3, 4, 5]
        assert projection.manifest.source_message_ids[5] == "message-05"
        assert projection.manifest.snapshot_digest == original["snapshot_digest"]
        assert projection == project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
    else:
        publish = Mock()
        with pytest.raises(ContextCompactionBlocked, match="required source content is unavailable"):
            publish(project_d13_snapshot(snapshot, input_budget=100, measure_input_tokens=measure))
        measure.assert_not_called()
        publish.assert_not_called()
    assert snapshot == original


@pytest.mark.parametrize("index", [1, 2, 4, 5], ids=["protected-user", "carrier", "result", "current"])
def test_mandatory_attachment_must_be_available_in_its_own_occurrence(index):
    snapshot = fixture_snapshot()
    original_reference = deepcopy(snapshot["records"][index]["reference"])
    snapshot["protected_indices"] = [1, 3]
    valid_index = 4 if index == 5 else 5
    set_attachment_evidence(snapshot, valid_index, [attachment_block(b"b")], [attachment_reference(b"b")])
    set_attachment_evidence(
        snapshot, index, [attachment_block(label="a")], [attachment_reference(id="a"), attachment_reference(b"b")],
    )
    reference = dict(snapshot["records"][index]["reference"])
    assert reference.pop("content_digest") != original_reference.pop("content_digest")
    assert reference == original_reference
    assert snapshot["snapshot_digest"] == fixture_digest({
        key: value for key, value in snapshot.items() if key != "snapshot_digest"
    })
    measure = Mock(side_effect=count)
    with pytest.raises(ContextCompactionBlocked, match="required source content is unavailable"):
        project_d13_snapshot(snapshot, input_budget=7, measure_input_tokens=measure)
    measure.assert_not_called()


@pytest.mark.parametrize("complete", [True, False])
def test_dense_identical_inline_occurrences_are_counted_without_reuse(complete):
    snapshot = fixture_snapshot()
    media = [attachment_block()] * (1024 if complete else 1023)
    attachments = [attachment_reference()] * 1024
    set_attachment_evidence(snapshot, 5, media, attachments)
    if complete:
        projection = project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=count)
        assert projection.messages[-1]["content"] == media
    else:
        measure = Mock(side_effect=count)
        with pytest.raises(ContextCompactionBlocked):
            project_d13_snapshot(snapshot, input_budget=6, measure_input_tokens=measure)
        measure.assert_not_called()
