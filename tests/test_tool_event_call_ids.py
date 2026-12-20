"""Call identity at the canonical batch boundary."""
import json

import pytest

from src.agent_runtime.canonical_engine import validate_batch
from src.agent_runtime.canonical_provider import CandidateRound
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def test_native_call_identity_survives_conversion_and_cannot_be_reused():
    call_id = "chatcmpl-tool-exact"
    result = CandidateRound(native_seen=True, calls=[{
        "id": call_id, "name": "read_file", "arguments": '{"path":"input.txt"}',
    }])
    [(call, _)] = validate_batch(result, FUNCTION_TOOL_SCHEMAS, set())
    assert call["id"] == call_id
    with pytest.raises(ValueError, match="already dispatched"):
        validate_batch(result, FUNCTION_TOOL_SCHEMAS, {call_id})


def test_generated_call_ids_are_stable_and_distinguish_positions_and_rounds():
    def ids(round_number):
        result = CandidateRound(text="".join(
            "<tool_call>" + json.dumps({"name": "read_file", "arguments": {"path": path}}) + "</tool_call>"
            for path in ["one.txt", "two.txt"]
        ))
        return [call["id"] for call, _ in validate_batch(
            result, FUNCTION_TOOL_SCHEMAS, set(), round_number=round_number,
        )]

    first = ids(1)
    assert first == ids(1)
    assert len(set(first)) == 2
    assert set(first).isdisjoint(ids(2))
