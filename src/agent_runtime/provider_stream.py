"""Observations of one provider stream.

``stream_agent_loop`` consumes events that ``llm_core.stream_llm_with_fallback``
has already assembled. Native tool-call fragments are accumulated by index in
``llm_core``; the loop sees ``tool_call_delta`` as progress noise and a single
``tool_calls`` event carrying the assembled calls.

This module holds the parts of consumption that need no coordinator state:
typed classification of one event and the usage rule. Authorization, tool
dispatch and SSE emission stay in the coordinator, which owns every ``yield``.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional

from src.llm_core import _normalize_usage_counts


# --- event classification ---------------------------------------------------

class StreamEventKind(Enum):
    """What one provider chunk is, decided in the order the loop has always tested."""

    ERROR_EVENT = "error_event"            # ``event: error``: terminal failure handling
    TOOL_CALL_DELTA = "tool_call_delta"    # progress only; never forwarded or accumulated
    TOOL_CALLS = "tool_calls"              # assembled calls; replaces any earlier set
    UNCONFIRMED_EOF = "provider_unconfirmed_eof"
    USAGE = "usage"
    FALLBACK = "fallback"                  # another candidate answered
    MODEL_ACTUAL = "model_actual"
    MODEL_RESPONSE_REF = "model_response_ref"
    PROMPT_PROGRESS = "prompt_progress"    # the server is still reading the prompt
    DELTA = "delta"                        # visible text, or reasoning when thinking is set
    ERROR_PAYLOAD = "error_payload"        # ``data:`` object carrying an error, no event line
    UNKNOWN_DATA = "unknown_data"          # a ``data:`` object of no known kind; dropped
    INVALID_JSON = "invalid_json"          # a ``data:`` line that is not JSON
    MALFORMED_PAYLOAD = "malformed_payload"  # valid JSON that is not an object; dropped
    OTHER_EVENT = "other_event"            # any other ``event:`` line; forwarded verbatim
    IGNORED = "ignored"                    # ``[DONE]``, blank lines, anything else


@dataclass(frozen=True)
class StreamEvent:
    """A classified chunk. ``data`` is the parsed object for ``data:`` kinds.

    The mapping is the one the loop mutates in place before re-serializing a
    forwarded event, so it is deliberately not copied.
    """

    kind: StreamEventKind
    data: Optional[dict] = None


_TYPED_KINDS = {
    "tool_call_delta": StreamEventKind.TOOL_CALL_DELTA,
    "tool_calls": StreamEventKind.TOOL_CALLS,
    "usage": StreamEventKind.USAGE,
    "provider_unconfirmed_eof": StreamEventKind.UNCONFIRMED_EOF,
    "fallback": StreamEventKind.FALLBACK,
    "model_actual": StreamEventKind.MODEL_ACTUAL,
    "model_response_ref": StreamEventKind.MODEL_RESPONSE_REF,
    "prompt_progress": StreamEventKind.PROMPT_PROGRESS,
}


def classify_stream_chunk(chunk: str) -> StreamEvent:
    """Classify one chunk from the provider stream. Never raises on bad input."""
    if chunk.startswith("event: error"):
        return StreamEvent(StreamEventKind.ERROR_EVENT)
    if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
        try:
            data = json.loads(chunk[6:])
        except json.JSONDecodeError:
            return StreamEvent(StreamEventKind.INVALID_JSON)
        if not isinstance(data, dict):
            return StreamEvent(StreamEventKind.MALFORMED_PAYLOAD)
        kind = data.get("type")
        typed = _TYPED_KINDS.get(kind) if isinstance(kind, str) else None
        if typed is not None:
            return StreamEvent(typed, data)
        if "delta" in data:
            return StreamEvent(StreamEventKind.DELTA, data)
        if data.get("error"):
            return StreamEvent(StreamEventKind.ERROR_PAYLOAD, data)
        return StreamEvent(StreamEventKind.UNKNOWN_DATA, data)
    if chunk.startswith("event: "):
        return StreamEvent(StreamEventKind.OTHER_EVENT)
    return StreamEvent(StreamEventKind.IGNORED)


# --- usage ------------------------------------------------------------------

@dataclass(frozen=True)
class UsageObservation:
    """One ``usage`` event. Counts are ``None`` when the provider's were malformed.

    A reported model is kept even when the counts are rejected, because the
    loop has always recorded the answering model before validating counts.
    Speeds are passed through as reported; the loop only keeps truthy values.
    """

    model: str
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    gen_tps: Any = None
    prefill_tps: Any = None
    cost_usd: float = 0.0

    @property
    def well_formed(self) -> bool:
        return self.input_tokens is not None and self.output_tokens is not None


def parse_cost_usd(value: Any) -> float:
    """A provider-reported cost, or ``0.0`` when it cannot be trusted as spend.

    Non-numeric, non-finite and negative values contribute nothing. An infinite
    total serializes as the non-standard JSON token ``Infinity``, and a NaN
    would poison every later round's total.
    """
    try:
        cost = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: an integer too large to convert to a float.
        return 0.0
    return cost if math.isfinite(cost) and cost >= 0.0 else 0.0


def parse_usage_observation(event: Mapping[str, Any]) -> UsageObservation:
    """Read a ``usage`` event. A payload that is not an object yields malformed counts."""
    payload = event.get("data", {})
    if not isinstance(payload, Mapping):
        return UsageObservation(model="", input_tokens=None, output_tokens=None)
    counts = _normalize_usage_counts(
        payload.get("input_tokens", 0), payload.get("output_tokens", 0),
    )
    return UsageObservation(
        model=payload.get("model") or "",
        input_tokens=counts["input_tokens"] if counts else None,
        output_tokens=counts["output_tokens"] if counts else None,
        gen_tps=payload.get("gen_tps"),
        prefill_tps=payload.get("prefill_tps"),
        cost_usd=parse_cost_usd(payload.get("cost_usd")),
    )


def _positive_speed(value) -> bool:
    try:
        return type(value) in (float, int) and value > 0 and math.isfinite(value)
    except OverflowError:
        return False


class UsageAccumulator:
    """Real provider usage for the run and for the round in progress.

    Every well-formed observation is added, so a provider that reports usage
    twice in one round is counted twice. Run totals feed the final metrics;
    round totals feed the per-round usage bucket and restart with
    :meth:`begin_round`.
    """

    __slots__ = (
        "input_tokens", "output_tokens", "reported", "last_round_input_tokens",
        "gen_tps", "prefill_tps", "cost_usd",
        "gen_elapsed", "_round_last_delta",
        "round_input_tokens", "round_output_tokens", "round_reported",
    )

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.reported = False
        self.last_round_input_tokens = 0
        self.gen_tps = 0
        self.prefill_tps = 0
        self.cost_usd = 0.0
        self.gen_elapsed = 0.0
        self._round_last_delta = None
        self.begin_round()

    def begin_round(self) -> None:
        self.round_input_tokens = 0
        self.round_output_tokens = 0
        self.round_reported = False
        self._round_last_delta = None

    def note_delta(self, now: float, started_at: Optional[float] = None) -> None:
        """Accumulate generation-only time between streamed deltas inside one round.

        Tool calls arrive here in one piece when they are complete. ``started_at``
        is when the provider began streaming them, and opens a round that has
        streamed nothing else.
        """
        if self._round_last_delta is None:
            self._round_last_delta = started_at
        if self._round_last_delta is not None and now >= self._round_last_delta:
            self.gen_elapsed += now - self._round_last_delta
        self._round_last_delta = now

    def speed_metrics(self, elapsed: float) -> dict:
        """The answer time and its speed: backend decode, generation-only, else wall tok/s."""
        metrics = {"response_time": round(elapsed, 2)}
        wall_tps = round(self.output_tokens / elapsed, 2) if self.reported and elapsed > 0 else 0
        if self.gen_tps:
            metrics.update(tokens_per_second=round(self.gen_tps, 2), tps_source="backend")
            if wall_tps > 0:
                metrics["wall_tokens_per_second"] = wall_tps
        elif self.reported and self.gen_elapsed > 0.05 and self.output_tokens > 0:
            metrics.update(
                tokens_per_second=round(self.output_tokens / self.gen_elapsed, 2),
                tps_source="generation",
                wall_tokens_per_second=wall_tps,
                generation_time=round(self.gen_elapsed, 3),
            )
        elif self.reported and elapsed > 0:
            metrics.update(tokens_per_second=wall_tps, tps_source="computed")
        if self.prefill_tps:
            metrics["prefill_tps"] = round(self.prefill_tps, 2)
        return metrics

    def observe(self, observation: UsageObservation) -> bool:
        """Fold in an observation. Returns ``False`` when its counts were malformed."""
        if not observation.well_formed:
            return False
        self.input_tokens += observation.input_tokens
        self.output_tokens += observation.output_tokens
        self.round_input_tokens += observation.input_tokens
        self.round_output_tokens += observation.output_tokens
        self.last_round_input_tokens = observation.input_tokens
        self.reported = True
        self.round_reported = True
        # Backend-reported decode speed excludes prefill and network, so it is
        # preferred over tokens per wall-clock second. The last report wins.
        if _positive_speed(observation.gen_tps):
            self.gen_tps = observation.gen_tps
        if _positive_speed(observation.prefill_tps):
            self.prefill_tps = observation.prefill_tps
        self.cost_usd += observation.cost_usd
        return True
