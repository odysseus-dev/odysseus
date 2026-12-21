"""
Regression test suite for Gate 05 Lane 03 Final Independent Review Corrections:
Finding 1: Excluded stored messages (source == "slash") preserved during compaction.
Finding 2: Bounded deterministic identity/fingerprint detecting metadata changes in deferred plans.
"""

import copy
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.models import ChatMessage, Session
import src.context_compactor as cc
from routes.chat_helpers import _attach_history_coordinates


def _make_test_session(session_id: str, count: int = 8):
    session = Session(id=session_id, name=session_id, endpoint_url="http://test/v1", model="test-model")
    orig_records = []
    for i in range(count):
        role = "user" if i % 2 == 0 else "assistant"
        msg = ChatMessage(
            role=role,
            content=f"ORDINAL-{i}",
            metadata={"_db_id": f"db-ord-{i}", "turn": i},
        )
        session.add_message(msg)
        orig_records.append(msg)
    return session, orig_records


# ==============================================================================
# FINDING 1 REGRESSION TESTS: EXCLUDED STORED MESSAGES PRESERVED
# ==============================================================================

@pytest.mark.asyncio
async def test_f1_1_stored_slash_record_before_compaction_split(monkeypatch):
    """F1.1: A stored slash-command record before the compaction split must be preserved
    in session.history with its original identity, content, and metadata, while remaining
    excluded from model context and summary inputs.
    """
    session = Session(id="sess-f1-1", name="f1-1", endpoint_url="http://test/v1", model="m")

    # 8 ordinary messages + 1 slash record between ordinary 1 and 2
    session.add_message(ChatMessage("user", "ORD-0", metadata={"_db_id": "db-0"}))
    session.add_message(ChatMessage("assistant", "ORD-1", metadata={"_db_id": "db-1"}))
    slash_msg = ChatMessage(
        "user",
        "/setup copilot --debug",
        metadata={"source": "slash", "_db_id": "db-slash-0", "transient_ui": True},
    )
    session.add_message(slash_msg)
    for i in range(2, 8):
        role = "user" if i % 2 == 0 else "assistant"
        session.add_message(ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}"}))

    orig_history = list(session.history)
    assert len(orig_history) == 9

    # Model-visible prompt excludes slash messages via get_context_messages()
    prompt_msgs = session.get_context_messages()
    assert len(prompt_msgs) == 8
    assert not any(m.get("metadata", {}).get("source") == "slash" for m in prompt_msgs)

    captured_inputs = []
    async def capture_llm(url, model, messages, **kwargs):
        captured_inputs.append(messages[1]["content"])
        return "Compacted summary of turns 0 to 3"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    # Verify slash content did NOT leak into summary input
    assert len(captured_inputs) == 1
    summary_input = captured_inputs[0]
    assert "/setup copilot" not in summary_input
    for i in range(4):
        assert f"ORD-{i}" in summary_input
    for i in range(4, 8):
        assert f"ORD-{i}" not in summary_input

    # Verify session.history structure
    # Expected: [Summary, slash_msg, ORD-4, ORD-5, ORD-6, ORD-7] -> 6 records
    assert len(session.history) == 6
    summary_record = session.history[0]
    assert summary_record.role == "system"
    assert "[Conversation summary]" in summary_record.content
    assert summary_record.metadata.get("compacted") is True
    assert summary_record.metadata.get("summarized_count") == 4

    # Slash record is preserved with intact identity and metadata
    retained_slash = session.history[1]
    assert retained_slash is slash_msg
    assert retained_slash.content == "/setup copilot --debug"
    assert retained_slash.metadata.get("source") == "slash"
    assert retained_slash.metadata.get("_db_id") == "db-slash-0"

    # Retained ordinary records match original references
    for actual, expected_idx in zip(session.history[2:], range(4, 8)):
        assert actual.content == f"ORD-{expected_idx}"
        assert actual.metadata.get("_db_id") == f"db-{expected_idx}"

    # Verify get_context_messages() on compacted session excludes slash message
    context_after = session.get_context_messages()
    assert len(context_after) == 5
    assert context_after[0]["role"] == "system"
    assert not any(m.get("metadata", {}).get("source") == "slash" for m in context_after)


@pytest.mark.asyncio
async def test_f1_2_multiple_excluded_records_interleaved(monkeypatch):
    """F1.2: Multiple excluded slash records interleaved throughout ordinary history
    (both before and after the compaction split) must all be preserved in their exact
    relative order without duplication or leaking into summary inputs.
    """
    session = Session(id="sess-f1-2", name="f1-2", endpoint_url="http://test/v1", model="m")

    # Structure:
    # ord0, slash1, ord1, slash2, ord2, ord3, slash3, ord4, ord5, slash4, ord6, ord7
    # Ordinary count = 8; half = 4 (ord0..3 summarized, ord4..7 kept).
    # Before split: slash1, slash2, slash3.
    # After split: slash4.
    slash1 = ChatMessage("user", "/theme dark", metadata={"source": "slash", "_db_id": "slash-1"})
    slash2 = ChatMessage("assistant", "Theme set to dark", metadata={"source": "slash", "_db_id": "slash-2"})
    slash3 = ChatMessage("user", "/mode code", metadata={"source": "slash", "_db_id": "slash-3"})
    slash4 = ChatMessage("user", "/status", metadata={"source": "slash", "_db_id": "slash-4"})

    session.add_message(ChatMessage("user", "ORD-0", metadata={"_db_id": "db-0"}))
    session.add_message(slash1)
    session.add_message(ChatMessage("assistant", "ORD-1", metadata={"_db_id": "db-1"}))
    session.add_message(slash2)
    session.add_message(ChatMessage("user", "ORD-2", metadata={"_db_id": "db-2"}))
    session.add_message(ChatMessage("assistant", "ORD-3", metadata={"_db_id": "db-3"}))
    session.add_message(slash3)
    session.add_message(ChatMessage("user", "ORD-4", metadata={"_db_id": "db-4"}))
    session.add_message(ChatMessage("assistant", "ORD-5", metadata={"_db_id": "db-5"}))
    session.add_message(slash4)
    session.add_message(ChatMessage("user", "ORD-6", metadata={"_db_id": "db-6"}))
    session.add_message(ChatMessage("assistant", "ORD-7", metadata={"_db_id": "db-7"}))

    assert len(session.history) == 12

    captured = []
    async def capture_llm(url, model, messages, **kwargs):
        captured.append(messages[1]["content"])
        return "Interleaved summary"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    prompt_msgs = session.get_context_messages()
    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    # Check no slash content in summary
    for s_cmd in ["/theme dark", "Theme set to dark", "/mode code", "/status"]:
        assert s_cmd not in captured[0]

    # Stored history must contain:
    # [Summary, slash1, slash2, slash3, ORD-4, ORD-5, slash4, ORD-6, ORD-7]
    assert len(session.history) == 9
    assert session.history[0].role == "system"
    assert session.history[0].metadata["summarized_count"] == 4

    # Verify all 4 slash records are present
    retained_slash_records = [m for m in session.history if m.metadata.get("source") == "slash"]
    assert len(retained_slash_records) == 4
    assert retained_slash_records[0] is slash1
    assert retained_slash_records[1] is slash2
    assert retained_slash_records[2] is slash3
    assert retained_slash_records[3] is slash4

    # Verify exact contents in sequence
    contents = [m.content for m in session.history]
    assert contents == [
        session.history[0].content,
        "/theme dark",
        "Theme set to dark",
        "/mode code",
        "ORD-4",
        "ORD-5",
        "/status",
        "ORD-6",
        "ORD-7",
    ]

    # Verify no duplicated entries
    assert len(set(id(m) for m in session.history)) == len(session.history)


@pytest.mark.asyncio
async def test_f1_3_excluded_records_after_split(monkeypatch):
    """F1.3: Excluded slash records positioned only after the split boundary must
    remain in their exact relative positions alongside retained ordinary history.
    """
    session = Session(id="sess-f1-3", name="f1-3", endpoint_url="http://test/v1", model="m")
    for i in range(4):
        role = "user" if i % 2 == 0 else "assistant"
        session.add_message(ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}"}))

    # Split occurs at ord4
    session.add_message(ChatMessage("user", "ORD-4", metadata={"_db_id": "db-4"}))
    slash_after_1 = ChatMessage("user", "/inspect state", metadata={"source": "slash", "_db_id": "slash-a1"})
    session.add_message(slash_after_1)
    session.add_message(ChatMessage("assistant", "ORD-5", metadata={"_db_id": "db-5"}))
    session.add_message(ChatMessage("user", "ORD-6", metadata={"_db_id": "db-6"}))
    session.add_message(ChatMessage("assistant", "ORD-7", metadata={"_db_id": "db-7"}))
    slash_after_2 = ChatMessage("user", "/help", metadata={"source": "slash", "_db_id": "slash-a2"})
    session.add_message(slash_after_2)

    assert len(session.history) == 10

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="After split summary"))

    prompt_msgs = session.get_context_messages()
    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    # Expected: [Summary, ORD-4, slash_after_1, ORD-5, ORD-6, ORD-7, slash_after_2] -> 7 records
    assert len(session.history) == 7
    assert session.history[0].role == "system"
    assert session.history[1].content == "ORD-4"
    assert session.history[2] is slash_after_1
    assert session.history[3].content == "ORD-5"
    assert session.history[4].content == "ORD-6"
    assert session.history[5].content == "ORD-7"
    assert session.history[6] is slash_after_2


@pytest.mark.asyncio
async def test_f1_4_no_excluded_content_leaking_into_summary_input(monkeypatch):
    """F1.4: Slash-command payloads with distinctive token markers must never leak into
    summary inputs or the compacted model context.
    """
    session = Session(id="sess-f1-4", name="f1-4", endpoint_url="http://test/v1", model="m")
    SECRET_PAYLOAD = "NON_CONVERSATIONAL_SECRET_KEY_98765"  # gitleaks:allow

    session.add_message(ChatMessage("user", "ORD-0", metadata={"_db_id": "db-0"}))
    session.add_message(ChatMessage("assistant", "ORD-1", metadata={"_db_id": "db-1"}))
    session.add_message(ChatMessage("user", f"/setup {SECRET_PAYLOAD}", metadata={"source": "slash"}))
    session.add_message(ChatMessage("assistant", f"Result for {SECRET_PAYLOAD}", metadata={"source": "slash"}))
    for i in range(2, 8):
        role = "user" if i % 2 == 0 else "assistant"
        session.add_message(ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}"}))

    captured_prompt = []
    async def capture_llm(url, model, messages, **kwargs):
        captured_prompt.append(messages[1]["content"])
        return "Sanitized summary"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    prompt_msgs = session.get_context_messages()
    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    # Zero occurrence in summary prompt
    assert SECRET_PAYLOAD not in captured_prompt[0]
    # Zero occurrence in model-visible compacted context
    compacted_text = " ".join(str(m.get("content") or "") for m in compacted)
    assert SECRET_PAYLOAD not in compacted_text
    # Still present in raw persisted history for transcript display
    assert any(SECRET_PAYLOAD in m.content for m in session.history)


@pytest.mark.asyncio
async def test_f1_5_correct_retained_ordinary_history_identities(monkeypatch):
    """F1.5: Retained ordinary messages must preserve exact ChatMessage object identities,
    content, and metadata without re-instantiation or drift.
    """
    session = Session(id="sess-f1-5", name="f1-5", endpoint_url="http://test/v1", model="m")
    orig_ordinary = []
    for i in range(8):
        role = "user" if i % 2 == 0 else "assistant"
        msg = ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}", "custom_flag": i * 10})
        session.add_message(msg)
        orig_ordinary.append(msg)
        if i == 1:
            session.add_message(ChatMessage("user", "/test", metadata={"source": "slash"}))

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Identity test summary"))

    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(session, "http://test", "m", prompt_msgs, context_length=1, persist=True)

    # Retained ordinary records (index 4..7) must be exact identical object references
    for actual, expected in zip(session.history[2:], orig_ordinary[4:]):
        assert actual is expected
        assert actual.metadata["custom_flag"] == expected.metadata["custom_flag"]
        assert actual.metadata["_db_id"] == expected.metadata["_db_id"]


@pytest.mark.asyncio
async def test_f1_6_correct_persisted_history_after_compaction_with_session_manager(monkeypatch):
    """F1.6: When SessionManager persistence is active, replace_messages must receive
    and persist the preserved slash records along with the summary and recent records.
    """
    import core.models as models

    session = Session(id="sess-f1-6", name="f1-6", endpoint_url="http://test/v1", model="m")
    session.add_message(ChatMessage("user", "ORD-0", metadata={"_db_id": "db-0"}))
    session.add_message(ChatMessage("assistant", "ORD-1", metadata={"_db_id": "db-1"}))
    slash_msg = ChatMessage("user", "/profile switch dev", metadata={"source": "slash", "_db_id": "db-slash"})
    session.add_message(slash_msg)
    for i in range(2, 8):
        role = "user" if i % 2 == 0 else "assistant"
        session.add_message(ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}"}))

    persisted_payloads = []
    fake_sm = SimpleNamespace(
        sessions={session.id: session},
        replace_messages=lambda sid, msgs: persisted_payloads.append((sid, list(msgs))) or True,
    )
    monkeypatch.setattr(models, "get_session_manager_instance", lambda: fake_sm)
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Manager persisted summary"))

    prompt_msgs = session.get_context_messages()
    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    assert len(persisted_payloads) == 1
    sid, written_msgs = persisted_payloads[0]
    assert sid == session.id
    assert len(written_msgs) == 6
    assert written_msgs[0].role == "system"
    assert written_msgs[1] is slash_msg
    assert [m.content for m in written_msgs[2:]] == ["ORD-4", "ORD-5", "ORD-6", "ORD-7"]


@pytest.mark.asyncio
async def test_f1_7_deferred_compaction_with_excluded_records(monkeypatch):
    """F1.7: Deferred compaction planning with excluded slash records must not mutate
    session.history until apply_compaction_state is called, and upon application must
    preserve all excluded records.
    """
    session = Session(id="sess-f1-7", name="f1-7", endpoint_url="http://test/v1", model="m")
    session.add_message(ChatMessage("user", "ORD-0", metadata={"_db_id": "db-0"}))
    session.add_message(ChatMessage("assistant", "ORD-1", metadata={"_db_id": "db-1"}))
    slash_msg = ChatMessage("user", "/logs tail", metadata={"source": "slash", "_db_id": "db-slash"})
    session.add_message(slash_msg)
    for i in range(2, 8):
        role = "user" if i % 2 == 0 else "assistant"
        session.add_message(ChatMessage(role, f"ORD-{i}", metadata={"_db_id": f"db-{i}"}))

    orig_snapshot = list(session.history)

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Deferred plan summary"))

    compaction_state = {}
    prompt_msgs = session.get_context_messages()
    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=compaction_state
    )

    assert was_compacted is True
    # History untouched prior to apply
    assert session.history == orig_snapshot
    assert compaction_state.get("applied") is False

    # Apply deferred plan
    applied = cc.apply_compaction_state(session, compaction_state)
    assert applied is True
    assert compaction_state.get("applied") is True

    # Post-apply verification
    assert len(session.history) == 6
    assert session.history[0].role == "system"
    assert session.history[1] is slash_msg
    assert [m.content for m in session.history[2:]] == ["ORD-4", "ORD-5", "ORD-6", "ORD-7"]


# ==============================================================================
# FINDING 2 REGRESSION TESTS: METADATA MUTATIONS INVALIDATE DEFERRED PLANS
# ==============================================================================

@pytest.mark.asyncio
async def test_f2_1_tool_events_changes_after_planning(monkeypatch):
    """F2.1: Adding or mutating tool_events on a stored assistant record after planning
    must invalidate the deferred compaction plan and fail closed.
    """
    session, _ = _make_test_session("sess-f2-1")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    # Mutate tool_events in planned deletion range (index 1 is assistant)
    session.history[1].metadata["tool_events"] = [
        {"tool": "bash", "command": "cat flag.txt", "output": "secret_observation"}
    ]
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot
    # Confirm observation was not wiped out
    assert session.history[1].metadata["tool_events"][0]["output"] == "secret_observation"


@pytest.mark.asyncio
async def test_f2_2_clean_v3_turn_changes_after_planning(monkeypatch):
    """F2.2: clean_v3_turn changes after planning must invalidate deferred compaction."""
    session, _ = _make_test_session("sess-f2-2")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    session.history[1].metadata["clean_v3_turn"] = [
        {"role": "tool", "content": "fresh_tool_turn", "tool_call_id": "call_123"}
    ]
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot


@pytest.mark.asyncio
async def test_f2_3_untrusted_provenance_changes_after_planning(monkeypatch):
    """F2.3: Untrusted provenance marker changes after planning must invalidate the plan."""
    session, _ = _make_test_session("sess-f2-3")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    # Change provenance marker
    session.history[0].metadata["trusted"] = False
    session.history[0].metadata["source"] = "compacted tool context"
    session.history[0].metadata["tool_gate_untrusted"] = True
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot


@pytest.mark.asyncio
async def test_f2_4_relevant_approval_metadata_changes_after_planning(monkeypatch):
    """F2.4: Relevant approval metadata changes after planning must invalidate the plan."""
    session, _ = _make_test_session("sess-f2-4")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    session.history[1].metadata["exact_tool_approval"] = {
        "tool": "file_write",
        "action": "execute",
        "approved": True,
    }
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot


@pytest.mark.asyncio
async def test_f2_5_content_changes_after_planning(monkeypatch):
    """F2.5: Message content changes after planning must invalidate the plan."""
    session, _ = _make_test_session("sess-f2-5")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    session.history[2].content = "MODIFIED-USER-INTENT-CONTENT"
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot


@pytest.mark.asyncio
async def test_f2_6_new_records_appended_after_planning(monkeypatch):
    """F2.6: Records appended to history after planning must invalidate the plan."""
    session, _ = _make_test_session("sess-f2-6")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    session.add_message(ChatMessage("user", "CONCURRENT-MSG", metadata={"_db_id": "db-new"}))
    snapshot = list(session.history)

    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot


@pytest.mark.asyncio
async def test_f2_7_cross_session_application(monkeypatch):
    """F2.7: Attempting to apply a compaction plan to a different session must fail closed."""
    session_a, _ = _make_test_session("sess-f2-7-a")
    session_b, orig_b = _make_test_session("sess-f2-7-b")

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Plan summary"))

    state_a = {}
    prompt_msgs = session_a.get_context_messages()
    await cc.maybe_compact(
        session_a, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state_a
    )

    applied = cc.apply_compaction_state(session_b, state_a)
    assert applied is False
    assert session_b.history == orig_b


@pytest.mark.asyncio
async def test_f2_8_unchanged_history_still_applies_successfully(monkeypatch):
    """F2.8: Unchanged history must apply the deferred compaction plan successfully."""
    session, orig_history = _make_test_session("sess-f2-8")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Unchanged history plan"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    applied = cc.apply_compaction_state(session, state)
    assert applied is True
    assert len(session.history) == 5
    assert session.history[0].role == "system"
    assert [m.content for m in session.history[1:]] == ["ORDINAL-4", "ORDINAL-5", "ORDINAL-6", "ORDINAL-7"]
    for actual, expected in zip(session.history[1:], orig_history[4:]):
        assert actual is expected


@pytest.mark.asyncio
async def test_f2_9_failed_persistence_preserves_original_history(monkeypatch):
    """F2.9: If database replacement fails during apply_compaction_state, original
    session.history must remain intact.
    """
    import core.models as models

    session, orig_history = _make_test_session("sess-f2-9")
    fake_sm = SimpleNamespace(
        sessions={session.id: session},
        replace_messages=lambda sid, msgs: False,
    )
    monkeypatch.setattr(models, "get_session_manager_instance", lambda: fake_sm)
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Valid summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    snapshot = list(session.history)
    applied = cc.apply_compaction_state(session, state)
    assert applied is False
    assert session.history == snapshot
    for actual, expected in zip(session.history, orig_history):
        assert actual is expected


@pytest.mark.asyncio
async def test_f2_10_no_additional_or_duplicated_history_records(monkeypatch):
    """F2.10: After deferred application, verify no duplicated or extraneous records appear."""
    session, orig_history = _make_test_session("sess-f2-10")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Dedup test summary"))

    state = {}
    prompt_msgs = session.get_context_messages()
    await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=False, compaction_state=state
    )

    applied = cc.apply_compaction_state(session, state)
    assert applied is True

    # 1 summary message + 4 recent messages = 5 total
    assert len(session.history) == 5
    assert len(set(id(m) for m in session.history)) == 5
    assert [m.content for m in session.history[1:]] == ["ORDINAL-4", "ORDINAL-5", "ORDINAL-6", "ORDINAL-7"]
    retained_db_ids = [m.metadata.get("_db_id") for m in session.history[1:]]
    assert retained_db_ids == ["db-ord-4", "db-ord-5", "db-ord-6", "db-ord-7"]
