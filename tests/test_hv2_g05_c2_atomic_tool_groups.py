import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace
import src.context_compactor as cc
from src.tool_history import project_tool_history, flatten_tool_history


def _assert_no_orphans_or_unanswered(messages):
    """Protocol check:
    1. Every role='tool' message must be preceded immediately by an assistant
       message carrying tool_calls (or another tool message in the same batch).
    2. Every tool message's tool_call_id must match a tool_call in the preceding assistant message.
    3. Every tool_call in the assistant message must have a corresponding tool message with matching id.
    """
    i = 0
    while i < len(messages):
        m = messages[i]
        role = m.get("role")
        if role == "tool":
            pytest.fail(f"Orphaned tool message found at index {i}: id={m.get('tool_call_id')}")
        if role == "assistant" and m.get("tool_calls"):
            calls = m.get("tool_calls") or []
            call_ids = [c["id"] for c in calls if isinstance(c, dict) and "id" in c]
            assert len(call_ids) == len(calls), f"Malformed tool_calls at index {i}: {calls}"
            # Check following messages
            j = i + 1
            result_ids = []
            while j < len(messages) and messages[j].get("role") == "tool":
                t_msg = messages[j]
                t_id = t_msg.get("tool_call_id")
                assert t_id is not None, f"Tool message at index {j} has no tool_call_id"
                result_ids.append(t_id)
                j += 1
            # Must have at least one tool result
            assert result_ids, f"Assistant at index {i} has tool_calls but no following tool messages"
            # Every call must have a matching result and vice versa
            assert set(call_ids) == set(result_ids), (
                f"Mismatch between calls {call_ids} and results {result_ids} at index {i}"
            )
            i = j
        else:
            i += 1


def test_sanitize_drops_orphaned_tool_messages():
    # Standalone tool message with no preceding assistant
    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "tool", "tool_call_id": "call_orphan", "content": "orphan output"},
        {"role": "assistant", "content": "world"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    _assert_no_orphans_or_unanswered(cleaned)
    assert len(cleaned) == 2
    assert cleaned[0]["role"] == "user"
    assert cleaned[1]["role"] == "assistant"


def test_sanitize_matches_tool_call_ids_and_filters_unanswered_calls():
    # Assistant has c1 and c2, but only c1 is answered
    msgs = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f1", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "f2", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result 1"},
        {"role": "user", "content": "next question"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    _assert_no_orphans_or_unanswered(cleaned)
    assert len(cleaned) == 4
    # Check that call_2 was removed from assistant tool_calls while call_1 was preserved
    assert len(cleaned[1]["tool_calls"]) == 1
    assert cleaned[1]["tool_calls"][0]["id"] == "call_1"


def test_sanitize_strips_dangling_tool_calls_with_unmatched_tool_id():
    # Tool message has id that does not match assistant's call id
    msgs = [
        {"role": "assistant", "content": "Thinking about it", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f1", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_other_unrelated", "content": "bad result"},
        {"role": "user", "content": "next question"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    _assert_no_orphans_or_unanswered(cleaned)
    assert len(cleaned) == 2
    assert cleaned[0]["role"] == "assistant"
    assert "tool_calls" not in cleaned[0]
    assert cleaned[0]["content"] == "Thinking about it"


@pytest.mark.asyncio
async def test_maybe_compact_never_splits_tool_call_group(monkeypatch):
    monkeypatch.setattr(cc, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(cc, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(cc, "llm_call_async", AsyncMock(return_value="Summary"))

    msgs = [
        {"role": "system", "content": "System prompt " * 20},
        {"role": "user", "content": "User request 1"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "tool_a", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "tool_b", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "Result A"},
        {"role": "tool", "tool_call_id": "call_2", "content": "Result B"},
        {"role": "assistant", "content": "Answer 1"},
        {"role": "user", "content": "User request 2"},
    ]
    # In baseline, split_point = 6 // 2 = 3, which cuts between tool 1 and tool 2.
    compacted, _, was_compacted = await cc.maybe_compact(
        None, "http://candidate/v1", "model", msgs, context_length=1, persist=False
    )
    assert was_compacted is True
    _assert_no_orphans_or_unanswered(compacted)


def test_trim_for_context_pops_entire_tool_group_atomically():
    # Two tool groups in conversation, budget forces trimming across group boundaries
    msgs = [
        {"role": "system", "content": "sys " * 10},
        {"role": "user", "content": "u1 " * 10},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "t1", "arguments": "{}"}},
            {"id": "c2", "type": "function", "function": {"name": "t2", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1 " * 50},
        {"role": "tool", "tool_call_id": "c2", "content": "r2 " * 50},
        {"role": "assistant", "content": "a1 " * 10},
        {"role": "user", "content": "u2 " * 10},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c3", "type": "function", "function": {"name": "t3", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "c3", "content": "r3 " * 20},
        {"role": "assistant", "content": "a2 " * 10},
        {"role": "user", "content": "active user question"},
    ]

    for budget in range(80, 500, 20):
        trimmed = cc.trim_for_context(msgs, context_length=budget, reserve_tokens=0)
        _assert_no_orphans_or_unanswered(trimmed)


def test_trim_for_context_protect_recent_split_preserves_atomic_group():
    # Test that PROTECT_RECENT split boundary does not split a tool-call group
    # Construct msgs where protect boundary would fall between tool calls and results
    msgs = [{"role": "system", "content": "sys prompt"}]
    for idx in range(6):
        msgs.append({"role": "user", "content": f"u{idx} " * 5})
        msgs.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": f"c_{idx}_1", "type": "function", "function": {"name": "tool_a", "arguments": "{}"}},
                {"id": f"c_{idx}_2", "type": "function", "function": {"name": "tool_b", "arguments": "{}"}},
            ],
        })
        msgs.append({"role": "tool", "tool_call_id": f"c_{idx}_1", "content": f"res_{idx}_1"})
        msgs.append({"role": "tool", "tool_call_id": f"c_{idx}_2", "content": f"res_{idx}_2"})
        msgs.append({"role": "assistant", "content": f"ans_{idx}"})
    msgs.append({"role": "user", "content": "final user question"})

    for budget in range(150, 1000, 50):
        trimmed = cc.trim_for_context(msgs, context_length=budget, reserve_tokens=0)
        _assert_no_orphans_or_unanswered(trimmed)


def test_compact_replay_and_flatten_maintains_atomic_grouping():
    # Check that projected tool messages flattened to records remain coherent
    msgs = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer", "metadata": {
            "tool_events": [
                {
                    "tool": "web_search",
                    "native_call": {"id": "c1", "name": "web_search", "arguments": "{}"},
                    "native_result": {"content": "search result", "arms_gate": False},
                    "output": "search result",
                    "round": 1,
                }
            ]
        }}
    ]
    projected = project_tool_history(msgs)
    _assert_no_orphans_or_unanswered(projected)

    flattened = flatten_tool_history(projected)
    for m in flattened:
        assert m.get("role") != "tool"
        assert not m.get("tool_calls")


def test_p3_1_valid_single_call_result():
    """P3.1: Valid single call and matching result are preserved cleanly."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "Fetch note 1"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c_single", "type": "function", "function": {"name": "read_note", "arguments": '{"id": 1}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c_single", "content": "Note 1 content"},
        {"role": "assistant", "content": "Here is note 1."},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned) == 4
    assert cleaned[1]["tool_calls"][0]["id"] == "c_single"


def test_p3_2_valid_multi_call_batch():
    """P3.2: Valid multi-call batch with all matching results is preserved."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "run tools"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_b1", "type": "function", "function": {"name": "tool_1", "arguments": '{"x": 1}'}},
                {"id": "call_b2", "type": "function", "function": {"name": "tool_2", "arguments": '{"y": 2}'}},
                {"id": "call_b3", "type": "function", "function": {"name": "tool_3", "arguments": '{"z": 3}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_b1", "content": "res 1"},
        {"role": "tool", "tool_call_id": "call_b2", "content": "res 2"},
        {"role": "tool", "tool_call_id": "call_b3", "content": "res 3"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned) == 5
    assert len(cleaned[1]["tool_calls"]) == 3


def test_p3_3_duplicate_tool_call_id_result():
    """P3.3: Duplicate role=tool results sharing one tool_call_id must not both be retained."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "search"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c_dup", "type": "function", "function": {"name": "search", "arguments": '{"q": "dup"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "c_dup", "content": "result primary"},
        {"role": "tool", "tool_call_id": "c_dup", "content": "result duplicate"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    # Must have 0 protocol errors (no 'orphan or duplicate tool result')
    assert protocol_errors(cleaned) == []
    tool_results = [m for m in cleaned if m.get("role") == "tool"]
    assert len(tool_results) == 1, f"Expected 1 tool result, got {len(tool_results)}"
    assert tool_results[0]["content"] == "result primary"


def test_p3_4_missing_result():
    """P3.4: Missing tool result drops the unanswered call while preserving answered ones."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "read and write"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c_ok", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                {"id": "c_missing", "type": "function", "function": {"name": "write", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c_ok", "content": "read ok"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned[1]["tool_calls"]) == 1
    assert cleaned[1]["tool_calls"][0]["id"] == "c_ok"


def test_p3_5_unknown_result_id():
    """P3.5: Unknown result ID is dropped and unanswered call stripped without crashing."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {
            "role": "assistant",
            "content": "Prose retained",
            "tool_calls": [
                {"id": "c_expected", "type": "function", "function": {"name": "fetch", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c_unknown_ghost", "content": "ghost result"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned) == 1
    assert "tool_calls" not in cleaned[0]
    assert cleaned[0]["content"] == "Prose retained"


def test_p3_6_non_dictionary_tool_call_entry():
    """P3.6: Non-dictionary element inside tool_calls does not raise AttributeError."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "run valid tool"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                "not_a_dict_string",
                None,
                42,
                ["nested_list"],
                {"id": "c_valid", "type": "function", "function": {"name": "valid_tool", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c_valid", "content": "valid output"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned) == 3
    assert len(cleaned[1]["tool_calls"]) == 1
    assert cleaned[1]["tool_calls"][0]["id"] == "c_valid"


def test_p3_7_malformed_arguments():
    """P3.7: Tool calls with malformed arguments (dict or integer) are safely normalized without raising."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "run tools"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c_dict_args", "type": "function", "function": {"name": "t1", "arguments": {"already": "dict"}}},
                {"id": "c_int_args", "type": "function", "function": {"name": "t2", "arguments": 12345}},
                {"id": "c_none_args", "type": "function", "function": {"name": "t3", "arguments": None}},
            ],
        },
        {"role": "tool", "tool_call_id": "c_dict_args", "content": "res 1"},
        {"role": "tool", "tool_call_id": "c_int_args", "content": "res 2"},
        {"role": "tool", "tool_call_id": "c_none_args", "content": "res 3"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned[1]["tool_calls"]) == 3
    for tc in cleaned[1]["tool_calls"]:
        assert isinstance(tc["function"]["arguments"], str)


def test_p3_8_adjacent_tool_call_groups():
    """P3.8: Adjacent tool-call groups maintain group separation, and reused call IDs are handled safely."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "user", "content": "run adjacent groups"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_g1", "type": "function", "function": {"name": "t1", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c_g1", "content": "res g1"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c_g2", "type": "function", "function": {"name": "t2", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c_g2", "content": "res g2"},
    ]
    cleaned = cc._sanitize_tool_messages(msgs)
    assert protocol_errors(cleaned) == []
    assert len(cleaned) == 5

    # Subcase: second group reuses call ID from first group
    msgs_reused = [
        {"role": "user", "content": "run reused call id"},
        {
            "role": "assistant",
            "content": "First turn",
            "tool_calls": [{"id": "reused_id", "type": "function", "function": {"name": "t1", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "reused_id", "content": "res 1"},
        {
            "role": "assistant",
            "content": "Second turn",
            "tool_calls": [{"id": "reused_id", "type": "function", "function": {"name": "t2", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "reused_id", "content": "res 2"},
    ]
    cleaned_reused = cc._sanitize_tool_messages(msgs_reused)
    assert protocol_errors(cleaned_reused) == []


def test_p3_9_trimming_at_group_boundaries():
    """P3.9: Trimming across group boundaries with trim_for_context leaves clean native tool groups."""
    from evaluation.e02.observability import protocol_errors

    msgs = [
        {"role": "system", "content": "System directive"},
        {"role": "user", "content": "Initial user request"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_grp1", "type": "function", "function": {"name": "search", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_grp1", "content": "search results " * 30},
        {"role": "assistant", "content": "Analysis of search results"},
        {"role": "user", "content": "Follow-up question"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_grp2", "type": "function", "function": {"name": "fetch", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_grp2", "content": "fetch results " * 20},
        {"role": "assistant", "content": "Analysis of fetch results"},
        {"role": "user", "content": "Active request requiring notes update"},
    ]

    for budget in [100, 200, 300, 500, 800]:
        trimmed = cc.trim_for_context(msgs, context_length=budget, reserve_tokens=0)
        assert protocol_errors(trimmed) == [], f"Protocol errors at budget {budget}: {protocol_errors(trimmed)}"
