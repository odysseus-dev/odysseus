"""Contract of round_token_usage, the single token-usage rule for a round."""
import pytest

from src.agent_runtime.round_usage import round_token_usage


def usage(**overrides):
    args = dict(
        has_real_usage=False, real_input_tokens=0, real_output_tokens=0,
        request_messages=[{"role": "user", "content": "x"}] * 3,
        response="", reasoning="", estimate_tokens=lambda messages: 10 * len(messages))
    args.update(overrides)
    return round_token_usage(**args)


def test_reported_usage_is_used_as_given_and_labelled_real():
    assert usage(has_real_usage=True, real_input_tokens=11, real_output_tokens=5,
                 response="a" * 400) == (11, 5, "real")


def test_reported_zero_is_a_real_zero_not_an_estimate():
    assert usage(has_real_usage=True, real_input_tokens=0, real_output_tokens=0,
                 response="a" * 400) == (0, 0, "real")


def test_missing_usage_is_estimated_and_never_labelled_real():
    assert usage(response="a" * 40) == (30, 10, "estimated")


def test_estimated_output_counts_reasoning_and_floors_to_whole_quarters():
    assert usage(response="abcdefg", reasoning="hijk") == (30, 2, "estimated")  # 11 chars // 4


def test_nothing_received_estimates_zero_output_but_still_estimates_input():
    assert usage() == (30, 0, "estimated")


def test_estimate_is_taken_from_the_messages_actually_sent():
    seen = []
    usage(request_messages=[{"role": "user", "content": "only"}],
          estimate_tokens=lambda messages: seen.append(list(messages)) or 1)
    assert seen == [[{"role": "user", "content": "only"}]]


def test_estimator_is_not_consulted_when_usage_was_reported():
    def explode(messages):
        raise AssertionError("must not estimate")

    assert usage(has_real_usage=True, real_input_tokens=1, real_output_tokens=2,
                 estimate_tokens=explode) == (1, 2, "real")
