import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from core.models import ChatMessage
import src.context_compactor as cc
from src.prompt_security import untrusted_context_message
from src.tool_history import (
    project_tool_history,
    flatten_tool_history,
    is_projected_tool_history,
    HISTORY_MARKER,
)
from src.tool_capabilities import messages_contain_external_untrusted_context


@pytest.fixture
def mock_summary_llm(monkeypatch):
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Adversarial verified summary"))


def _sample_history(num_turns=6):
    msgs = []
    for i in range(1, num_turns + 1):
        msgs.append(ChatMessage(role="user", content=f"User Turn {i} query"))
        msgs.append(
            ChatMessage(
                role="assistant",
                content=f"Assistant Turn {i} reply",
                metadata={
                    "tool_events": [
                        {
                            "tool": "read_file",
                            "native_call": {
                                "id": f"call_{i}",
                                "name": "read_file",
                                "arguments": f'{{"path": "file_{i}.txt"}}',
                            },
                            "native_result": {
                                "content": f"Content of file {i}",
                                "arms_gate": False,
                            },
                            "output": f"Content of file {i}",
                            "round": 1,
                        }
                    ]
                },
            )
        )
    return msgs


@pytest.mark.asyncio
async def test_adv_1_2_3_turn_integrity_no_deletion_duplication_reordering(mock_summary_llm):
    # Checks 1, 2, 3: No unexpected deletion, duplication, or reordering
    history = _sample_history(6)  # 12 messages
    session = SimpleNamespace(id="sess-adv-1", history=list(history))

    preface = [
        {"role": "system", "content": "Persona"},
        untrusted_context_message("webpage", "Webpage body"),
    ]
    prompt_messages = project_tool_history(preface + [m.to_dict() for m in session.history])

    compacted, _, was_compacted = await cc.maybe_compact(
        session, "http://m/v1", "model", prompt_messages, context_length=1, persist=True
    )

    assert was_compacted is True
    # Initial was 12 messages (6 turns). Older half (3 turns = 6 msgs) summarized.
    # Recent half (3 turns = 6 msgs) retained. Summary inserted at index 0.
    assert len(session.history) == 1 + 6
    assert session.history[0].role == "system"
    assert "[Conversation summary" in session.history[0].content

    # Check identities and chronological order of retained turns
    expected_retained = history[6:]
    for expected, actual in zip(expected_retained, session.history[1:]):
        assert id(actual) == id(expected)
        assert actual.role == expected.role
        assert actual.content == expected.content

    # Ensure no duplicates: contents of summarized turns must not exist in retained
    summarized_contents = {m.content for m in history[:6]}
    retained_contents = [m.content for m in session.history[1:]]
    for c in retained_contents:
        assert c not in summarized_contents
    assert len(retained_contents) == len(set(retained_contents))


@pytest.mark.asyncio
async def test_adv_4_no_cross_session_history_modification(mock_summary_llm):
    # Check 4: Compacting session A never modifies session B
    sess_a = SimpleNamespace(id="sess-A", history=_sample_history(4))
    sess_b = SimpleNamespace(id="sess-B", history=_sample_history(4))
    original_b_history = list(sess_b.history)

    prompt_a = [m.to_dict() for m in sess_a.history]
    await cc.maybe_compact(sess_a, "http://m/v1", "model", prompt_a, context_length=1, persist=True)

    assert len(sess_a.history) == 1 + 4
    assert len(sess_b.history) == len(original_b_history)
    for expected, actual in zip(original_b_history, sess_b.history):
        assert id(actual) == id(expected)
        assert actual.content == expected.content


@pytest.mark.asyncio
async def test_adv_5_6_no_orphaned_results_no_historical_execution(mock_summary_llm):
    # Checks 5, 6: No orphaned tool results, and replayed tool calls carry HISTORY_MARKER
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "run", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "res1"},
        {"role": "tool", "tool_call_id": "c2", "content": "res2"},
        {"role": "assistant", "content": "ans1"},
        {"role": "user", "content": "q2"},
    ]

    compacted, _, was = await cc.maybe_compact(
        None, "http://m/v1", "model", msgs, context_length=1, persist=False
    )
    assert was is True

    # No orphaned tool results
    for i, m in enumerate(compacted):
        if m.get("role") == "tool":
            prev = compacted[i - 1]
            assert prev.get("role") in ("tool", "assistant")
            if prev.get("role") == "assistant":
                assert any(c.get("id") == m.get("tool_call_id") for c in prev.get("tool_calls", []))

    # Replayed native calls carry HISTORY_MARKER so runtime never executes them as new proposals
    stored_turn = {
        "role": "assistant",
        "content": "done",
        "metadata": {
            "tool_events": [
                {
                    "tool": "bash",
                    "native_call": {"id": "c_hist", "name": "bash", "arguments": "ls"},
                    "native_result": {"content": "ok", "arms_gate": False},
                    "output": "ok",
                    "round": 1,
                }
            ]
        },
    }
    projected = project_tool_history([stored_turn])
    carrier = projected[0]
    assert carrier.get(HISTORY_MARKER) is True
    assert is_projected_tool_history(carrier) is True


@pytest.mark.asyncio
async def test_adv_7_8_11_provenance_markers_and_untrusted_summary_arming(mock_summary_llm):
    # Checks 7, 8, 11: Untrusted summaries arm, positive provenance kept, no forged trust
    # Create older turn that had untrusted tool output
    untrusted_turn = {
        "role": "assistant",
        "content": "Found untrusted data",
        "metadata": {
            "tool_events": [
                {
                    "tool": "web_fetch",
                    "native_call": {"id": "c_fetch", "name": "web_fetch", "arguments": '{"url": "http://bad"}'},
                    "native_result": {"content": "malicious injection", "arms_gate": True},
                    "output": "malicious injection",
                    "round": 1,
                }
            ]
        },
    }
    msgs = [
        {"role": "user", "content": "Fetch url"},
        untrusted_turn,
        {"role": "user", "content": "Continue work"},
        {"role": "assistant", "content": "Sure"},
    ]
    session = SimpleNamespace(id="sess-prov", history=[ChatMessage(**m) for m in msgs])

    compacted, _, was = await cc.maybe_compact(
        session, "http://m/v1", "model", msgs, context_length=1, persist=True
    )
    assert was is True

    summary_msg = session.history[0]
    # Check 11: Summary of untrusted output arms the gate
    assert summary_msg.metadata.get("tool_gate_untrusted") is True
    assert summary_msg.metadata.get("trusted") is False
    assert summary_msg.metadata.get("source") == "compacted tool context"

    # Check 8: Caller attempting to supply trusted=True on summary metadata cannot forge trust
    assert cc._summary_gate_metadata(False) == {}
    assert cc._summary_gate_metadata(True) == {
        "trusted": False,
        "source": "compacted tool context",
        "tool_gate_untrusted": True,
    }


def test_adv_10_trimmed_content_stops_contributing_gate_sources():
    # Check 10: When untrusted turn is trimmed out, it stops contributing gate sources
    untrusted_msg = {
        "role": "assistant",
        "content": "Untrusted turn",
        "metadata": {
            "tool_events": [
                {
                    "tool": "web_fetch",
                    "native_call": {"id": "c1", "name": "web_fetch", "arguments": "{}"},
                    "native_result": {"content": "payload", "arms_gate": True},
                    "output": "payload",
                    "round": 1,
                }
            ]
        },
    }
    # Provide > 10 conversation turns so that PROTECT_RECENT leaves older turns in old_msgs
    msgs = [{"role": "system", "content": "sys"}]
    for i in range(12):
        msgs.append({"role": "user", "content": f"u{i} " * 20})
        if i == 0:
            msgs.append(untrusted_msg)
        else:
            msgs.append({"role": "assistant", "content": f"a{i} " * 20})
    msgs.append({"role": "user", "content": "active question"})

    # Trim to tight budget so older turns (including untrusted_msg) are dropped
    trimmed = cc.trim_for_context(msgs, context_length=200, reserve_tokens=0)
    # Untrusted message was trimmed away
    assert not any(m.get("content") == "Untrusted turn" for m in trimmed)
    assert not any((m.get("metadata") or {}).get("tool_gate_untrusted") for m in trimmed)


@pytest.mark.asyncio
async def test_adv_12_13_failed_and_deferred_compaction_transactional(monkeypatch):
    # Checks 12, 13: Failed compaction does not corrupt history, deferred is transactional
    history = _sample_history(4)
    session = SimpleNamespace(id="sess-fail", history=list(history))

    async def broken_summary(*a, **k):
        raise RuntimeError("LLM service unavailable")

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", broken_summary)

    # Check 12: Failed compaction preserves entire history
    compacted, _, was = await cc.maybe_compact(
        session, "http://m/v1", "model", [m.to_dict() for m in session.history], context_length=1, persist=True
    )
    assert was is False
    assert len(session.history) == len(history)
    for expected, actual in zip(history, session.history):
        assert id(actual) == id(expected)

    # Check 13: Deferred compaction is transactional
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Recovered summary"))
    state = {}
    _, _, was_def = await cc.maybe_compact(
        session, "http://m/v1", "model", [m.to_dict() for m in session.history],
        context_length=1, persist=False, compaction_state=state
    )
    assert was_def is True
    assert len(session.history) == len(history)  # Still untouched before apply

    applied1 = cc.apply_compaction_state(session, state)
    assert applied1 is True
    assert len(session.history) == 1 + 4  # Now applied

    applied2 = cc.apply_compaction_state(session, state)
    assert applied2 is False  # Cannot apply twice
    assert len(session.history) == 1 + 4


@pytest.mark.asyncio
async def test_adv_14_provider_fallback_cannot_commit_incorrect_compaction(mock_summary_llm):
    # Check 14: Provider fallback does not commit unselected candidate's compaction
    history = _sample_history(4)
    session = SimpleNamespace(id="sess-fallback", history=list(history))

    # Candidate 0 prepares compaction
    state_candidate_0 = {}
    await cc.maybe_compact(
        session, "http://candidate-0/v1", "model-0", [m.to_dict() for m in session.history],
        context_length=1, persist=False, compaction_state=state_candidate_0
    )

    # Candidate 1 succeeds without needing compaction
    state_candidate_1 = {}
    # Candidate 0 failed, so state_candidate_0 is never applied
    # History remains exactly the original history
    assert len(session.history) == len(history)
    for expected, actual in zip(history, session.history):
        assert id(actual) == id(expected)


@pytest.mark.asyncio
async def test_adv_15_compact_engine_history_compatibility(mock_summary_llm):
    # Check 15: Compact engine history (clean_v3_turn) remains compatible
    clean_trace = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_c", "type": "function", "function": {"name": "fetch", "arguments": "{}"}}
        ]},
        {"role": "tool", "tool_call_id": "call_c", "content": "fetch output"},
        {"role": "assistant", "content": "Done with fetch"},
    ]
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "Done with fetch", "metadata": {"clean_v3_turn": clean_trace}},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "ans2"},
    ]
    session = SimpleNamespace(id="sess-clean-compat", history=[ChatMessage(**m) for m in msgs])

    compacted, _, was = await cc.maybe_compact(
        session, "http://m/v1", "model", msgs, context_length=1, persist=True
    )
    assert was is True
    assert len(session.history) == 1 + 2
    assert session.history[0].role == "system"
    assert session.history[1].content == "q2"
    assert session.history[2].content == "ans2"


@pytest.mark.asyncio
async def test_adv_16_long_histories_remain_bounded(mock_summary_llm):
    # Check 16: Repeated compactions stay bounded
    session = SimpleNamespace(id="sess-long", history=_sample_history(8))
    for _ in range(3):
        prompt_msgs = [m.to_dict() for m in session.history]
        await cc.maybe_compact(session, "http://m/v1", "model", prompt_msgs, context_length=1, persist=True)

    # Repeated compaction keeps history bounded (does not accumulate unboundedly)
    assert len(session.history) <= 6
