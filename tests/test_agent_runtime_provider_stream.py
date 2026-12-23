"""Bounded accumulators and typed observations for a provider stream."""

import json
import random
import time

import pytest

from src.agent_runtime.provider_stream import (
    StreamEventKind,
    StreamedToolMarkupBuffer,
    TextAccumulator,
    UsageAccumulator,
    UsageObservation,
    classify_stream_chunk,
    parse_cost_usd,
    parse_usage_observation,
    streamed_tool_markup_complete,
    streamed_tool_markup_starts,
)


# --- TextAccumulator --------------------------------------------------------

def test_accumulator_starts_with_its_initial_text():
    acc = TextAccumulator("seed")

    assert acc.text == "seed"
    assert len(acc) == 4


def test_accumulator_equals_plain_concatenation_for_random_pieces():
    rng = random.Random(7)
    pieces = [
        "".join(rng.choice("ab<>é😀 \n") for _ in range(rng.randint(0, 9)))
        for _ in range(5000)
    ]
    acc = TextAccumulator("start:")
    expected = "start:"
    for index, piece in enumerate(pieces):
        acc.append(piece)
        expected += piece
        if index % 997 == 0:
            assert acc.text == expected
    assert acc.text == expected
    assert len(acc) == len(expected)


def test_reads_are_cached_until_the_next_append():
    acc = TextAccumulator()
    acc.append("a")
    acc.append("b")

    first = acc.text
    assert acc.text is first
    acc.append("c")
    assert acc.text == "abc"
    assert acc.text is acc.text


def test_empty_pieces_do_not_dirty_the_cache():
    acc = TextAccumulator("x")
    cached = acc.text
    acc.append("")

    assert acc.text is cached
    assert len(acc) == 1


@pytest.mark.parametrize("bad", [None, 3, b"x", ["x"]])
def test_non_text_pieces_fail_like_string_concatenation(bad):
    acc = TextAccumulator("ok")

    with pytest.raises(TypeError):
        acc.append(bad)
    assert acc.text == "ok"


def test_non_text_initial_value_is_rejected():
    with pytest.raises(TypeError):
        TextAccumulator(None)


def test_pending_pieces_are_folded_so_tiny_objects_stay_bounded():
    acc = TextAccumulator()
    for _ in range(TextAccumulator.FOLD_PARTS * 3 + 5):
        acc.append("x")

    assert len(acc._pending) < TextAccumulator.FOLD_PARTS
    assert acc.text == "x" * (TextAccumulator.FOLD_PARTS * 3 + 5)


def test_text_collapses_blocks_so_repeated_reads_do_not_regrow_them():
    acc = TextAccumulator()
    for _ in range(TextAccumulator.FOLD_PARTS * 2):
        acc.append("y")
    acc.text

    assert len(acc._blocks) == 1
    assert acc._pending == []


def test_total_cost_is_linear_not_quadratic():
    """Appending 4x the pieces must cost about 4x, not 16x."""

    def elapsed(count):
        acc = TextAccumulator()
        piece = "x" * 64
        started = time.perf_counter()
        for _ in range(count):
            acc.append(piece)
        assert len(acc.text) == count * 64
        return time.perf_counter() - started

    small = min(elapsed(30000) for _ in range(3))
    large = min(elapsed(120000) for _ in range(3))

    assert large / max(small, 1e-6) < 10, (small, large)


# --- event classification ---------------------------------------------------

def _data(payload):
    return f"data: {json.dumps(payload)}\n\n"


@pytest.mark.parametrize(
    "chunk, kind",
    [
        ('event: error\ndata: {"status": 503}\n\n', StreamEventKind.ERROR_EVENT),
        ("event: error\n\n", StreamEventKind.ERROR_EVENT),
        (_data({"type": "tool_call_delta", "arg_delta": "{"}), StreamEventKind.TOOL_CALL_DELTA),
        (_data({"type": "tool_calls", "calls": []}), StreamEventKind.TOOL_CALLS),
        (_data({"type": "usage", "data": {}}), StreamEventKind.USAGE),
        (_data({"type": "fallback"}), StreamEventKind.FALLBACK),
        (_data({"type": "model_actual", "model": "m"}), StreamEventKind.MODEL_ACTUAL),
        (_data({"type": "model_response_ref"}), StreamEventKind.MODEL_RESPONSE_REF),
        (_data({"type": "prompt_progress"}), StreamEventKind.PROMPT_PROGRESS),
        (_data({"delta": "x"}), StreamEventKind.DELTA),
        (_data({"delta": "x", "thinking": True}), StreamEventKind.DELTA),
        (_data({"delta": ""}), StreamEventKind.DELTA),
        (_data({"error": "oops"}), StreamEventKind.ERROR_PAYLOAD),
        (_data({"type": "weird"}), StreamEventKind.UNKNOWN_DATA),
        (_data({"error": ""}), StreamEventKind.UNKNOWN_DATA),
        ("data: {not json\n\n", StreamEventKind.INVALID_JSON),
        ("data: \n\n", StreamEventKind.INVALID_JSON),
        ("data: [1, 2]\n\n", StreamEventKind.MALFORMED_PAYLOAD),
        ("data: 5\n\n", StreamEventKind.MALFORMED_PAYLOAD),
        ("data: null\n\n", StreamEventKind.MALFORMED_PAYLOAD),
        ("event: ping\ndata: 1\n\n", StreamEventKind.OTHER_EVENT),
        ("data: [DONE]\n\n", StreamEventKind.IGNORED),
        ("\n", StreamEventKind.IGNORED),
        ("", StreamEventKind.IGNORED),
        (": comment\n\n", StreamEventKind.IGNORED),
    ],
)
def test_classification(chunk, kind):
    assert classify_stream_chunk(chunk).kind is kind


def test_typed_events_win_over_a_delta_key():
    """A typed event that also carries ``delta`` keeps its type, as the loop tested it."""
    event = classify_stream_chunk(_data({"type": "usage", "delta": "x", "data": {}}))

    assert event.kind is StreamEventKind.USAGE


def test_delta_wins_over_an_error_key():
    event = classify_stream_chunk(_data({"delta": "x", "error": "oops"}))

    assert event.kind is StreamEventKind.DELTA


@pytest.mark.parametrize("type_value", [[], {}, 3, None, True])
def test_unhashable_or_non_text_types_do_not_raise(type_value):
    event = classify_stream_chunk(_data({"type": type_value, "delta": "x"}))

    assert event.kind is StreamEventKind.DELTA


def test_data_is_the_parsed_object_and_is_shared_not_copied():
    event = classify_stream_chunk(_data({"delta": "x"}))
    event.data["round"] = 3

    assert event.data == {"delta": "x", "round": 3}


def test_only_data_kinds_carry_a_payload():
    assert classify_stream_chunk("event: ping\n\n").data is None
    assert classify_stream_chunk("data: {bad\n\n").data is None
    assert classify_stream_chunk("data: [1]\n\n").data is None
    assert classify_stream_chunk(_data({"type": "weird"})).data == {"type": "weird"}


def test_error_event_prefix_wins_even_with_a_data_prefix_inside():
    assert classify_stream_chunk(
        'event: error\ndata: {"delta": "x"}\n\n'
    ).kind is StreamEventKind.ERROR_EVENT


# --- usage ------------------------------------------------------------------

def _usage_event(**payload):
    return {"type": "usage", "data": payload}


def test_usage_observation_reads_counts_speeds_cost_and_model():
    observation = parse_usage_observation(_usage_event(
        model="m", input_tokens=5, output_tokens=4,
        gen_tps=42.5, prefill_tps=100.0, cost_usd="0.25",
    ))

    assert observation == UsageObservation(
        model="m", input_tokens=5, output_tokens=4,
        gen_tps=42.5, prefill_tps=100.0, cost_usd=0.25,
    )
    assert observation.well_formed


def test_missing_counts_default_to_zero():
    observation = parse_usage_observation(_usage_event(input_tokens=3))

    assert (observation.input_tokens, observation.output_tokens) == (3, 0)
    assert observation.well_formed


@pytest.mark.parametrize(
    "payload",
    [
        {"input_tokens": -1, "output_tokens": 1},
        {"input_tokens": 1, "output_tokens": True},
        {"input_tokens": 1, "output_tokens": 1.5},
        {"input_tokens": "1", "output_tokens": 1},
        {"input_tokens": 2**63, "output_tokens": 1},
    ],
)
def test_malformed_counts_are_rejected_but_the_model_is_kept(payload):
    observation = parse_usage_observation(_usage_event(model="reported", **payload))

    assert not observation.well_formed
    assert observation.model == "reported"


@pytest.mark.parametrize("payload", [None, [], "text", 7])
def test_a_usage_payload_that_is_not_an_object_is_malformed(payload):
    observation = parse_usage_observation({"type": "usage", "data": payload})

    assert not observation.well_formed
    assert observation.model == ""


def test_an_unreadable_cost_contributes_nothing():
    observation = parse_usage_observation(_usage_event(
        input_tokens=1, output_tokens=1, cost_usd="n/a",
    ))

    assert observation.cost_usd == 0.0
    assert observation.well_formed


def test_accumulator_sums_run_and_round_totals_and_resets_the_round():
    totals = UsageAccumulator()
    assert (totals.input_tokens, totals.reported, totals.round_reported) == (0, False, False)

    assert totals.observe(parse_usage_observation(_usage_event(
        input_tokens=4, output_tokens=2, gen_tps=10, cost_usd=0.5,
    )))
    assert totals.observe(parse_usage_observation(_usage_event(
        input_tokens=4, output_tokens=2, prefill_tps=80, cost_usd=0.25,
    )))

    assert (totals.input_tokens, totals.output_tokens) == (8, 4)
    assert (totals.round_input_tokens, totals.round_output_tokens) == (8, 4)
    assert totals.last_round_input_tokens == 4
    assert totals.cost_usd == 0.75
    assert (totals.gen_tps, totals.prefill_tps) == (10, 80)
    assert totals.reported and totals.round_reported

    totals.begin_round()

    assert (totals.round_input_tokens, totals.round_output_tokens) == (0, 0)
    assert totals.round_reported is False
    assert (totals.input_tokens, totals.output_tokens, totals.reported) == (8, 4, True)
    assert totals.last_round_input_tokens == 4


def test_accumulator_ignores_malformed_observations_entirely():
    totals = UsageAccumulator()

    assert totals.observe(parse_usage_observation(_usage_event(
        input_tokens=-1, output_tokens=1, gen_tps=99, cost_usd=5,
    ))) is False

    assert (totals.input_tokens, totals.reported, totals.gen_tps, totals.cost_usd) == (
        0, False, 0, 0.0,
    )


def test_only_truthy_speeds_replace_the_last_report():
    totals = UsageAccumulator()
    totals.observe(parse_usage_observation(_usage_event(
        input_tokens=1, output_tokens=1, gen_tps=30, prefill_tps=60,
    )))
    totals.observe(parse_usage_observation(_usage_event(
        input_tokens=1, output_tokens=1, gen_tps=0, prefill_tps=None,
    )))

    assert (totals.gen_tps, totals.prefill_tps) == (30, 60)


# --- textual tool markup ----------------------------------------------------

@pytest.mark.parametrize(
    "text, starts",
    [
        ("plain prose", False),
        ("<tool_call>", True),
        ("I will search<tool_cal", True),
        ("<invoke name=x>", True),
        ("x <", True),
        (" < 2", False),
        ("a < b and c > d", False),
        ("", False),
    ],
)
def test_markup_start_detection(text, starts):
    assert streamed_tool_markup_starts(text) is starts


def test_markup_completion_detection():
    assert not streamed_tool_markup_complete("<tool_call>{}")
    assert streamed_tool_markup_complete("<tool_call>{}</tool_call>")
    assert streamed_tool_markup_complete("<invoke name=x></invoke>")


def _feed(buffer, deltas):
    return [buffer.feed(delta) for delta in deltas]


def test_plain_prose_passes_straight_through():
    assert _feed(StreamedToolMarkupBuffer(), ["Hello ", "world"]) == ["Hello ", "world"]


def test_a_tag_is_held_until_it_closes_then_leaves_no_visible_text():
    buffer = StreamedToolMarkupBuffer()

    assert _feed(buffer, ["Hello ", "<tool_c", "all>", '{"x":1}', "</tool_call>", " bye"]) == [
        "Hello ", None, None, None, None, " bye",
    ]


def test_prose_in_the_delta_holding_a_tag_opening_waits_for_the_tag_to_close():
    buffer = StreamedToolMarkupBuffer()

    assert buffer.feed("one <tool_c") is None
    # Closing the tag releases the prose that was held with it.
    assert buffer.feed("all>x</tool_call>") == "one"
    assert buffer.feed("after") == "after"


def test_prose_held_with_a_tag_that_never_closes_is_never_released():
    buffer = StreamedToolMarkupBuffer()

    assert buffer.feed("one <tool_c") is None
    buffer.reset()
    assert buffer.feed("two") == "two"


def test_prose_around_a_closed_tag_is_released_once_the_tag_closes():
    buffer = StreamedToolMarkupBuffer()

    assert buffer.feed("before <tool_call>") is None
    assert buffer.feed("{}</tool_call> after") == "before  after"


def test_a_false_alarm_is_released_as_prose():
    buffer = StreamedToolMarkupBuffer()

    assert _feed(buffer, ["x ", "<", " 2 done"]) == ["x ", None, "< 2 done"]
    assert buffer.feed("next") == "next"


def test_reset_discards_a_held_tag():
    buffer = StreamedToolMarkupBuffer()
    buffer.feed("<tool_c")
    buffer.reset()

    assert buffer.feed("two") == "two"


# --- provider cost ----------------------------------------------------------

@pytest.mark.parametrize(
    "value, expected",
    [
        (0.25, 0.25), ("0.25", 0.25), (3, 3.0), (0, 0.0), (None, 0.0), ("", 0.0),
        (float("nan"), 0.0), (float("inf"), 0.0), (float("-inf"), 0.0),
        ("nan", 0.0), ("inf", 0.0), ("1e999", 0.0), (-5, 0.0), (-0.0001, 0.0),
        ("n/a", 0.0), ([1], 0.0), ({}, 0.0), (True, 1.0),
        # An integer too large for a float raised OverflowError.
        (10**400, 0.0), (-(10**400), 0.0), ("1" + "0" * 400, 0.0),
    ],
)
def test_cost_is_finite_and_never_negative(value, expected):
    assert parse_cost_usd(value) == expected


def test_a_non_finite_cost_does_not_poison_the_run_total():
    totals = UsageAccumulator()
    for cost in (float("nan"), float("inf"), -3, 0.5):
        totals.observe(parse_usage_observation(_usage_event(
            input_tokens=1, output_tokens=1, cost_usd=cost,
        )))

    assert totals.cost_usd == 0.5
