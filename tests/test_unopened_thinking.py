"""Reasoning whose opening tag the server left out does not become the answer."""
import json

import pytest

from routes.chat_routes import _AgentRenderState
from src.agent_runtime.canonical_provider import CandidateRound
from src.llm_core import _InlineThinkingStream
from src.text_helpers import THINKING_END, split_unopened_thinking, strip_think


@pytest.mark.parametrize("text, reasoning, answer", [
    ("The user wants x.\n</think>\n\nHello.", "The user wants x.", "Hello."),
    ("Hm.</thinking>\nHello.", "Hm.", "Hello."),
    # Not of that form: nothing changes.
    ("Hello.", "", "Hello."),
    ("<think>Hm.</think>Hello.", "", "<think>Hm.</think>Hello."),
    ("</think>\n\nHello.", "", "</think>\n\nHello."),
    ("Hello.</think>", "", "Hello.</think>"),
    ("Close it with </think> at the end.", "", "Close it with </think> at the end."),
])
def test_the_text_before_the_tag_is_reasoning(text, reasoning, answer):
    assert split_unopened_thinking(text) == (reasoning, answer)


def test_background_results_hold_only_the_answer():
    assert strip_think("The user wants a title.\n</think>\n\nTrip to Porto") == "Trip to Porto"
    assert strip_think("<think>a</think>One <think>b</think>two") == "One two"


def feed(text, size):
    stream = _InlineThinkingStream()
    parts = [part for i in range(0, len(text), size) for part in stream.feed(text[i:i + size])]
    return parts + stream.feed("", final=True)


@pytest.mark.parametrize("size", [1, 3, 7, 200])
@pytest.mark.parametrize("text, before, after", [
    ("Hm, a greeting.\n</think>\n\nHello.", "Hm, a greeting.\n", "\n\nHello."),
    ("Hm.</think>\nOne</think> two", "Hm.", "\nOne two"),
])
def test_the_stream_marks_where_reasoning_ended(size, text, before, after):
    parts = feed(text, size)
    assert not any(private for _, private in parts)
    shown = [value for value, _ in parts]
    where = shown.index(THINKING_END)
    assert "".join(shown[:where]) == before and "".join(shown[where + 1:]) == after


@pytest.mark.parametrize("size", [1, 5, 200])
@pytest.mark.parametrize("text", [
    "<think>Hm.</think>Hello.", "</think>\n\nHello.", "Write </think> to close it.", "Hello.",
    "Hello.</think>",
])
def test_other_text_is_not_marked(size, text):
    assert THINKING_END not in [value for value, _ in feed(text, size)]


def delta(text):
    return "data: " + json.dumps({"delta": text}) + "\n\n"


@pytest.mark.parametrize("held", [False, True])
def test_the_agent_keeps_reasoning_out_of_its_answer(held):
    result = CandidateRound()
    shown = [json.loads(chunk[6:]) for text in ("The user wants x.", THINKING_END, "Hello.")
             for chunk in result.observe(delta(text), hold_answer=held)]

    assert (result.reasoning, result.text) == ("The user wants x.", "Hello.")
    if held:
        assert shown == [{"delta": "The user wants x.", "thinking": True}]
    else:
        assert [event["delta"] for event in shown] == ["The user wants x.", THINKING_END, "Hello."]


def test_the_saved_agent_reply_keeps_earlier_rounds():
    state = _AgentRenderState()
    for event in ({"type": "agent_step", "round": 1}, {"delta": "I will look."}, {"type": "agent_step", "round": 2},
                  {"delta": "Now the result."}, {"delta": THINKING_END}, {"delta": " Here it is."}):
        state.consume(event)
    assert state.content == "I will look. Here it is."
    assert state.reasoning == "Now the result."


@pytest.mark.parametrize("rejected", [False, True])
def test_reasoning_that_the_check_rejects_is_not_saved(rejected):
    state = _AgentRenderState()
    for event in ({"delta": "I ran the tests.", "thinking": True}, {"delta": "All tests passed."},
                  {"type": "final_response", "content": "Checked.", **({"drop_reasoning": True} if rejected else {})}):
        state.consume(event)
    assert (state.content, state.reasoning) == ("Checked.", "" if rejected else "I ran the tests.")
