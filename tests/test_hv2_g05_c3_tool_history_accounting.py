import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from core.models import ChatMessage
import src.context_compactor as cc
from src.tool_history import project_tool_history, flatten_tool_history


def _build_large_tool_turn_fixture():
    """Build a deterministic fixture with stored tool_events and clean_v3_turn."""
    # Stored turn with large tool observation
    tool_turn = {
        "role": "assistant",
        "content": "I researched the codebase.",
        "metadata": {
            "tool_events": [
                {
                    "tool": "web_search",
                    "native_call": {
                        "id": "call_search_1",
                        "name": "web_search",
                        "arguments": '{"query": "odysseus architecture overview"}',
                    },
                    "native_result": {
                        "content": "Odysseus architecture evidence " * 100,
                        "arms_gate": False,
                    },
                    "output": "Odysseus architecture evidence " * 100,
                    "round": 1,
                }
            ]
        },
    }
    msgs = [
        {"role": "user", "content": "Question 1 " * 50},
        tool_turn,
        {"role": "user", "content": "Question 2 " * 50},
        {"role": "assistant", "content": "Answer 2 " * 50},
    ]
    return msgs


def test_measure_unprojected_vs_model_visible_token_difference():
    msgs = _build_large_tool_turn_fixture()
    # Baseline estimate_tokens sees only prose in msgs
    raw_tokens = cc.estimate_tokens(msgs)
    # Model-visible projected tokens
    projected = project_tool_history(msgs)
    visible_tokens = cc.estimate_tokens(projected)

    # Significant token discrepancy
    assert visible_tokens > raw_tokens + 200, (
        f"Expected visible tokens ({visible_tokens}) to exceed unprojected ({raw_tokens}) by >200"
    )

    # Using context_compactor's message token estimator accounts for the model-visible tokens
    accounted_tokens = cc._estimate_message_tokens(msgs)
    assert accounted_tokens >= visible_tokens - 20, (
        f"Accounted tokens ({accounted_tokens}) must reflect visible tokens ({visible_tokens})"
    )


def test_accounted_tokens_does_not_double_count_projected_messages():
    msgs = _build_large_tool_turn_fixture()
    projected = project_tool_history(msgs)
    visible_tokens = cc.estimate_tokens(projected)
    accounted_projected = cc._estimate_message_tokens(projected)

    # Must be identical; no double counting
    assert accounted_projected == visible_tokens


@pytest.mark.asyncio
async def test_maybe_compact_triggers_based_on_tool_history_accounting(monkeypatch):
    msgs = _build_large_tool_turn_fixture()
    captured_summary_messages = []

    async def fake_summary(url, model, s_msgs, **kwargs):
        captured_summary_messages.extend(s_msgs)
        return "Compacted summary of research and tools"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", fake_summary)

    # Budget is 800 tokens. Raw msgs is ~180 tokens (<800), but with tool events it is >1000 tokens (>800).
    session = SimpleNamespace(id="sess-c3", history=[ChatMessage(**m) for m in msgs])
    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate/v1",
        "model",
        msgs,
        context_length=800,
        persist=False,
    )

    assert was_compacted is True, "Compaction should trigger because tool history overflows the budget"

    # Verify that summary input included tool operations
    assert captured_summary_messages, "Summary LLM call should have been made"
    summary_user_text = captured_summary_messages[-1]["content"]
    assert "web_search" in summary_user_text, (
        f"Summary input must include tool operation name; got: {summary_user_text}"
    )
    assert "odysseus architecture" in summary_user_text, (
        f"Summary input must include tool arguments or output; got: {summary_user_text}"
    )


@pytest.mark.asyncio
async def test_maybe_compact_summary_input_includes_clean_v3_turn(monkeypatch):
    captured_summary_messages = []

    async def fake_summary(url, model, s_msgs, **kwargs):
        captured_summary_messages.extend(s_msgs)
        return "Compacted summary with clean trace"

    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", fake_summary)

    clean_trace = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_c", "type": "function", "function": {"name": "fetch_notes", "arguments": '{"id": 42}'}}
        ]},
        {"role": "tool", "tool_call_id": "call_c", "content": "Notes content: confidential strategy"},
        {"role": "assistant", "content": "I read the strategy."},
    ]
    msgs = [
        {"role": "user", "content": "User request 1"},
        {"role": "assistant", "content": "I read the strategy.", "metadata": {"clean_v3_turn": clean_trace}},
        {"role": "user", "content": "User request 2"},
        {"role": "assistant", "content": "Second answer"},
    ]
    session = SimpleNamespace(id="sess-clean", history=[ChatMessage(**m) for m in msgs])
    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate/v1",
        "model",
        msgs,
        context_length=1,
        persist=False,
    )
    assert was_compacted is True
    summary_user_text = captured_summary_messages[-1]["content"]
    assert "fetch_notes" in summary_user_text or "confidential strategy" in summary_user_text, (
        f"Summary input must include clean_v3_turn tool activity; got: {summary_user_text}"
    )


def test_p2_1_fully_unprojected_history():
    """P2.1: Fully unprojected history with multiple tool turns accounts for model-visible tool tokens."""
    turn_1 = {
        "role": "assistant",
        "content": "Answer 1",
        "metadata": {
            "tool_events": [
                {
                    "tool": "web_search",
                    "native_call": {"id": "c1", "name": "web_search", "arguments": '{"q": "doc 1"}'},
                    "native_result": {"content": "Doc 1 result " * 50, "arms_gate": False},
                    "output": "Doc 1 result " * 50,
                }
            ]
        },
    }
    turn_2 = {
        "role": "assistant",
        "content": "Answer 2",
        "metadata": {
            "tool_events": [
                {
                    "tool": "read_file",
                    "native_call": {"id": "c2", "name": "read_file", "arguments": '{"path": "file2.py"}'},
                    "native_result": {"content": "File 2 content " * 50, "arms_gate": False},
                    "output": "File 2 content " * 50,
                }
            ]
        },
    }
    msgs = [
        {"role": "user", "content": "Question 1"},
        turn_1,
        {"role": "user", "content": "Question 2"},
        turn_2,
    ]
    raw_tokens = cc.estimate_tokens(msgs)
    visible_tokens = cc.estimate_tokens(project_tool_history(msgs))
    accounted = cc._estimate_message_tokens(msgs)

    assert accounted > raw_tokens + 100
    assert abs(accounted - visible_tokens) <= 20


def test_p2_2_fully_projected_history():
    """P2.2: Fully projected history must equal estimate_tokens without double-counting."""
    msgs = _build_large_tool_turn_fixture()
    projected = project_tool_history(msgs)
    visible_tokens = cc.estimate_tokens(projected)
    accounted = cc._estimate_message_tokens(projected)

    assert accounted == visible_tokens


def test_p2_3_mixed_projected_and_unprojected_history():
    """P2.3: In a message sequence with BOTH projected and unprojected tool turns,
    the unprojected turn must not be skipped by a global has_projected check.
    """
    unprojected_msg = {
        "role": "assistant",
        "content": "Final answer",
        "metadata": {
            "tool_events": [
                {
                    "id": "call_unproj",
                    "tool": "read_file",
                    "arguments": {"path": "/tmp/a.txt"},
                    "output": "X" * 1200,
                }
            ]
        },
    }
    projected_msgs = [
        {
            "role": "assistant",
            "content": "",
            "_tool_history": True,
            "tool_calls": [{"id": "call_proj", "type": "function", "function": {"name": "ls", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call_proj",
            "name": "ls",
            "content": "ok",
            "_tool_history": True,
        },
    ]

    t_unproj = cc._estimate_message_tokens([unprojected_msg])
    t_proj = cc._estimate_message_tokens(projected_msgs)
    t_mixed = cc._estimate_message_tokens(projected_msgs + [unprojected_msg])

    # Unprojected alone should account for its tool output (~370 to ~550 tokens)
    assert t_unproj > 250, f"Unprojected tokens too low: {t_unproj}"
    # Mixed should account for BOTH projected and unprojected, not collapse to prose-only
    assert t_mixed >= t_proj + t_unproj - 20, (
        f"Mixed tokens {t_mixed} collapsed! Expected >= {t_proj + t_unproj - 20}"
    )


def test_p2_4_multiple_tool_events_per_stored_turn():
    """P2.4: Multiple tool events on a single stored turn must all be accounted for."""
    multi_event_msg = {
        "role": "assistant",
        "content": "Completed all 3 actions.",
        "metadata": {
            "tool_events": [
                {
                    "tool": "action_1",
                    "native_call": {"id": "c1", "name": "action_1", "arguments": '{"x": 1}'},
                    "native_result": {"content": "A" * 400, "arms_gate": False},
                    "output": "A" * 400,
                },
                {
                    "tool": "action_2",
                    "native_call": {"id": "c2", "name": "action_2", "arguments": '{"y": 2}'},
                    "native_result": {"content": "B" * 400, "arms_gate": False},
                    "output": "B" * 400,
                },
                {
                    "tool": "action_3",
                    "native_call": {"id": "c3", "name": "action_3", "arguments": '{"z": 3}'},
                    "native_result": {"content": "C" * 400, "arms_gate": False},
                    "output": "C" * 400,
                },
            ]
        },
    }
    msgs = [{"role": "user", "content": "Run 3 actions"}, multi_event_msg]
    accounted = cc._estimate_message_tokens(msgs)
    visible = cc.estimate_tokens(project_tool_history(msgs))

    assert accounted > cc.estimate_tokens(msgs) + 300
    assert abs(accounted - visible) <= 30


def test_p2_5_clean_v3_turn_metadata_mixed_accounting():
    """P2.5: clean_v3_turn metadata in mixed history is accounted for without double-counting prose."""
    clean_trace = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_clean", "type": "function", "function": {"name": "fetch_notes", "arguments": '{"id": 42}'}}
        ]},
        {"role": "tool", "tool_call_id": "call_clean", "content": "Notes content: " + ("strategy " * 100)},
        {"role": "assistant", "content": "I read the strategy."},
    ]
    unprojected_clean = {
        "role": "assistant",
        "content": "I read the strategy.",
        "metadata": {"clean_v3_turn": clean_trace},
    }
    live_turn = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "live_1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "live_1", "content": "file.txt"},
    ]
    mixed = [unprojected_clean, *live_turn]

    t_clean_alone = cc._estimate_message_tokens([unprojected_clean])
    t_live_alone = cc._estimate_message_tokens(live_turn)
    t_mixed = cc._estimate_message_tokens(mixed)

    assert t_clean_alone > cc.estimate_tokens([unprojected_clean]) + 100
    assert t_mixed >= t_clean_alone + t_live_alone - 20


def test_p2_6_large_bounded_tool_observations():
    """P2.6: Very large tool observations (>5000 chars) are bounded consistently with tool_history."""
    huge_msg = {
        "role": "assistant",
        "content": "Done reading huge file.",
        "metadata": {
            "tool_events": [
                {
                    "tool": "read_file",
                    "native_call": {"id": "c_huge", "name": "read_file", "arguments": '{"p": "big.txt"}'},
                    "native_result": {"content": "W" * 10000, "arms_gate": False},
                    "output": "W" * 10000,
                }
            ]
        },
    }
    msgs = [{"role": "user", "content": "read big file"}, huge_msg]
    accounted = cc._estimate_message_tokens(msgs)
    visible = cc.estimate_tokens(project_tool_history(msgs))

    # Should be bounded to ~1500 chars (+ overhead), not 10,000 chars
    assert accounted < 1500
    assert abs(accounted - visible) <= 20


def test_p2_7_no_double_counting_across_projected_and_flattened_history():
    """P2.7: Flattened textual tool history (source == 'prior tool results') and native projected
    history (_tool_history == True) are never double-counted when passed to _estimate_message_tokens.
    """
    msgs = _build_large_tool_turn_fixture()
    projected = project_tool_history(msgs)
    flattened = flatten_tool_history(projected)

    # Both must match estimate_tokens exactly with 0 inflation
    assert cc._estimate_message_tokens(projected) == cc.estimate_tokens(projected)
    assert cc._estimate_message_tokens(flattened) == cc.estimate_tokens(flattened)


@pytest.mark.asyncio
async def test_p2_8_compaction_threshold_behavior_with_mixed_history(monkeypatch):
    """P2.8: Compaction threshold triggers on mixed history because unprojected tool events
    are properly accounted for, even when live projected messages are present.
    """
    unprojected_tool_msg = {
        "role": "assistant",
        "content": "Turn 1 answer",
        "metadata": {
            "tool_events": [
                {
                    "tool": "web_search",
                    "native_call": {"id": "call_1", "name": "web_search", "arguments": '{"q": "test"}'},
                    "native_result": {"content": "Data " * 300, "arms_gate": False},
                    "output": "Data " * 300,
                }
            ]
        },
    }
    live_projected = [
        {"role": "assistant", "content": None, "_tool_history": True, "tool_calls": [{"id": "c_live", "type": "function", "function": {"name": "ls", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c_live", "content": "res", "_tool_history": True},
    ]
    msgs = [
        {"role": "user", "content": "User 1"},
        unprojected_tool_msg,
        {"role": "user", "content": "User 2"},
        *live_projected,
        {"role": "assistant", "content": "Turn 2 answer"},
    ]
    session = SimpleNamespace(id="sess-mixed-thresh", history=[ChatMessage(**{"role": m.get("role", "user"), "content": m.get("content") or ""}) for m in msgs])

    # Unprojected raw tokens alone without tool accounting is ~60 tokens.
    # With tool accounting it is >400 tokens. Set context_length=400 (threshold 85% = 340).
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Summary of mixed history"))

    compacted, _, was_compacted = await cc.maybe_compact(
        session,
        "http://candidate/v1",
        "model",
        msgs,
        context_length=400,
        persist=False,
    )
    assert was_compacted is True, "Mixed history must trigger compaction when tool tokens overflow budget"
