"""OpenAI-compatible native tool termination rules."""

import pytest

from src.llm_core import OpenAIStreamTermination


@pytest.mark.parametrize('frames, done, released', [
    ([{'finish_reason': 'stop'}], False, True),
    ([{'finish_reason': 'tool_calls'}], False, True),
    ([{'finish_reason': 'function_call'}], False, True),
    ([], True, True),
    ([], False, False),
    ([{'finish_reason': 'length'}], True, False),
    ([{'finish_reason': 'content_filter'}], True, False),
    ([{'finish_reason': 'length'}, {'finish_reason': 'tool_calls'}], True, False),
    ([{'finish_reason': 'tool_calls'}, {'finish_reason': 'length'}], False, False),
    ([{'finish_reason': None}], False, False),
    ([{'finish_reason': 'surprise'}], True, False),
], ids=['stop', 'tool_calls', 'function_call', 'done', 'eof', 'length', 'content_filter',
        'sticky_failure_then_success', 'success_then_failure', 'null_finish', 'unknown_reason'])
def test_the_shared_rule(frames, done, released):
    rule = OpenAIStreamTermination()
    for choice in frames:
        rule.observe([choice])
    calls = [{'id': 'c1', 'name': 'manage_notes', 'arguments': '{"action":"add","title":"fixture"}'}]

    assert rule.releases(calls, done=done) is released
    assert rule.releases([], done=done) is True, 'no calls: nothing to release'


def test_the_shared_rule_reads_the_first_choice_only():
    rule = OpenAIStreamTermination()
    rule.observe([{'finish_reason': 'tool_calls'}, {'finish_reason': 'length'}])
    rule.observe([])
    rule.observe(['garbage'])

    assert rule.releases([{'id': 'c', 'name': 'n', 'arguments': '{}'}], done=False)
