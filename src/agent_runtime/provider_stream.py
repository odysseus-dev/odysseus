"""Observations and bounded accumulators for one provider stream.

``stream_agent_loop`` consumes events that ``llm_core.stream_llm_with_fallback``
has already assembled. Native tool-call fragments are accumulated by index in
``llm_core``; the loop sees ``tool_call_delta`` as progress noise and a single
``tool_calls`` event carrying the assembled calls.

This module holds the parts of consumption that need no coordinator state:
typed classification of one event, the usage rule, the hold-back filter for
textual tool markup, and an append-only text accumulator. Authorization, tool
dispatch and SSE emission stay in the coordinator, which owns every ``yield``.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional

from src.llm_core import _normalize_usage_counts
from src.tool_parsing import strip_tool_blocks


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
        self.begin_round()

    def begin_round(self) -> None:
        self.round_input_tokens = 0
        self.round_output_tokens = 0
        self.round_reported = False

    def speed_metrics(self, elapsed: float) -> dict:
        """Prefer measured decode speed, falling back to observed tokens per second."""
        metrics = {}
        if self.gen_tps:
            metrics.update(tokens_per_second=round(self.gen_tps, 2), tps_source="backend")
        elif self.reported and elapsed > 0:
            metrics.update(tokens_per_second=round(self.output_tokens / elapsed, 2), tps_source="computed")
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


# --- textual tool markup hold-back ------------------------------------------

STREAMED_TOOL_MARKUP_START_RE = re.compile(
    r"<\s*(?:｜｜DSML｜｜|tool_call\b|invoke\b|｜tool▁call▁begin｜)",
    re.IGNORECASE,
)


def streamed_tool_markup_complete(text: str) -> bool:
    """Whether a buffered textual tool call has reached its closing tag."""
    return bool(
        re.search(
            r"</\s*(?:｜｜DSML｜｜\s*)?(?:tool_calls|invoke|tool_call)\s*>"
            r"|<｜tool▁call▁end｜>",
            str(text or ""),
            re.IGNORECASE,
        )
    )


def streamed_tool_markup_starts(text: str) -> bool:
    """Recognize complete and chunk-split textual tool-call opening tags."""

    value = str(text or "")
    if STREAMED_TOOL_MARKUP_START_RE.search(value):
        return True
    marker = value.rfind("<")
    if marker < 0:
        return False
    tail = re.sub(r"\s+", "", value[marker:]).casefold()
    return bool(tail) and any(
        prefix.startswith(tail)
        for prefix in ("<tool_call", "<invoke", "<｜tool▁call▁begin｜>")
    )


class StreamedToolMarkupBuffer:
    """Keep textual tool-call markup out of an API model's visible stream.

    Some API models (notably DeepSeek) stream DSML/XML tool calls as ordinary
    text. The whole delta that contains a tag opening is held, including any
    prose in front of the tag. Once the closing tag arrives the markup is
    stripped and the remaining prose is released; if the tag never closes the
    held text is never shown. The markup is still part of the round text the
    tool parser reads; only the live transcript is filtered.
    """

    __slots__ = ("_held",)

    def __init__(self) -> None:
        self._held = ""

    def feed(self, delta: str) -> Optional[str]:
        """Return the text to show for ``delta``, or ``None`` to show nothing now.

        ``None`` means the delta is held back, or its markup completed and left
        no visible prose.
        """
        if not (self._held or streamed_tool_markup_starts(delta)):
            return delta
        self._held += delta
        if not streamed_tool_markup_complete(self._held):
            if streamed_tool_markup_starts(self._held):
                return None
            # False alarm: a bare "<" (``x < 2``) looked like a tag prefix but
            # can no longer become a tool tag. Release it as prose.
            released, self._held = self._held, ""
            return released
        visible = strip_tool_blocks(self._held, skip_fenced=True).strip()
        self._held = ""
        return visible or None

    def reset(self) -> None:
        self._held = ""


# --- bounded text -----------------------------------------------------------

class TextAccumulator:
    """Append-only text whose total cost stays linear in its length.

    ``text += piece`` is quadratic inside ``stream_agent_loop``. CPython appends
    to a string in place only when the target is a fast local whose slot index
    fits in one byte, and the compiler assigns slots to non-argument locals in
    alphabetical order. The coordinator has more than a thousand locals, so
    ``round_response``, ``round_reasoning`` and ``full_response`` all land above
    that limit and every delta copies the whole string. At 80,000 deltas of 64
    bytes the copying alone took 49 seconds on the event loop.

    Pieces are collected in a small pending list, folded into a block every
    ``FOLD_PARTS`` pieces so the list of tiny string objects stays bounded, and
    joined only when :attr:`text` is read. Reading is cached until the next
    append, so an unchanged accumulator is free to read repeatedly.
    """

    FOLD_PARTS = 1024
    __slots__ = ("_blocks", "_pending", "_length", "_joined")

    def __init__(self, initial: str = "") -> None:
        if not isinstance(initial, str):
            raise TypeError(f"initial text must be str, not {type(initial).__name__}")
        self._blocks: list[str] = [initial] if initial else []
        self._pending: list[str] = []
        self._length = len(initial)
        self._joined: str | None = initial

    def append(self, piece: str) -> None:
        if not isinstance(piece, str):
            # Same failure the in-place ``str += piece`` it replaces would raise,
            # raised at the point of the bad delta instead of at the next read.
            raise TypeError(
                f'can only concatenate str (not "{type(piece).__name__}") to str'
            )
        if not piece:
            return
        self._pending.append(piece)
        self._length += len(piece)
        self._joined = None
        if len(self._pending) >= self.FOLD_PARTS:
            self._blocks.append("".join(self._pending))
            self._pending = []

    @property
    def text(self) -> str:
        if self._joined is None:
            if self._pending:
                self._blocks.append("".join(self._pending))
                self._pending = []
            self._joined = "".join(self._blocks)
            self._blocks = [self._joined] if self._joined else []
        return self._joined

    def __len__(self) -> int:
        return self._length

    def __repr__(self) -> str:
        return f"TextAccumulator(length={self._length})"
