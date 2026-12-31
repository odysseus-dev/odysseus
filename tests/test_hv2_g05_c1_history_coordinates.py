import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from core.models import ChatMessage
import src.context_compactor as cc
from src.prompt_security import untrusted_context_message
from src.tool_history import project_tool_history


def _build_fixture():
    """Build deterministic fixture containing:
    - No persisted SYSTEM messages
    - Multiple persisted user/assistant turns (4 turns = 8 messages)
    - Turn 1 has tool_events metadata
    - Transient persona and memory preface
    - External webpage text inserted for one request
    - Native tool-history projection
    """
    history = [
        ChatMessage(role="user", content="Turn 1 User question"),
        ChatMessage(
            role="assistant",
            content="Turn 1 Assistant response",
            metadata={
                "tool_events": [
                    {
                        "tool": "web_search",
                        "native_call": {
                            "id": "call_1",
                            "name": "web_search",
                            "arguments": '{"query": "odysseus docs"}',
                        },
                        "native_result": {
                            "content": "Odysseus documentation content",
                            "arms_gate": False,
                        },
                        "output": "Odysseus documentation content",
                        "round": 1,
                    }
                ]
            },
        ),
        ChatMessage(role="user", content="Turn 2 User question"),
        ChatMessage(role="assistant", content="Turn 2 Assistant response"),
        ChatMessage(role="user", content="Turn 3 User question"),
        ChatMessage(role="assistant", content="Turn 3 Assistant response"),
        ChatMessage(role="user", content="Turn 4 User question"),
        ChatMessage(role="assistant", content="Turn 4 Assistant response"),
    ]
    session = SimpleNamespace(id="test-session-c1", history=list(history))

    preface = [
        {"role": "system", "content": "You are a helpful assistant persona."},
        {"role": "system", "content": "User prefers concise answers from memory."},
        untrusted_context_message("webpage", "External webpage text inserted for this request."),
    ]
    context_msgs = [m.to_dict() for m in session.history]
    projected_messages = project_tool_history(preface + context_msgs)

    return session, history, projected_messages


@pytest.mark.asyncio
async def test_c1_immediate_compaction_preserves_history_coordinates(monkeypatch):
    session, original_history, prompt_messages = _build_fixture()

    original_ids = [id(m) for m in original_history]
    older_expected = original_history[:4]
    recent_expected = original_history[4:]

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Summary of older turns"))

    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate.example/v1",
        "candidate-model",
        prompt_messages,
        context_length=1,
        persist=True,
    )

    assert was_compacted is True

    # 1. Verification of summary insertion location
    # Since session had NO system messages initially, the summary must be at index 0.
    assert len(session.history) == 1 + len(recent_expected), (
        f"Expected {1 + len(recent_expected)} messages in session.history, got {len(session.history)}"
    )
    summary_msg = session.history[0]
    assert summary_msg.role == "system"
    assert "[Conversation summary" in summary_msg.content
    assert summary_msg.metadata.get("compacted") is True

    # 2. Verification that no user/assistant records were prepended before summary
    for i, m in enumerate(session.history):
        if m.role == "system":
            assert i == 0, f"System message found at index {i}, expected only at index 0"

    # 3. Verification of retained recent turns: identities, order, content, metadata
    retained_records = session.history[1:]
    for expected, actual in zip(recent_expected, retained_records):
        assert id(actual) == id(expected), "Retained record identity changed"
        assert actual.role == expected.role
        assert actual.content == expected.content
        assert actual.metadata == expected.metadata

    # 4. Verification that summarized turns were removed and not duplicated
    retained_contents = {m.content for m in retained_records}
    for old_m in older_expected:
        assert old_m.content not in retained_contents, (
            f"Summarized turn '{old_m.content}' was retained or duplicated"
        )


@pytest.mark.asyncio
async def test_c1_deferred_compaction_preserves_history_coordinates(monkeypatch):
    session, original_history, prompt_messages = _build_fixture()

    original_ids = [id(m) for m in original_history]
    older_expected = original_history[:4]
    recent_expected = original_history[4:]

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Deferred summary of older turns"))

    compaction_state = {}
    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate.example/v1",
        "candidate-model",
        prompt_messages,
        context_length=1,
        persist=False,
        compaction_state=compaction_state,
    )

    assert was_compacted is True
    # Before applying deferred compaction, history must be completely untouched
    assert len(session.history) == len(original_history)
    for expected, actual in zip(original_history, session.history):
        assert id(actual) == id(expected)

    # Apply deferred compaction
    applied = cc.apply_compaction_state(session, compaction_state)
    assert applied is True
    assert cc.apply_compaction_state(session, compaction_state) is False

    # 1. Verification of summary insertion location
    assert len(session.history) == 1 + len(recent_expected), (
        f"Expected {1 + len(recent_expected)} messages in session.history, got {len(session.history)}"
    )
    summary_msg = session.history[0]
    assert summary_msg.role == "system"
    assert "[Conversation summary" in summary_msg.content
    assert summary_msg.metadata.get("compacted") is True

    # 2. Verification that no user/assistant records were prepended before summary
    for i, m in enumerate(session.history):
        if m.role == "system":
            assert i == 0, f"System message found at index {i}, expected only at index 0"

    # 3. Verification of retained recent turns: identities, order, content, metadata
    retained_records = session.history[1:]
    for expected, actual in zip(recent_expected, retained_records):
        assert id(actual) == id(expected), "Retained record identity changed"
        assert actual.role == expected.role
        assert actual.content == expected.content
        assert actual.metadata == expected.metadata

    # 4. Verification that summarized turns were removed and not duplicated
    retained_contents = {m.content for m in retained_records}
    for old_m in older_expected:
        assert old_m.content not in retained_contents, (
            f"Summarized turn '{old_m.content}' was retained or duplicated"
        )


def _make_eight_stored_session(session_id: str = "sess-p1"):
    history = []
    for i in range(8):
        role = "user" if i % 2 == 0 else "assistant"
        history.append(
            ChatMessage(
                role=role,
                content=f"PERSISTED-{i}",
                metadata={"_db_id": f"db-{i}", "turn_index": i},
            )
        )
    return SimpleNamespace(id=session_id, history=list(history)), history


@pytest.mark.asyncio
async def test_p1_1_four_transient_plus_eight_stored_messages(monkeypatch):
    """P1.1: 4 transient preface messages + 8 stored messages + 1 system prompt.
    Every deleted persisted record must be represented in the summary input,
    and transient preface messages must not shift the deletion boundary or
    replace persisted records in the summary input.
    """
    from routes.chat_helpers import _attach_history_coordinates

    session, orig_history = _make_eight_stored_session()
    stored_msgs = _attach_history_coordinates(
        [m.to_dict() for m in session.history], session.history
    )
    transient_msgs = [
        {
            "role": "user",
            "content": f"TRANSIENT-{i}",
            "_agent_base_message": True,
            "_agent_injected": "context",
        }
        for i in range(4)
    ]
    sys_msgs = [{"role": "system", "content": "SYS-PROMPT", "_agent_injected": "prompt"}]
    prompt_msgs = sys_msgs + transient_msgs + stored_msgs

    captured_summary_inputs = []

    async def capture_llm(url, model, messages, **kwargs):
        captured_summary_inputs.append(messages[1]["content"])
        return "Condensed PERSISTED-0 through PERSISTED-3"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate.example/v1",
        "candidate-model",
        prompt_msgs,
        context_length=1,
        persist=True,
    )

    assert was_compacted is True
    assert len(captured_summary_inputs) == 1
    summary_input = captured_summary_inputs[0]

    # Every deleted persisted record (PERSISTED-0..3) must be in summary_input
    for i in range(4):
        assert f"PERSISTED-{i}" in summary_input, f"Deleted record PERSISTED-{i} missing from summary input"
    # Retained persisted records (PERSISTED-4..7) and transient messages must not be in summary_input
    for i in range(4, 8):
        assert f"PERSISTED-{i}" not in summary_input
    for i in range(4):
        assert f"TRANSIENT-{i}" not in summary_input

    # Persisted history must have [summary, PERSISTED-4..7] with exact record identities
    assert len(session.history) == 5
    assert session.history[0].role == "system"
    assert session.history[0].metadata.get("compacted") is True
    assert session.history[0].metadata.get("summarized_count") == 4
    for idx, expected in enumerate(orig_history[4:], start=1):
        actual = session.history[idx]
        assert actual is expected
        assert actual.metadata["_db_id"] == expected.metadata["_db_id"]
        assert actual.content == expected.content


@pytest.mark.asyncio
async def test_p1_2_same_case_without_transient_messages_matches_selection(monkeypatch):
    """P1.2: The same 8 stored messages with and without 4 transient messages
    must select the exact same stored records for summary input and deletion.
    """
    from routes.chat_helpers import _attach_history_coordinates

    sess_with, hist_with = _make_eight_stored_session("sess-with")
    sess_without, hist_without = _make_eight_stored_session("sess-without")

    stored_with = _attach_history_coordinates(
        [m.to_dict() for m in sess_with.history], sess_with.history
    )
    stored_without = _attach_history_coordinates(
        [m.to_dict() for m in sess_without.history], sess_without.history
    )
    transient_msgs = [
        {"role": "user", "content": f"TRANSIENT-{i}", "_agent_injected": "context"}
        for i in range(4)
    ]
    sys_msgs = [{"role": "system", "content": "SYS-PROMPT"}]

    captured = []

    async def capture_llm(url, model, messages, **kwargs):
        captured.append(messages[1]["content"])
        return "Summary text"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    await cc.maybe_compact(
        sess_with, "http://test", "m", sys_msgs + transient_msgs + stored_with, context_length=1
    )
    await cc.maybe_compact(
        sess_without, "http://test", "m", sys_msgs + stored_without, context_length=1
    )

    assert len(captured) == 2
    assert captured[0] == captured[1]
    assert [m.content for m in sess_with.history[1:]] == [
        m.content for m in sess_without.history[1:]
    ] == [f"PERSISTED-{i}" for i in range(4, 8)]
    assert [m.metadata["_db_id"] for m in sess_with.history[1:]] == [
        f"db-{i}" for i in range(4, 8)
    ]


@pytest.mark.asyncio
async def test_p1_3_projected_native_tool_history_expansion_preserves_boundaries_and_observations(monkeypatch):
    """P1.3: Projected native tool-history expansion must not shift stored-history
    deletion boundaries, and bounded tool observations from summarized stored
    records must be preserved in the summary input.
    """
    session, orig_history = _make_eight_stored_session("sess-proj")
    # Attach multiple tool events to PERSISTED-1 and PERSISTED-3 (both in older half)
    orig_history[1].metadata["tool_events"] = [
        {
            "tool": "read_file",
            "native_call": {"id": "call_p1_a", "name": "read_file", "arguments": '{"path": "a.py"}'},
            "native_result": {"content": "OBS-ALPHA-CONTENT", "arms_gate": False},
            "output": "OBS-ALPHA-CONTENT",
            "round": 1,
        },
        {
            "tool": "read_file",
            "native_call": {"id": "call_p1_b", "name": "read_file", "arguments": '{"path": "b.py"}'},
            "native_result": {"content": "OBS-BETA-CONTENT", "arms_gate": False},
            "output": "OBS-BETA-CONTENT",
            "round": 2,
        },
    ]
    orig_history[3].metadata["tool_events"] = [
        {
            "tool": "web_search",
            "native_call": {"id": "call_p3_a", "name": "web_search", "arguments": '{"query": "gamma"}'},
            "native_result": {"content": "OBS-GAMMA-CONTENT", "arms_gate": True},
            "output": "OBS-GAMMA-CONTENT",
            "round": 1,
        }
    ]

    preface = [
        {"role": "system", "content": "System prompt"},
        untrusted_context_message("webpage", "Transient webpage preface"),
    ]
    projected_msgs = project_tool_history(preface + [m.to_dict() for m in session.history])

    captured = []

    async def capture_llm(url, model, messages, **kwargs):
        captured.append(messages[1]["content"])
        return "Summary with tool observations"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", projected_msgs, context_length=1, persist=True
    )

    assert was_compacted is True
    summary_input = captured[0]
    for i in range(4):
        assert f"PERSISTED-{i}" in summary_input
    for i in range(4, 8):
        assert f"PERSISTED-{i}" not in summary_input
    assert "OBS-ALPHA-CONTENT" in summary_input
    assert "OBS-BETA-CONTENT" in summary_input
    assert "OBS-GAMMA-CONTENT" in summary_input

    assert [m.content for m in session.history[1:]] == [f"PERSISTED-{i}" for i in range(4, 8)]
    for actual, expected in zip(session.history[1:], orig_history[4:]):
        assert actual is expected
    # Projected tool messages for summarized turns must also be removed from compacted prompt
    compacted_text = "\n".join(str(m.get("content") or "") for m in compacted)
    assert "OBS-ALPHA-CONTENT" not in compacted_text
    assert "OBS-GAMMA-CONTENT" not in compacted_text


@pytest.mark.asyncio
async def test_p1_4_deferred_candidate_compaction_with_session_none_at_plan_time(monkeypatch):
    """P1.4: Deferred candidate compaction where session=None at plan time
    (as in agent_loop.py) and apply_compaction_state(session, state) commits later.
    """
    from routes.chat_helpers import _attach_history_coordinates

    session, orig_history = _make_eight_stored_session("sess-deferred-route")
    context_msgs = _attach_history_coordinates(
        [m.to_dict() for m in session.history], session.history
    )
    transient_msgs = [
        {"role": "user", "content": f"TRANSIENT-{i}", "_agent_injected": "context"}
        for i in range(4)
    ]
    route_messages = [{"role": "system", "content": "SYS"}] + transient_msgs + context_msgs

    captured = []

    async def capture_llm(url, model, messages, **kwargs):
        captured.append(messages[1]["content"])
        return "Deferred candidate summary"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)

    compaction_state = {}
    compacted, _, was_compacted = await cc.maybe_compact(
        None,
        "http://candidate.example/v1",
        "candidate-model",
        route_messages,
        context_length=1,
        persist=False,
        compaction_state=compaction_state,
    )

    assert was_compacted is True
    summary_input = captured[0]
    for i in range(4):
        assert f"PERSISTED-{i}" in summary_input
    for i in range(4):
        assert f"TRANSIENT-{i}" not in summary_input

    # History is untouched before commit
    assert session.history == orig_history
    assert cc.apply_compaction_state(session, compaction_state) is True
    assert cc.apply_compaction_state(session, compaction_state) is False
    assert [m.content for m in session.history[1:]] == [f"PERSISTED-{i}" for i in range(4, 8)]
    for actual, expected in zip(session.history[1:], orig_history[4:]):
        assert actual is expected


@pytest.mark.asyncio
async def test_p1_5_changed_history_between_plan_and_application_fails_closed(monkeypatch):
    """P1.5: If session.history changes incompatibly between plan and application
    (or if applied to a different session), apply_compaction_state must fail closed
    without modifying session.history.
    """
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Planned summary"))

    # Case A: Message appended after plan
    sess_a, orig_a = _make_eight_stored_session("sess-a")
    state_a = {}
    await cc.maybe_compact(
        sess_a, "http://test", "m", [m.to_dict() for m in sess_a.history],
        context_length=1, persist=False, compaction_state=state_a,
    )
    extra_msg = ChatMessage(role="user", content="CONCURRENT-NEW", metadata={"_db_id": "db-new"})
    sess_a.history.append(extra_msg)
    snapshot_a = list(sess_a.history)
    assert cc.apply_compaction_state(sess_a, state_a) is False
    assert sess_a.history == snapshot_a

    # Case B: Same length, but a record in the planned range was replaced (different identity/content)
    sess_b, _ = _make_eight_stored_session("sess-b")
    state_b = {}
    await cc.maybe_compact(
        sess_b, "http://test", "m", [m.to_dict() for m in sess_b.history],
        context_length=1, persist=False, compaction_state=state_b,
    )
    sess_b.history[2] = ChatMessage(
        role="user", content="REPLACED-RECORD", metadata={"_db_id": "db-replaced"}
    )
    snapshot_b = list(sess_b.history)
    assert cc.apply_compaction_state(sess_b, state_b) is False
    assert sess_b.history == snapshot_b

    # Case C: Cross-session application attempt
    sess_c1, _ = _make_eight_stored_session("sess-c1")
    sess_c2, orig_c2 = _make_eight_stored_session("sess-c2")
    state_c = {}
    await cc.maybe_compact(
        sess_c1, "http://test", "m", [m.to_dict() for m in sess_c1.history],
        context_length=1, persist=False, compaction_state=state_c,
    )
    assert cc.apply_compaction_state(sess_c2, state_c) is False
    assert sess_c2.history == orig_c2


@pytest.mark.asyncio
async def test_p1_6_compaction_failure_before_persistence_preserves_history(monkeypatch):
    """P1.6: Failed summary generation or failed persistence replacement must
    preserve original session.history with identical records.
    """
    import core.models as models

    session, orig_history = _make_eight_stored_session("sess-fail")
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)

    # Subcase A: LLM call raises
    async def failing_llm(*a, **k):
        raise RuntimeError("summary endpoint unavailable")

    monkeypatch.setattr(cc, "llm_call_async", failing_llm)
    prompt_msgs = [m.to_dict() for m in session.history]
    out, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )
    assert was_compacted is False
    assert out == prompt_msgs
    assert session.history == orig_history
    for actual, expected in zip(session.history, orig_history):
        assert actual is expected

    # Subcase B: Persistence manager replace_messages fails (returns False)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Valid summary"))
    fake_manager = SimpleNamespace(
        sessions={session.id: session},
        replace_messages=lambda sid, msgs: False,
    )
    monkeypatch.setattr(models, "get_session_manager_instance", lambda: fake_manager)
    out2, _, was_compacted2 = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )
    assert was_compacted2 is False
    assert session.history == orig_history
    for actual, expected in zip(session.history, orig_history):
        assert actual is expected


@pytest.mark.asyncio
async def test_p1_7_multiple_system_preface_messages_preserve_stored_prefix(monkeypatch):
    """P1.7: Multiple transient system-preface messages must not be persisted or
    shift stored deletion coordinates, while any persisted leading system summary
    remains intact.
    """
    session, conv_history = _make_eight_stored_session("sess-sys")
    persisted_sys = ChatMessage(
        role="system",
        content="[Conversation summary]\nPrior summary",
        metadata={"compacted": True, "_db_id": "db-sys-0"},
    )
    session.history = [persisted_sys] + conv_history

    preface = [
        {"role": "system", "content": "System persona preface"},
        {"role": "system", "content": "System memory preface"},
        {"role": "system", "content": "System skills preface"},
        {"role": "user", "content": "TRANSIENT-USER-PREFACE", "_agent_injected": "context"},
    ]
    prompt_msgs = preface + [m.to_dict() for m in session.history]

    captured = []

    async def capture_llm(url, model, messages, **kwargs):
        captured.append((messages[0]["content"], messages[1]["content"]))
        return "Second summary"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", capture_llm)
    monkeypatch.setattr(cc, "auto_compact_threshold_percent", lambda: 0)

    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=100_000, persist=True
    )

    assert was_compacted is True
    sys_prompt, user_prompt = captured[0]
    assert "**Compactions so far:** 2" in sys_prompt
    for i in range(4):
        assert f"PERSISTED-{i}" in user_prompt
    assert "TRANSIENT-USER-PREFACE" not in user_prompt

    # Persisted history keeps persisted_sys, adds new summary, and keeps PERSISTED-4..7
    assert len(session.history) == 6
    assert session.history[0] is persisted_sys
    assert session.history[1].role == "system"
    assert session.history[1].metadata.get("compacted") is True
    for actual, expected in zip(session.history[2:], conv_history[4:]):
        assert actual is expected


@pytest.mark.asyncio
async def test_p1_8_untrusted_tool_observations_provenance_alignment(monkeypatch):
    """P1.8: When a deleted persisted turn (e.g. PERSISTED-3) carries an untrusted
    tool observation and 4 transient messages precede history, both the prompt
    summary and persisted summary must be marked untrusted (no untrusted context
    promotion). Conversely, a transient untrusted preface message must not taint
    a benign persisted summary.
    """
    from routes.chat_helpers import _attach_history_coordinates
    from src.tool_capabilities import ToolRunSecurityContext

    # Subcase A: PERSISTED-3 has untrusted tool observation; 4 transient benign messages
    session, orig_history = _make_eight_stored_session("sess-untrusted-a")
    orig_history[3].metadata["tool_events"] = [
        {
            "tool": "web_fetch",
            "native_call": {"id": "c_u", "name": "web_fetch", "arguments": '{"url": "https://ex.test"}'},
            "native_result": {"content": "Untrusted remote body", "arms_gate": True},
            "output": "Untrusted remote body",
            "round": 1,
        }
    ]
    stored_msgs = _attach_history_coordinates(
        [m.to_dict() for m in session.history], session.history
    )
    transient_msgs = [
        {"role": "user", "content": f"TRANSIENT-{i}", "_agent_injected": "context"}
        for i in range(4)
    ]
    prompt_msgs = [{"role": "system", "content": "SYS"}] + transient_msgs + stored_msgs

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Summarized web_fetch"))

    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://test", "m", prompt_msgs, context_length=1, persist=True
    )
    assert was_compacted is True
    prompt_summary = next(
        m for m in compacted if m.get("role") == "system" and "[Conversation summary" in m.get("content", "")
    )
    assert prompt_summary.get("metadata", {}).get("tool_gate_untrusted") is True
    assert session.history[0].metadata.get("tool_gate_untrusted") is True
    gate = ToolRunSecurityContext()
    gate.observe_messages(compacted)
    assert gate.external_untrusted_context_seen is True

    # Subcase B: Stored messages are benign, transient preface has untrusted webpage context
    sess_b, _ = _make_eight_stored_session("sess-untrusted-b")
    stored_b = _attach_history_coordinates(
        [m.to_dict() for m in sess_b.history], sess_b.history
    )
    prompt_b = (
        [{"role": "system", "content": "SYS"}]
        + [untrusted_context_message("webpage", "Transient untrusted webpage")]
        + stored_b
    )
    compacted_b, _, was_compacted_b = await cc.maybe_compact(
        sess_b, "http://test", "m", prompt_b, context_length=1, persist=True
    )
    assert was_compacted_b is True
    # Persisted summary is derived only from benign stored turns, so not tainted
    assert sess_b.history[0].metadata.get("tool_gate_untrusted") is not True
    # Current turn's compacted prompt still retains the transient untrusted webpage message
    gate_b = ToolRunSecurityContext()
    gate_b.observe_messages(compacted_b)
    assert gate_b.external_untrusted_context_seen is True
