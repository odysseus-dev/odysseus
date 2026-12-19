"""Runtime-only D13 fixture oracle and held SQLite read qualification."""

import asyncio
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import sqlite3
from threading import Event

import pytest
from starlette.requests import Request

from src.agent_runtime.authority import request_authority_for_http
from src.agent_runtime.durability import sources
from src.agent_runtime.durability.contracts import Conflict
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.history_identity import rotate_restored_sessions
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.sources import (
    SourceReferenceV1,
    read_context_snapshot,
    read_source_reference,
    require_context_snapshot_current,
)
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.project_authority import (
    add_project_member,
    bind_session_project,
    create_project,
    revoke_project_member,
)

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


def fixture_authority(owner="alice", session="session-1", project="project-1"):
    ingress = Request({"type": "http", "headers": []})
    ingress.state.current_user = owner
    authority = request_authority_for_http(
        ingress, "same text", owner=ingress.state.current_user, session_id=session, project_id=project,
    )
    return replace(authority, request_id="request-1")


def raw_history(connection):
    return connection.execute("SELECT * FROM chat_messages ORDER BY rowid").fetchall()


def write(path, *sql):
    with closing(sqlite3.connect(path)) as connection, connection:
        for statement in sql:
            connection.execute(statement)


def capture(connection, authority, expected):
    records = expected["records"]
    return read_context_snapshot(
        connection, authority,
        current_request=SourceReferenceV1(**records[expected["current_request_index"]]["reference"]),
        protected=tuple(SourceReferenceV1(**records[index]["reference"])
                        for index in expected["protected_indices"]),
    )


@pytest.fixture
def held_history(tmp_path):
    path = tmp_path / "history.db"
    effects = tmp_path / "effects"
    effects.mkdir()
    expected = fixture_snapshot()
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT NOT NULL);
            CREATE TABLE chat_messages(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
                content TEXT NOT NULL, metadata TEXT, timestamp INTEGER NOT NULL
            );
            INSERT INTO sessions VALUES ('session-1', 'alice'), ('session-2', 'alice');
        """)
        create_project(writer, "project-1", "bob", "Fixture project")
        add_project_member(writer, "project-1", "alice")
        bind_session_project(writer, "session-1", "project-1", "bob")
        for index, row in enumerate(expected["records"]):
            raw_metadata = json.dumps(row["metadata"], ensure_ascii=False) if row["metadata"] is not None else None
            writer.execute("INSERT INTO chat_messages VALUES (?, 'session-1', ?, ?, ?, ?)",
                           (row["reference"]["message_id"], row["message"]["role"], row["body"], raw_metadata, index))
        original_history = raw_history(writer)

    ownership = LocalDomainOwnership.acquire(path, effects, enabled=True)
    store = ExecutionStore(
        lambda: sqlite3.connect(path, isolation_level=None),
        settings=StorageSettings("WAL", "FULL", 100),
        ownership=ownership,
        session_binding=lambda c, o, s: c.execute(
            "SELECT 1 FROM sessions WHERE owner=? AND id=?", (o, s)
        ).fetchone() is not None,
        evidence=EffectEvidence(effects), enabled=True,
    )
    store.initialize()
    with closing(sqlite3.connect(path)) as writer, writer:
        assert raw_history(writer) == original_history
        assert writer.execute("SELECT count(*) FROM b2_message_incarnations").fetchone() == (11,)
        writer.execute("UPDATE b2_session_incarnations SET incarnation=? WHERE session_id='session-1'", ("a" * 32,))
        writer.executemany("UPDATE b2_message_incarnations SET incarnation=? WHERE message_id=?",
                           [(r["reference"]["message_incarnation"], r["reference"]["message_id"])
                            for r in expected["records"]])
    yield path, store, fixture_authority(), expected


@pytest.mark.parametrize("tie", [False, True], ids=["timestamps", "timestamp-tie"])
def test_r1_exact_oracle_and_legacy_references(held_history, tie):
    path, store, authority, expected = held_history
    if tie:
        write(path, "UPDATE chat_messages SET timestamp=2 WHERE id='message-03'")
    with store.inspect_snapshot() as connection:
        rows = raw_history(connection)
        snapshot = capture(connection, authority, expected)
        assert snapshot == expected
        assert snapshot["snapshot_digest"] == "dd5ce81604dab75734c4ee7e3177ec08254cb8f116fc0fc076c229115c645d1e"
        assert snapshot["records"][1]["body"] == snapshot["records"][5]["body"]
        assert snapshot["records"][1]["reference"] != snapshot["records"][5]["reference"]
        assert snapshot["records"][0]["metadata"] is None and snapshot["records"][1]["metadata"] == {}
        assert snapshot["records"][2]["message"]["tool_calls"][0]["function"]["arguments"] == '{ "n": 1 }'
        assert [record["message"]["tool_call_id"] for record in snapshot["records"][3:5]] == ["b", "a"]
        assert snapshot["records"][5]["metadata"]["_tool_approval_chat_session_granted"] is True
        assert snapshot["records"][5]["message"].keys() == {"role", "content"}
        for row in snapshot["records"]:
            reference = row["reference"]
            assert read_source_reference(connection, authority, reference["message_id"]) == SourceReferenceV1(**reference)
        snapshot["records"][2]["message"]["tool_calls"][0]["function"]["arguments"] = "{}"
        assert snapshot["records"][2]["metadata"]["tool_calls"][0]["function"]["arguments"] == '{ "n": 1 }'
    with store.inspect_snapshot() as connection:
        assert raw_history(connection) == rows
        assert connection.execute("SELECT count(*) FROM b2_events").fetchone() == (0,)
        assert capture(connection, authority, expected) == expected


def test_r1_unbound_scope_and_null_metadata_digest(held_history):
    path, store, authority, _ = held_history
    write(path, "DELETE FROM session_projects", "UPDATE chat_messages SET metadata=NULL WHERE id='message-01'")
    authority = replace(authority, project_id=None)
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-01")
        snapshot = read_context_snapshot(connection, authority, current_request=request)
        assert snapshot["project_id"] is None and snapshot["project_revision"] is None
    write(path, """UPDATE chat_messages SET metadata='{}' WHERE id='message-01'""")
    with store.inspect_snapshot() as connection:
        updated = read_source_reference(connection, authority, "message-01")
        assert updated.content_digest != request.content_digest
        assert read_context_snapshot(connection, authority, current_request=updated)["records"][1]["metadata"] == {}


@pytest.mark.parametrize(("owner", "session", "project", "match"), [
    ("bob", "session-1", "project-1", "session incarnation"),
    ("alice", "session-2", None, "source unavailable"),
    ("alice", "missing", "project-1", "session incarnation"),
    ("alice", "session-1", "elsewhere", "differs from ingress"),
    ("alice", "session-1", None, "differs from ingress"),
    ("alice", "session-2", "project-1", "differs from ingress"),
])
def test_r2_authority_requires_exact_owner_session_and_project(held_history, owner, session, project, match):
    _, store, _, expected = held_history
    with store.inspect_snapshot() as connection:
        with pytest.raises(Conflict, match=match) as refused:
            capture(connection, fixture_authority(owner, session, project), expected)
    assert "same text" not in str(refused.value)


@pytest.mark.parametrize(("sql", "message"), [
    ("DELETE FROM sessions WHERE id='session-1'", "session incarnation"),
    ("DELETE FROM project_members WHERE user_id='alice'", "project membership"),
    ("DELETE FROM b2_session_incarnations WHERE session_id='session-1'", "session incarnation"),
    ("UPDATE b2_session_incarnations SET incarnation=upper(incarnation) WHERE session_id='session-1'", "session incarnation"),
    ("DELETE FROM b2_message_incarnations WHERE message_id='message-10'", "row or its identity"),
    ("UPDATE b2_message_incarnations SET incarnation=printf('%032s','x') WHERE message_id='message-10'", "row or its identity"),
    ("""UPDATE chat_messages SET metadata='{"owner":"other"}' WHERE id='message-09'""", "authoritative scope"),
    ("""UPDATE chat_messages SET metadata='{"session_id":"other"}' WHERE id='message-09'""", "authoritative scope"),
    ("""UPDATE chat_messages SET metadata='{"project_id":"other"}' WHERE id='message-09'""", "authoritative scope"),
    ("UPDATE chat_messages SET content='rewritten current' WHERE id='message-05'", "Selected persisted source changed"),
    ("UPDATE chat_messages SET content='rewritten protected' WHERE id='message-03'", "Selected persisted source changed"),
])
def test_r2_invalid_or_stale_evidence(held_history, sql, message):
    path, store, authority, expected = held_history
    write(path, sql)
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match=message):
        capture(connection, authority, expected)


def test_r2_revoked_membership_and_metadata_only_project(held_history):
    path, store, authority, expected = held_history
    with closing(sqlite3.connect(path)) as writer, writer:
        revoke_project_member(writer, "project-1", "alice")
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match="project membership"):
        capture(connection, authority, expected)
    write(path, "DELETE FROM session_projects",
          """UPDATE chat_messages SET metadata='{"project_id":"project-1"}' WHERE id='message-01'""")
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match="authoritative scope"):
        capture(connection, replace(authority, project_id=None), expected)


def test_r2_only_distinct_exact_references_are_accepted(held_history):
    _, store, authority, expected = held_history
    request = SourceReferenceV1(**expected["records"][5]["reference"])
    extra = SourceReferenceV1(**expected["records"][3]["reference"])
    other = SourceReferenceV1(**expected["records"][0]["reference"])
    with store.inspect_snapshot() as connection:
        for protected in ((request,), (extra, extra)):
            with pytest.raises(Conflict, match="distinct"):
                read_context_snapshot(connection, authority, current_request=request, protected=protected)
        for forged in (replace(request, revision=1), replace(request, format_version=True),
                       replace(request, message_incarnation="f" * 32)):
            with pytest.raises(Conflict, match="changed"):
                read_context_snapshot(connection, authority, current_request=forged)
        sorted_selection = read_context_snapshot(connection, authority, current_request=request, protected=(extra, other))
        assert sorted_selection["protected_indices"] == [0, 3]


@pytest.mark.parametrize(("statements", "message"), [
    (("UPDATE chat_messages SET content='edited' WHERE id='message-09'",), "snapshot changed"),
    (("DELETE FROM chat_messages WHERE id='message-09'",), "snapshot changed"),
    (("INSERT INTO chat_messages VALUES ('append','session-1','user','added',NULL,15)",), "snapshot changed"),
    (("UPDATE chat_messages SET timestamp=-1 WHERE id='message-09'",), "snapshot changed"),
    (("CREATE TEMP TABLE copied AS SELECT * FROM chat_messages WHERE id='message-09'",
      "DELETE FROM chat_messages WHERE id='message-09'",
      "INSERT INTO chat_messages SELECT * FROM copied"), "snapshot changed"),
    (("""UPDATE chat_messages SET metadata='{"source":"other"}' WHERE id='message-09'""",), "snapshot changed"),
    (("DELETE FROM chat_messages WHERE id='message-05'",
      """INSERT INTO chat_messages VALUES ('message-05','session-1','user','same text',
                                          '{"_tool_approval_chat_session_granted":true}',5)"""),
     "Selected persisted source changed"),
    (("UPDATE b2_session_incarnations SET incarnation=lower(hex(randomblob(16)))",), "Selected persisted source changed"),
    (("UPDATE projects SET revision=revision+1",), "snapshot changed"),
])
def test_r3_fresh_recheck_rejects_any_visible_change(held_history, statements, message):
    path, store, authority, expected = held_history
    with store.inspect_snapshot() as connection:
        original = capture(connection, authority, expected)
    write(path, *statements)
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match=message):
        require_context_snapshot_current(connection, authority, original)


def test_r3_fresh_recheck_accepts_same_view_and_rejects_tampered_detached_data(held_history):
    path, store, authority, expected = held_history
    with store.inspect_snapshot() as connection:
        original = capture(connection, authority, expected)
    write(path, "UPDATE chat_messages SET timestamp=-1 WHERE id='message-00'")
    with store.inspect_snapshot() as connection:
        assert require_context_snapshot_current(connection, authority, original) is None
    for changes in ({"protected_indices": [True]}, {"format_version": True},
                    {"records": tuple(original["records"])},
                    {"snapshot_digest": "b" * 64}, {"extra": None}):
        with store.inspect_snapshot() as connection, pytest.raises(Conflict):
            require_context_snapshot_current(connection, authority, {**original, **changes})
    tampered = deepcopy(original)
    tampered["records"][2]["message"]["tool_calls"][0]["function"]["arguments"] = "{}"
    with store.inspect_snapshot() as connection, pytest.raises(Conflict):
        require_context_snapshot_current(connection, authority, tampered)


def test_r4_single_pinned_wal_view_through_concurrent_commit(held_history):
    path, store, authority, expected = held_history
    reached_project_check = Event()
    committed = Event()

    def writer():
        assert reached_project_check.wait(5)
        try:
            write(path, "UPDATE projects SET revision=4",
                  "UPDATE chat_messages SET content='later WAL body' WHERE id='message-09'")
        finally:
            committed.set()

    def between_reads(statement):
        if "SELECT project_id FROM main.session_projects" in statement:
            reached_project_check.set()
            committed.wait(5)

    with ThreadPoolExecutor(max_workers=1) as workers:
        change = workers.submit(writer)
        with store.inspect_snapshot() as connection:
            connection.set_trace_callback(between_reads)
            try:
                old = capture(connection, authority, expected)
            finally:
                connection.set_trace_callback(None)
            change.result(timeout=5)
            assert old == expected
            assert connection.execute("SELECT revision FROM main.projects").fetchone() == (3,)
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match="snapshot changed"):
        require_context_snapshot_current(connection, authority, old)


@pytest.mark.parametrize(("role", "body", "metadata", "match"), [
    ("user", "same text", '{"a":{"b":1,"b":2}}', "strict projection"),
    ("user", "same text", '{"a":NaN}', "strict projection"),
    ("user", "same text", '{"a":1e999}', "strict projection"),
    ("user", "same text", '[1]', "metadata is not an object"),
    ("user", "same text", '{"a":', "strict projection"),
    ("user", "same text", '{"redacted":true}', "unavailable or unsupported"),
    ("user", "same text", '{"attachments":[{"attachment_id":"fixture"}]}', "unavailable or unsupported"),
    ("user", "[1 inline media payload omitted]", None, "unavailable or unsupported"),
    ("user", '[{"type":"text","text":"a","text":"b"}]', None, "strict projection"),
    ("user", '[{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"},"extra":NaN}]',
     None, "strict projection"),
    ("user", "same text", '{"_agent_injected":true}', "direct user"),
    ("user", "same text", '{"_harness_control":true}', "direct user"),
    ("user", "same text", '{"source":"slash"}', "direct user"),
    ("user", "same text", '{"trusted":false,"source":"wrapper"}', "direct user"),
    ("user", "same text", '{"trusted":false,"tool_gate_untrusted":true}', "direct user"),
    ("user", "  ", None, "direct user"),
    ("user", '[{"type":"text","text":" "}]', None, "direct user"),
    ("assistant", "same text", None, "direct user"),
    ("other", "same text", None, "row or its identity"),
    ("user", "same text", '{"name":null}', "native message field"),
    ("user", "same text", '{"reasoning_content":[]}', "native message field"),
    ("user", "same text", '{"tool_call_id":"outside tool role"}', "tool result identity"),
    ("assistant", "same text", '{"tool_calls":[]}', "tool call carrier"),
    ("assistant", "same text", '{"tool_calls":[{"id":"dup","function":{"name":"lookup","arguments":{}}}]}',
     "ambiguous stored tool call"),
    ("user", "same text", '{"tool_events":[{"content":"lossy replay"}]}', "unavailable or unsupported"),
])
def test_r4_uncapturable_rows_are_rejected_without_partial_data(held_history, role, body, metadata, match):
    path, store, authority, expected = held_history
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET role=?, content=?, metadata=? WHERE id='message-05'",
                       (role, body, metadata))
    with store.inspect_snapshot() as connection:
        token, = connection.execute("SELECT incarnation FROM b2_message_incarnations WHERE message_id='message-05'").fetchone()
        prior = expected["records"][5]["reference"]
        # Legacy resolution has a weaker contract. Build the exact selected
        # reference independently so the D13 row path detects corruption.
        reference = replace(SourceReferenceV1(**prior), message_incarnation=token)
        try:
            decoded = json.loads(metadata) if metadata is not None else None
            reference = replace(reference, content_digest=fixture_digest({
                "version": 1, "owner": "alice", "session_id": "session-1", "message_id": "message-05",
                "revision": None, "role": role, "content": body, "metadata": decoded,
            }))
        except ValueError:
            pass
        with pytest.raises(Conflict, match=match):
            read_context_snapshot(connection, authority, current_request=reference)


@pytest.mark.parametrize(("body", "expected_content"), [
    ('[{"type":"text","text":"hello"},{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA","detail":"high"}}]',
     [{"type": "text", "text": "hello"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA", "detail": "high"}}]),
    ('[{"type":"schema","properties":[]}]', '[{"type":"schema","properties":[]}]'),
])
def test_r4_lossless_multimodal_and_native_fields(held_history, body, expected_content):
    path, store, authority, _ = held_history
    metadata = {"name": " original name ", "reasoning_content": " original reasoning "}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?, metadata=? WHERE id='message-05'",
                       (body, json.dumps(metadata)))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        record = read_context_snapshot(connection, authority, current_request=request)["records"][5]
        assert record["body"] == body
        assert record["message"] == {"role": "user", "content": expected_content, **metadata}


@pytest.mark.parametrize(("metadata", "eligible"), [
    ({"trusted": True, "tool_gate_untrusted": True}, True),
    ({"tool_gate_untrusted": True}, True),
    ({"trusted": False, "source": "", "tool_gate_untrusted": False}, True),
    ({"trusted": False, "tool_gate_untrusted": True}, False),
    ({"trusted": False, "source": "wrapper", "tool_gate_untrusted": False}, False),
])
def test_r4_current_request_matches_frozen_marker_predicate(held_history, metadata, eligible):
    path, store, authority, expected = held_history
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET metadata=? WHERE id='message-05'", (json.dumps(metadata),))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        protected = SourceReferenceV1(**expected["records"][3]["reference"])
        if not eligible:
            with pytest.raises(Conflict, match="direct user"):
                read_context_snapshot(connection, authority, current_request=request, protected=(protected,))
            return
        snapshot = read_context_snapshot(connection, authority, current_request=request, protected=(protected,))
        assert snapshot["current_request_index"] == 5 and snapshot["protected_indices"] == [3]
        row = snapshot["records"][5]
        assert row["reference"]["message_id"] == "message-05"
        assert row["body"] == snapshot["records"][1]["body"] == "same text"
        assert row["metadata"] == metadata


@pytest.mark.parametrize("block", [
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ==", "detail": "high"}},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="}},
    {"type": "audio", "audio": {"url": "data:audio/wav;base64,YQ=="}},
], ids=["inline-image-url", "native-inline-image", "inline-audio"])
def test_r4_supported_inline_media_is_the_exact_persisted_request(held_history, block):
    path, store, authority, _ = held_history
    body = json.dumps([block], separators=(",", ":"))
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=? WHERE id='message-05'", (body,))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        snapshot = read_context_snapshot(connection, authority, current_request=request)
    assert snapshot["current_request_index"] == 5
    assert snapshot["records"][5]["body"] == body
    assert snapshot["records"][5]["message"] == {"role": "user", "content": [block]}


@pytest.mark.parametrize("block", [
    {"type": "image", "attachment_id": "absent-fixture"},
    {"type": "image_url"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,???"}},
    {"type": "image_url", "image_url": {"url": "data:audio/wav;base64,YQ=="}},
    {"type": "image_url", "image_url": {"url": "https://fixture.invalid/unverified.png"}},
    {"type": "image", "source": {"type": "base64", "media_type": "image/png"}},
    {"type": "audio", "audio": {"url": "[inline media omitted from persisted history]"}},
    {"type": "input_image", "file_id": "absent-fixture"},
    {"type": "input_audio", "id": "absent-fixture"},
    {"type": "document", "source": {"type": "file", "id": "absent-fixture"}},
    {"type": "file", "file": {"file_id": "absent-fixture"}},
], ids=["attachment-only", "empty-object", "empty-bytes", "bad-base64", "wrong-mime", "remote",
        "missing-image-data", "omission-marker", "input-image", "input-audio", "document", "file"])
def test_r4_required_media_refuses_unavailable_payload(held_history, block):
    path, store, authority, _ = held_history
    body = json.dumps([block], separators=(",", ":"))
    metadata = json.dumps({"attachments": [{"attachment_id": "absent-fixture"}]})
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'", (body, metadata))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


@pytest.mark.parametrize("protect", [False, True], ids=["optional-row", "protected-row"])
def test_r4_valid_inline_block_cannot_hide_missing_media_in_same_row(held_history, protect):
    path, store, authority, _ = held_history
    body = json.dumps([
        {"type": "text", "text": "inspect both images"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        {"type": "image", "attachment_id": "absent-fixture"},
    ], separators=(",", ":"))
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=? WHERE id='message-09'", (body,))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        protected = (read_source_reference(connection, authority, "message-09"),) if protect else ()
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request, protected=protected)


def test_r4_attachment_metadata_without_media_is_refused(held_history):
    path, store, authority, _ = held_history
    body = "text with attachment metadata only"
    metadata = json.dumps({"attachments": [{"attachment_id": "absent-fixture"}]})
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'", (body, metadata))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


@pytest.mark.parametrize("meta_variant", [
    {"attachments": [{"attachment_id": "unresolved-media"}]},
    {"attachments": [{"attachment_id": "unresolved-media", "checksum_sha256": "0" * 64}]},
    {"attachments": [{"attachment_id": "unresolved-media", "checksum_sha256": hashlib.sha256(b"a").hexdigest(), "mime": "audio/wav"}]},
    {"attachments": [{"attachment_id": "unresolved-media", "checksum_sha256": hashlib.sha256(b"a").hexdigest(), "size": 9999}]},
], ids=["missing-checksum-and-id", "mismatched-checksum", "mismatched-mime", "mismatched-size"])
def test_r4_valid_inline_media_with_unresolved_attachment_is_refused(held_history, meta_variant):
    path, store, authority, _ = held_history
    body = json.dumps([
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    ], separators=(",", ":"))
    metadata = json.dumps(meta_variant)
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'", (body, metadata))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


@pytest.mark.parametrize(("block", "meta_entry"), [
    (
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ==", "detail": "high"}},
        {"attachment_id": "att-01", "name": "pic.png", "mime": "image/png", "size": 1,
         "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    ),
    (
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="},
         "attachment_id": "att-02"},
        {"attachment_id": "att-02", "name": "screenshot.png", "mime": "image/png",
         "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    ),
    (
        {"type": "audio", "audio": {"url": "data:audio/wav;base64,YQ=="}},
        {"attachment_id": "audio-01", "name": "voice.wav", "mime": "audio/wav", "size": 1,
         "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    ),
], ids=["image-checksum-match", "image-id-match", "audio-checksum-match"])
def test_r4_valid_inline_media_with_corresponding_attachment_succeeds(held_history, block, meta_entry):
    path, store, authority, _ = held_history
    body = json.dumps([block], separators=(",", ":"))
    metadata = {"attachments": [meta_entry]}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'",
                       (body, json.dumps(metadata)))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        snapshot = read_context_snapshot(connection, authority, current_request=request)
    assert snapshot["current_request_index"] == 5
    assert snapshot["records"][5]["body"] == body
    assert snapshot["records"][5]["metadata"] == metadata
    assert snapshot["records"][5]["message"]["role"] == "user"
    assert snapshot["records"][5]["message"]["content"] == [block]


def test_r4_multiple_attachments_with_one_unavailable_is_refused(held_history):
    path, store, authority, _ = held_history
    body = json.dumps([
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    ], separators=(",", ":"))
    # One corresponding attachment, one unavailable attachment
    metadata = json.dumps({
        "attachments": [
            {"attachment_id": "att-01", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
            {"attachment_id": "att-02"},
        ]
    })
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'", (body, metadata))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


def test_r4_mixed_text_inline_media_and_attachments(held_history):
    path, store, authority, _ = held_history
    content = [
        {"type": "text", "text": "mixed text and media"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
    ]
    body = json.dumps(content, separators=(",", ":"))
    good_meta = {"attachments": [{"attachment_id": "att-01", "checksum_sha256": hashlib.sha256(b"a").hexdigest()}]}
    bad_meta = {"attachments": [{"attachment_id": "att-unresolved"}]}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'",
                       (body, json.dumps(good_meta)))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        snapshot = read_context_snapshot(connection, authority, current_request=request)
    assert snapshot["current_request_index"] == 5
    assert snapshot["records"][5]["body"] == body
    assert snapshot["records"][5]["metadata"] == good_meta

    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET metadata=? WHERE id='message-05'", (json.dumps(bad_meta),))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


@pytest.mark.parametrize("target_id", ["message-09", "message-04", "message-02"],
                         ids=["protected-user", "tool-result", "assistant-tool-carrier"])
def test_r4_protected_row_or_tool_with_incomplete_media_refuses_capture(held_history, target_id):
    path, store, authority, _ = held_history
    # If any row in records (user, tool, assistant) has unresolved attachment metadata, capture refuses
    bad_meta = json.dumps({"attachments": [{"attachment_id": "unresolved-fixture"}]})
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET metadata=? WHERE id=?", (bad_meta, target_id))
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        protected = (read_source_reference(connection, authority, "message-09"),)
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request, protected=protected)


def test_r4_deterministic_reconstruction_and_freshness_invalidation_for_attachment_media(held_history):
    path, store, authority, _ = held_history
    body = json.dumps([
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
    ], separators=(",", ":"))
    meta = {"attachments": [{"attachment_id": "att-01", "checksum_sha256": hashlib.sha256(b"a").hexdigest()}]}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'",
                       (body, json.dumps(meta)))

    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        snap1 = read_context_snapshot(connection, authority, current_request=request)
        snap2 = read_context_snapshot(connection, authority, current_request=request)
    assert snap1 == snap2
    assert snap1["snapshot_digest"] == snap2["snapshot_digest"]

    # Freshness check in fresh read transaction succeeds before mutation
    with store.inspect_snapshot() as connection:
        require_context_snapshot_current(connection, authority, snap1)

    # Invalidate by changing metadata to another valid attachment state (different name/id)
    mutated_valid_meta = {"attachments": [
        {"attachment_id": "att-01-renamed", "name": "renamed.png", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    ]}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET metadata=? WHERE id='message-05'",
                       (json.dumps(mutated_valid_meta),))
    with store.inspect_snapshot() as connection:
        with pytest.raises(Conflict, match="(?:Selected persisted source changed|snapshot changed)"):
            require_context_snapshot_current(connection, authority, snap1)

    # Invalidate by adding an unresolved attachment to metadata in DB
    mutated_invalid_meta = {"attachments": [
        {"attachment_id": "att-01", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
        {"attachment_id": "att-extra-missing"},
    ]}
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET metadata=? WHERE id='message-05'",
                       (json.dumps(mutated_invalid_meta),))
    with store.inspect_snapshot() as connection:
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            require_context_snapshot_current(connection, authority, snap1)


def test_r4_refusal_does_not_mutate_authoritative_history(held_history):
    path, store, authority, _ = held_history
    # Record database state before refusal
    with closing(sqlite3.connect(path)) as reader:
        before_rows = reader.execute("SELECT id, session_id, role, content, metadata, timestamp FROM chat_messages ORDER BY rowid").fetchall()

    body = json.dumps([{"type": "image", "attachment_id": "unresolved"}])
    metadata = json.dumps({"attachments": [{"attachment_id": "unresolved"}]})
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("UPDATE chat_messages SET content=?,metadata=? WHERE id='message-05'", (body, metadata))
    with closing(sqlite3.connect(path)) as reader:
        seeded_rows = reader.execute("SELECT id, session_id, role, content, metadata, timestamp FROM chat_messages ORDER BY rowid").fetchall()

    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)

    # Verify rows in DB remain byte-for-byte identical after refusal
    with closing(sqlite3.connect(path)) as reader:
        after_rows = reader.execute("SELECT id, session_id, role, content, metadata, timestamp FROM chat_messages ORDER BY rowid").fetchall()
    assert seeded_rows == after_rows


def test_r4_missing_exchange_member_is_never_synthesized(held_history):
    path, store, authority, expected = held_history
    write(path, "DELETE FROM chat_messages WHERE id='message-04'")
    with store.inspect_snapshot() as connection:
        snapshot = capture(connection, authority, expected)
    assert [r["message"]["tool_call_id"] for r in snapshot["records"] if r["message"]["role"] == "tool"] == ["b", "c"]
    assert snapshot["current_request_index"] == 4


def test_r5_caller_must_own_active_query_only_transaction(held_history):
    path, _, authority, expected = held_history
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        with pytest.raises(Conflict, match="active query-only"):
            capture(connection, authority, expected)
        connection.execute("PRAGMA query_only=ON")
        with pytest.raises(Conflict, match="active query-only"):
            capture(connection, authority, expected)
        connection.execute("PRAGMA query_only=OFF")
        connection.execute("BEGIN")
        with pytest.raises(Conflict, match="active query-only"):
            capture(connection, authority, expected)
        assert connection.in_transaction
        connection.execute("PRAGMA query_only=ON")
        with pytest.raises(ValueError, match="references"):
            read_context_snapshot(connection, authority, current_request="message-05")
        assert capture(connection, authority, expected) == expected
        assert connection.in_transaction and connection.execute("PRAGMA query_only").fetchone() == (1,)


@pytest.mark.parametrize("fault", ["sqlite", "cancellation"])
def test_r5_operational_failure_or_cancellation_propagates_and_closes_connection(held_history, fault):
    path, store, authority, expected = held_history
    cancelled = asyncio.CancelledError("fixture capture cancelled")

    class InterruptibleConnection(sqlite3.Connection):
        fail_reads = False

        def execute(self, statement, *args):
            if self.fail_reads and "FROM main.chat_messages m" in statement:
                raise cancelled
            return super().execute(statement, *args)

    raw = sqlite3.connect(path, isolation_level=None, factory=InterruptibleConnection)
    original_factory = store.factory
    store.factory = lambda: raw
    with pytest.raises(sqlite3.DatabaseError if fault == "sqlite" else asyncio.CancelledError) as caught:
        with store.inspect_snapshot() as connection:
            if fault == "sqlite":
                connection.set_authorizer(lambda op, table, *_: (
                    sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_READ and table == "chat_messages"
                    else sqlite3.SQLITE_OK))
            else:
                connection.fail_reads = True
            capture(connection, authority, expected)
    if fault == "sqlite":
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_AUTH
    else:
        assert caught.value is cancelled
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        raw.execute("SELECT 1")
    store.factory = original_factory
    with store.inspect_snapshot() as connection:
        assert capture(connection, authority, expected) == expected


def test_r5_restore_rotation_and_new_ingress_require_new_capture(held_history):
    path, store, authority, expected = held_history
    with store.inspect_snapshot() as connection:
        old_snapshot = capture(connection, authority, expected)
    new_authority = replace(authority, request_id="new-ingress")
    with store.inspect_snapshot() as connection, pytest.raises(Conflict, match="snapshot changed"):
        require_context_snapshot_current(connection, new_authority, old_snapshot)
    with closing(sqlite3.connect(path)) as writer, writer:
        rotate_restored_sessions(writer)
    with store.inspect_snapshot() as connection:
        with pytest.raises(Conflict, match="Selected persisted source changed"):
            require_context_snapshot_current(connection, new_authority, old_snapshot)
        request = read_source_reference(connection, new_authority, "message-05")
        fresh = read_context_snapshot(connection, new_authority, current_request=request)
    assert fresh["session_incarnation"] != old_snapshot["session_incarnation"]
    assert fresh["request_id"] == "new-ingress"
    assert [r["body"] for r in fresh["records"]] == [r["body"] for r in old_snapshot["records"]]


# --- Wave 2 Attachment-Completeness Remediation Regression Tests (R1, R2, R3) ---


def _set_message_05(path, content, metadata):
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(
            "UPDATE chat_messages SET content=?, metadata=? WHERE id='message-05'",
            (json.dumps(content, separators=(",", ":")), json.dumps(metadata) if metadata is not None else None),
        )


def _assert_capture_refused(held_history, content, metadata):
    path, store, authority, _ = held_history
    _set_message_05(path, content, metadata)
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        with pytest.raises(Conflict, match="unavailable or unsupported"):
            read_context_snapshot(connection, authority, current_request=request)


def _assert_capture_accepted(held_history, content, metadata):
    path, store, authority, _ = held_history
    _set_message_05(path, content, metadata)
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        snapshot = read_context_snapshot(connection, authority, current_request=request)
    assert snapshot["current_request_index"] == 5
    return snapshot


def test_r1_matching_id_but_incorrect_bytes_refused(held_history):
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "att-01"}]
    wrong_hash = hashlib.sha256(b"different").hexdigest()
    metadata = {"attachments": [{"attachment_id": "att-01", "checksum_sha256": wrong_hash}]}
    _assert_capture_refused(held_history, content, metadata)


def test_r1_matching_id_and_size_but_missing_checksum_refused(held_history):
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "att-01"}]
    metadata = {"attachments": [{"attachment_id": "att-01", "size": 1}]}
    _assert_capture_refused(held_history, content, metadata)


def test_r1_correct_bytes_and_matching_checksum_without_declared_id_accepted(held_history):
    digest = hashlib.sha256(b"a").hexdigest()
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]
    metadata = {"attachments": [{"checksum_sha256": digest, "mime": "image/png"}]}
    _assert_capture_accepted(held_history, content, metadata)


def test_r1_correct_bytes_matching_checksum_and_matching_id_accepted(held_history):
    digest = hashlib.sha256(b"a").hexdigest()
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "att-01"}]
    metadata = {"attachments": [{"attachment_id": "att-01", "checksum_sha256": digest, "mime": "image/png"}]}
    _assert_capture_accepted(held_history, content, metadata)


def test_r1_conflicting_inline_id_vs_metadata_id_refused(held_history):
    digest = hashlib.sha256(b"a").hexdigest()
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "inline-id"}]
    metadata = {"attachments": [{"attachment_id": "meta-id", "checksum_sha256": digest}]}
    _assert_capture_refused(held_history, content, metadata)


def test_r1_duplicate_attachment_ids_in_metadata_refused(held_history):
    digest_a = hashlib.sha256(b"a").hexdigest()
    digest_b = hashlib.sha256(b"b").hexdigest()
    content = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,Yg=="}},
    ]
    metadata = {"attachments": [
        {"attachment_id": "dup-id", "checksum_sha256": digest_a},
        {"attachment_id": "dup-id", "checksum_sha256": digest_b},
    ]}
    _assert_capture_refused(held_history, content, metadata)


def test_r1_duplicate_inline_ids_in_content_refused(held_history):
    digest = hashlib.sha256(b"a").hexdigest()
    content = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "dup-inline"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}, "attachment_id": "dup-inline"},
    ]
    metadata = {"attachments": [
        {"attachment_id": "dup-inline", "checksum_sha256": digest},
    ]}
    _assert_capture_refused(held_history, content, metadata)


@pytest.mark.parametrize("bad_meta_entry", [
    {"size": "bad", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"size": -1, "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"size": 1.0, "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"size": True, "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"checksum_sha256": "bad"},
    {"checksum_sha256": 123},
    {"mime": [], "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"mime": "", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
    {"checksum_sha256": hashlib.sha256(b"a").hexdigest(), "sha256": hashlib.sha256(b"b").hexdigest()},
    {"attachment_id": "id-1", "id": "id-2", "checksum_sha256": hashlib.sha256(b"a").hexdigest()},
])
def test_r2_malformed_metadata_entry_refused(held_history, bad_meta_entry):
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]
    metadata = {"attachments": [bad_meta_entry]}
    _assert_capture_refused(held_history, content, metadata)


@pytest.mark.parametrize("bad_attachments_field", [
    None,
    "bad",
    [None],
    {},
    [123],
])
def test_r2_malformed_attachments_field_refused(held_history, bad_attachments_field):
    content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]
    metadata = {"attachments": bad_attachments_field}
    _assert_capture_refused(held_history, content, metadata)


def test_r3_complete_matching_succeeds_when_order_reversed(held_history):
    hash_a = hashlib.sha256(b"a").hexdigest()
    hash_b = hashlib.sha256(b"b").hexdigest()
    content = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,Yg=="}},
    ]
    metadata = {"attachments": [
        {"checksum_sha256": hash_b, "name": "second.png"},
        {"checksum_sha256": hash_a, "name": "first.png"},
    ]}
    _assert_capture_accepted(held_history, content, metadata)


def test_r3_matching_succeeds_two_identical_byte_attachments_with_different_labels_reversed(held_history):
    common_hash = hashlib.sha256(b"shared-payload").hexdigest()
    b64_payload = "c2hhcmVkLXBheWxvYWQ="  # "shared-payload"
    content = [
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_payload}"}, "attachment_id": "label-1"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_payload}"}, "attachment_id": "label-2"},
    ]
    metadata = {"attachments": [
        {"attachment_id": "label-2", "checksum_sha256": common_hash},
        {"attachment_id": "label-1", "checksum_sha256": common_hash},
    ]}
    _assert_capture_accepted(held_history, content, metadata)


@pytest.mark.parametrize("attachments_order", [
    ["a", "b", "c"],
    ["c", "b", "a"],
])
def test_r3_incomplete_matching_is_rejected_regardless_of_order(held_history, attachments_order):
    hashes = {
        "a": hashlib.sha256(b"a").hexdigest(),
        "b": hashlib.sha256(b"b").hexdigest(),
        "c": hashlib.sha256(b"c").hexdigest(),
    }
    content = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,Yg=="}},
    ]
    metadata = {"attachments": [
        {"attachment_id": f"att-{key}", "checksum_sha256": hashes[key]}
        for key in attachments_order
    ]}
    _assert_capture_refused(held_history, content, metadata)


def test_r3_large_candidate_set_bipartite_matching_fast_deterministic(held_history):
    import time
    num_items = 8
    content = []
    attachments = []
    import base64
    for i in range(num_items):
        item_bytes = f"payload-{i}".encode("utf-8")
        b64_str = base64.b64encode(item_bytes).decode("ascii")
        h = hashlib.sha256(item_bytes).hexdigest()
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64_str}"},
            "attachment_id": f"att-{i}",
        })
        attachments.append({
            "attachment_id": f"att-{i}",
            "checksum_sha256": h,
            "size": len(item_bytes),
            "mime": "image/png",
        })
    # Reverse metadata attachments order
    metadata = {"attachments": list(reversed(attachments))}

    start_time = time.monotonic()
    _assert_capture_accepted(held_history, content, metadata)
    elapsed = time.monotonic() - start_time
    assert elapsed < 1.0, f"Bipartite matching took {elapsed:.2f}s, expected < 1.0s"


_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgZGAAAAAHAALpEtlMAAAAAElFTkSuQmCC"
_PNG_BYTES = b64decode(_PNG_BASE64, validate=True)
_PNG_SHA256 = hashlib.sha256(_PNG_BYTES).hexdigest()


def _png_block(label=None, mime="image/png"):
    block = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{_PNG_BASE64}"}}
    if label is not None:
        block["attachment_id"] = label
    return block


@pytest.mark.parametrize(("count", "complete"), [(1024, True), (4096, True), (4096, False)])
def test_r4_dense_attachment_occurrences_use_counted_groups(held_history, monkeypatch, count, complete):
    path, store, authority, _ = held_history
    content = [_png_block() for _ in range(count)]
    if not complete:
        # Keep the same total count and checksum. This labeled copy cannot
        # fill the missing anonymous slot for any of the declared IDs.
        content[-1] = _png_block("undeclared")
    metadata = {"attachments": [
        {"attachment_id": f"upload-{index}", "checksum_sha256": _PNG_SHA256,
         "mime": "image/png", "size": len(_PNG_BYTES)}
        for index in range(count)
    ]}
    _set_message_05(path, content, metadata)

    solve = sources._match_attachment_groups
    calls = []

    def measure_groups(demands, supplies):
        calls.append((len(demands), len(supplies), sum(demands.values()), sum(supplies.values())))
        return solve(demands, supplies)

    monkeypatch.setattr(sources, "_match_attachment_groups", measure_groups)
    with store.inspect_snapshot() as connection:
        request = read_source_reference(connection, authority, "message-05")
        if complete:
            snapshot = read_context_snapshot(connection, authority, current_request=request)
            row = snapshot["records"][snapshot["current_request_index"]]
            assert row["body"] == json.dumps(content, separators=(",", ":"))
            assert row["message"]["content"] == content
            assert row["metadata"] == metadata
            assert read_context_snapshot(connection, authority, current_request=request) == snapshot
        else:
            with pytest.raises(Conflict, match="unavailable or unsupported"):
                read_context_snapshot(connection, authority, current_request=request)
        assert connection.total_changes == 0
    assert calls == [(1, 1 if complete else 2, count, count)] * (2 if complete else 1)


@pytest.mark.parametrize("reverse_inline", [False, True])
@pytest.mark.parametrize("reverse_attachments", [False, True])
def test_r4_attachment_matching_can_reassign_a_shared_occurrence(
    held_history, reverse_inline, reverse_attachments,
):
    content = [_png_block(), _png_block("upload-a", mime="image/jpeg")]
    attachments = [
        {"checksum_sha256": _PNG_SHA256, "size": len(_PNG_BYTES)},
        {"attachment_id": "upload-a", "checksum_sha256": _PNG_SHA256, "mime": "image/png"},
    ]
    if reverse_inline:
        content.reverse()
    if reverse_attachments:
        attachments.reverse()
    metadata = {"attachments": attachments}
    snapshot = _assert_capture_accepted(held_history, content, metadata)
    row = snapshot["records"][snapshot["current_request_index"]]
    assert row["message"]["content"] == content
    assert row["metadata"] == metadata

    # Both declarations still have an individual candidate after the change,
    # but the same anonymous PNG cannot serve them both.
    next(att for att in attachments if "attachment_id" not in att)["mime"] = "image/png"
    _assert_capture_refused(held_history, content, metadata)


@pytest.mark.parametrize("mime", [
    "image/png",
    "image/png; charset=utf-8",
    'IMAGE/PNG; charset="utf-8"',
    ' image/png \t; charset = utf-8; x-note="a;b=\\"quoted\\""; x-empty="" ',
])
def test_r5_valid_attachment_mime_is_compared_without_changing_evidence(held_history, mime):
    content = [_png_block()]
    metadata = {"attachments": [{"checksum_sha256": _PNG_SHA256, "mime": mime}]}
    snapshot = _assert_capture_accepted(held_history, content, metadata)
    row = snapshot["records"][snapshot["current_request_index"]]
    assert row["metadata"] == metadata
    assert row["message"]["content"] == content


@pytest.mark.parametrize("mime", [
    "image/png; charset",
    "image/png;",
    "image/png; =utf-8",
    "image/png; charset=",
    "image/png;; charset=utf-8",
    "image/png; charset=utf-8, image/jpeg",
    "image/png; charset=utf-8 x=1",
    "image/png; char/set=utf-8",
    "image/png; char set=utf-8",
    'image/png; charset="unterminated',
    'image/png; charset="utf-8"extra',
    'image/png; charset="bad\\',
    "image/png;\r\nX: y",
    'image/png; x="bad\x00value"',
    "image/png; charset=a; Charset=b",
    "image/png; charset=a; charset=a",
    "image/png; name*0=a; name*1=b",
    "Content-Type: image/png; charset=utf-8",
    "image/jpeg; charset=utf-8",
])
def test_r5_invalid_or_incompatible_attachment_mime_refuses_capture(held_history, mime):
    metadata = {"attachments": [{"checksum_sha256": _PNG_SHA256, "mime": mime}]}
    _assert_capture_refused(held_history, [_png_block()], metadata)


def test_r5_attachment_qualification_cancellation_closes_connection(held_history, monkeypatch):
    path, store, authority, _ = held_history
    content = [_png_block()]
    metadata = {"attachments": [{"checksum_sha256": _PNG_SHA256}]}
    _set_message_05(path, content, metadata)
    cancelled = asyncio.CancelledError("fixture attachment matching cancelled")

    def cancel_matching(*_args):
        raise cancelled

    with monkeypatch.context() as patch:
        patch.setattr(sources, "_match_attachment_groups", cancel_matching)
        with pytest.raises(asyncio.CancelledError) as caught:
            with store.inspect_snapshot() as connection:
                request = read_source_reference(connection, authority, "message-05")
                read_context_snapshot(connection, authority, current_request=request)
        assert caught.value is cancelled
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    with store.inspect_snapshot() as connection:
        snapshot = read_context_snapshot(connection, authority, current_request=request)
        assert snapshot["records"][snapshot["current_request_index"]]["metadata"] == metadata
        assert connection.total_changes == 0
