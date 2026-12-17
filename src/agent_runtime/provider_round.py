"""Bounded provider round processing for Odysseus Harness V2.

This module consumes an active provider stream produced by
stream_llm_with_fallback, accumulates visible round response text,
reasoning deltas, and native tool-call proposals, manages tool markup
buffering for API models, and yields normalized SSE stream events.

All coordinator decisions, including tool admission, tool execution,
fallback route adoption, and terminal error synthesis, remain owned
by the coordinator in src/agent_loop.py.
"""
from __future__ import annotations

import inspect
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterable, AsyncIterator, Callable, Optional

from src.agent_runtime.provider_error import (
    ProviderErrorAction,
    ProviderFailure,
    decide_terminal_provider_error,
    decide_workspace_read_retry,
)
from src.agent_runtime.provider_stream import (
    STREAMED_TOOL_MARKUP_START_RE,
    StreamedToolMarkupBuffer,
    StreamEventKind,
    TextAccumulator,
    UsageObservation,
    classify_stream_chunk,
    parse_usage_observation,
)

logger = logging.getLogger(__name__)

# Qwen artifact stripping and incremental visible text rules
_DOC_MODEL_ARTIFACT_RE = re.compile(
    r"(?:\|end\|)+\|?assistan(?:t)?\|?"
    r"|\|assistan(?:t)?\|"
    r"|<\|im_start\|>\s*assistant"
    r"|<\|im_end\|>",
    re.IGNORECASE,
)

_QWEN_PRIVATE_PREFIXES = (
    "thinking:",
    "thinking process:",
    "the user ",
    "user wants",
    "we need ",
    "i need ",
    "i should ",
    "i will ",
    "i'll ",
    "i am going ",
    "let me think",
    "let me analyze",
    "let me check",
    "let me review",
)


def strip_doc_model_artifacts(text: str) -> str:
    """Strip doc model artifacts from text."""
    return _DOC_MODEL_ARTIFACT_RE.sub("", text or "")


def incremental_qwen_visible_text(text: str) -> str:
    """Project a buffered tool-router stream onto safe user-facing prose.

    The pre-Heretic Qwen runtime can suppress the opening <think> token
    while still emitting private analysis followed by </think>. Hold only
    that ambiguous prefix; once the closer arrives, return the growing answer
    so Agent mode can forward it incrementally.
    """
    raw = str(text or "")
    if not raw:
        return ""
    close_matches = list(re.finditer(r"</think>", raw, re.IGNORECASE))
    if close_matches:
        return raw[close_matches[-1].end():].lstrip()
    stripped = raw.lstrip()
    lowered = stripped.lower()
    if not lowered:
        return ""
    if lowered.startswith("<think") or any(
        prefix.startswith(lowered) or lowered.startswith(prefix)
        for prefix in _QWEN_PRIVATE_PREFIXES
    ):
        return ""
    if STREAMED_TOOL_MARKUP_START_RE.search(raw):
        return ""
    return raw


@dataclass
class ProviderRoundConfig:
    """Configuration and state flags for one provider stream round."""

    round_num: int = 1
    is_api_model: bool = False
    initial_round_response: str = ""
    initial_round_reasoning: str = ""
    initial_turn_response: str = ""

    # Mode flags
    ody_qwen_finetune_model: bool = False
    qwen38_tool_router: bool = False
    compact_memory_list_turn: bool = False
    compact_document_list_turn: bool = False
    web_search_unavailable_turn: bool = False
    host_bridge_failed_turn: bool = False
    force_answer: bool = False
    private_browser_catalog_ready: bool = False

    # Timing
    round_start: float = 0.0
    round_deadline: Optional[float] = None
    total_start: float = 0.0
    agent_stream_timeout: int = 300

    # Model and endpoint identities
    actual_model: str = ""
    requested_model: str = ""
    actual_endpoint_id: Any = None
    actual_endpoint_label: str = ""
    requested_endpoint_id: Any = None
    requested_endpoint_label: str = ""
    actual_endpoint_cost_tracked: Optional[bool] = None
    round_model: Optional[str] = None


@dataclass
class ProviderRoundCallbacks:
    """Callbacks for events requiring immediate coordinator interaction."""

    # on_fallback(data: dict) -> optional awaitable
    on_fallback: Optional[Callable[[dict], Any]] = None
    # on_usage(obs: UsageObservation) -> None
    on_usage: Optional[Callable[[UsageObservation], None]] = None
    # on_compaction_check(candidate_index: Optional[int]) -> Optional[int] (context_length)
    on_compaction_check: Optional[Callable[[Optional[int]], Optional[int]]] = None
    # on_error(chunk: str, consumer: ProviderRoundConsumer) -> Optional[list[str]] (terminal events)
    on_error: Optional[Callable[[str, ProviderRoundConsumer], Any]] = None


@dataclass
class ProviderRoundResult:
    """Accumulated results and observations from one provider round."""

    round_response: str
    round_reasoning: str
    full_response: str
    native_tool_calls: list[dict]
    round_first_event_logged: bool
    round_first_token_logged: bool
    first_token_received: bool
    time_to_first_token: Optional[float]
    actual_model: str
    round_actual_model: str
    actual_endpoint_id: Any
    round_actual_endpoint_id: Any
    actual_endpoint_label: str
    round_actual_endpoint_label: str
    actual_endpoint_cost_tracked: Optional[bool]
    candidate_index: Optional[int] = None
    retry_max_tokens: Optional[int] = None
    is_terminal: bool = False
    deadline_exceeded: bool = False
    fallback_data: Optional[dict] = None
    usage_observations: list[UsageObservation] = field(default_factory=list)
    qwen_round_streamed_live: bool = False


class ProviderRoundConsumer:
    """Consumes chunks from a provider stream and manages round-level accumulation."""

    def __init__(
        self,
        stream: AsyncIterable[str],
        config: ProviderRoundConfig,
        callbacks: Optional[ProviderRoundCallbacks] = None,
    ) -> None:
        self.stream = stream
        self.config = config
        self.callbacks = callbacks or ProviderRoundCallbacks()

        # Text accumulators
        self._round_response_text = TextAccumulator(config.initial_round_response)
        self._round_reasoning_text = TextAccumulator(config.initial_round_reasoning)
        self._turn_response_text = TextAccumulator(config.initial_turn_response)

        # Markup buffering for API models
        self._markup_hold = StreamedToolMarkupBuffer()

        # State tracking
        self.native_tool_calls: list[dict] = []
        self.unconfirmed_eof = False
        self.round_first_event_logged = False
        self.round_first_token_logged = False
        self.first_token_received = False
        self.time_to_first_token: Optional[float] = None

        self.actual_model = config.actual_model
        self.round_actual_model = config.round_model if config.round_model is not None else config.actual_model
        self.actual_endpoint_id = config.actual_endpoint_id
        self.round_actual_endpoint_id = config.actual_endpoint_id
        self.actual_endpoint_label = config.actual_endpoint_label
        self.round_actual_endpoint_label = config.actual_endpoint_label
        self.actual_endpoint_cost_tracked = config.actual_endpoint_cost_tracked

        self.candidate_index: Optional[int] = None
        self.retry_max_tokens: Optional[int] = None
        self.is_terminal = False
        self.deadline_exceeded = False
        self.fallback_data: Optional[dict] = None
        self.usage_observations: list[UsageObservation] = []

        # Live streaming visibility state
        self.qwen_live_visible_text = ""
        self.qwen_round_streamed_live = False

    @property
    def round_response(self) -> str:
        return self._round_response_text.text

    @property
    def round_reasoning(self) -> str:
        return self._round_reasoning_text.text

    @property
    def full_response(self) -> str:
        return self._turn_response_text.text

    def _check_compaction(self, candidate_idx: Optional[int]) -> Optional[str]:
        if self.callbacks.on_compaction_check is not None:
            ctx_len = self.callbacks.on_compaction_check(candidate_idx)
            if ctx_len is not None:
                return f'data: {json.dumps({"type": "compacted", "context_length": ctx_len})}\n\n'
        return None

    async def stream_events(self) -> AsyncIterator[str]:
        """Iterate through provider stream chunks and yield formatted SSE events."""
        round_start = self.config.round_start or time.time()
        round_deadline = self.config.round_deadline or (
            round_start + max(self.config.agent_stream_timeout * 4, 1200)
        )

        try:
            async for chunk in self.stream:
                if not self.round_first_event_logged:
                    self.round_first_event_logged = True
                    logger.info(
                        "[agent-timing] first_event round=%s elapsed=%.3fs kind=%s",
                        self.config.round_num,
                        time.time() - round_start,
                        "error" if chunk.startswith("event: error") else "data",
                    )

                if time.time() > round_deadline:
                    logger.warning(
                        "[agent-timing] round_deadline round=%s elapsed=%.3fs deadline_s=%s",
                        self.config.round_num,
                        time.time() - round_start,
                        max(self.config.agent_stream_timeout * 4, 1200),
                    )
                    self.deadline_exceeded = True
                    break

                stream_event = classify_stream_chunk(chunk)

                if stream_event.kind is StreamEventKind.ERROR_EVENT:
                    logger.warning(
                        "[agent-timing] stream_error round=%s elapsed=%.3fs chunk=%r",
                        self.config.round_num,
                        time.time() - round_start,
                        chunk[:500],
                    )
                    if self.callbacks.on_error is not None:
                        error_res = self.callbacks.on_error(chunk, self)
                        if inspect.isawaitable(error_res):
                            error_res = await error_res
                        if error_res is not None:
                            # If list of SSE event strings returned, yield them
                            if isinstance(error_res, list):
                                for evt in error_res:
                                    yield evt
                            return
                        # If on_error handled retry and set retry_max_tokens:
                        if self.retry_max_tokens is not None:
                            break
                        if self.is_terminal:
                            return
                    else:
                        # Default standalone behavior without coordinator callback
                        yield chunk
                        self.is_terminal = True
                        return

                elif stream_event.kind is StreamEventKind.INVALID_JSON:
                    if self.config.round_num == 1:
                        yield chunk

                elif stream_event.kind is StreamEventKind.MALFORMED_PAYLOAD:
                    logger.warning(
                        "[agent] dropping non-object provider event in round %s",
                        self.config.round_num,
                    )

                elif stream_event.data is not None:
                    try:
                        data = stream_event.data
                        if self.config.host_bridge_failed_turn and "delta" in data:
                            continue

                        if stream_event.kind is StreamEventKind.TOOL_CALL_DELTA:
                            continue

                        elif stream_event.kind is StreamEventKind.TOOL_CALLS:
                            comp_evt = self._check_compaction(self.candidate_index)
                            if comp_evt:
                                yield comp_evt
                            self.native_tool_calls = data.get("calls", [])
                            logger.info(
                                "Agent round %s: received %s native tool call(s)",
                                self.config.round_num,
                                len(self.native_tool_calls),
                            )

                        elif stream_event.kind is StreamEventKind.UNCONFIRMED_EOF:
                            self.unconfirmed_eof = True

                        elif stream_event.kind is StreamEventKind.USAGE:
                            obs = parse_usage_observation(data)
                            self.actual_model = obs.model or self.actual_model
                            self.round_actual_model = obs.model or self.round_actual_model
                            self.usage_observations.append(obs)
                            if self.callbacks.on_usage is not None:
                                self.callbacks.on_usage(obs)

                        elif stream_event.kind is StreamEventKind.FALLBACK:
                            self.actual_model = data.get("answered_by") or self.actual_model
                            self.actual_endpoint_id = data.get("answered_by_endpoint_id")
                            self.actual_endpoint_label = (
                                data.get("answered_by_endpoint_label") or self.actual_endpoint_label
                            )
                            if isinstance(data.get("answered_by_endpoint_cost_tracked"), bool):
                                self.actual_endpoint_cost_tracked = data.get(
                                    "answered_by_endpoint_cost_tracked"
                                )
                            self.candidate_index = data.get("candidate_index")
                            self.fallback_data = data

                            if self.callbacks.on_fallback is not None:
                                res = self.callbacks.on_fallback(data)
                                if inspect.isawaitable(res):
                                    await res

                            comp_evt = self._check_compaction(self.candidate_index)
                            if comp_evt:
                                yield comp_evt

                            self.round_actual_model = data.get("answered_by") or self.round_actual_model
                            self.round_actual_endpoint_id = self.actual_endpoint_id
                            self.round_actual_endpoint_label = self.actual_endpoint_label
                            data["round"] = self.config.round_num
                            logger.warning(
                                "[agent] round %s fell back: %s -> %s",
                                self.config.round_num,
                                data.get("selected_model"),
                                data.get("answered_by"),
                            )
                            yield f"data: {json.dumps(data)}\n\n"

                        elif stream_event.kind is StreamEventKind.MODEL_ACTUAL:
                            comp_candidate = (
                                self.candidate_index
                                if isinstance(self.candidate_index, int)
                                else 0
                            )
                            comp_evt = self._check_compaction(comp_candidate)
                            if comp_evt:
                                yield comp_evt

                            self.actual_model = data.get("model") or self.actual_model
                            self.round_actual_model = data.get("model") or self.round_actual_model
                            data["requested_model"] = self.config.requested_model
                            data["requested_endpoint_id"] = self.config.requested_endpoint_id
                            data["requested_endpoint_label"] = self.config.requested_endpoint_label
                            data["endpoint_id"] = self.round_actual_endpoint_id
                            data["endpoint_label"] = self.round_actual_endpoint_label
                            data["round"] = self.config.round_num
                            yield f"data: {json.dumps(data)}\n\n"

                        elif stream_event.kind is StreamEventKind.MODEL_RESPONSE_REF:
                            data["round"] = self.config.round_num
                            yield f"data: {json.dumps(data)}\n\n"

                        elif stream_event.kind is StreamEventKind.DELTA:
                            comp_candidate = (
                                self.candidate_index
                                if isinstance(self.candidate_index, int)
                                else 0
                            )
                            comp_evt = self._check_compaction(comp_candidate)
                            if comp_evt:
                                yield comp_evt

                            suppress_unavailable_web = bool(
                                self.config.web_search_unavailable_turn
                                and not data.get("thinking")
                            )
                            if self.config.compact_memory_list_turn and not data.get("thinking"):
                                continue
                            if self.config.compact_document_list_turn and not data.get("thinking"):
                                continue

                            if not suppress_unavailable_web and not self.first_token_received:
                                total_start = self.config.total_start or round_start
                                self.time_to_first_token = time.time() - total_start
                                self.first_token_received = True

                            if not self.round_first_token_logged:
                                self.round_first_token_logged = True
                                total_start = self.config.total_start or round_start
                                logger.info(
                                    "[agent-timing] first_visible_token round=%s elapsed=%.3fs total_elapsed=%.3fs thinking=%s",
                                    self.config.round_num,
                                    time.time() - round_start,
                                    time.time() - total_start,
                                    bool(data.get("thinking")),
                                )

                            if data.get("thinking"):
                                self._round_reasoning_text.append(data["delta"])
                                if self.config.qwen38_tool_router:
                                    continue
                            else:
                                qwen_cleanup = (
                                    self.config.ody_qwen_finetune_model
                                    or self.config.qwen38_tool_router
                                )
                                delta_text = (
                                    strip_doc_model_artifacts(data["delta"])
                                    if qwen_cleanup
                                    else data["delta"]
                                )
                                self._round_response_text.append(delta_text)
                                data["delta"] = delta_text
                                if self.config.is_api_model:
                                    released_text = self._markup_hold.feed(delta_text)
                                    if released_text is None:
                                        continue
                                    delta_text = released_text
                                    data["delta"] = delta_text
                                self._turn_response_text.append(delta_text)

                            if not suppress_unavailable_web:
                                qwen_buffered = bool(
                                    self.config.ody_qwen_finetune_model
                                    or self.config.qwen38_tool_router
                                )
                                if data.get("thinking") or not qwen_buffered:
                                    data["round"] = self.config.round_num
                                    yield f"data: {json.dumps(data)}\n\n"
                                elif (
                                    self.config.force_answer
                                    and self.config.private_browser_catalog_ready
                                ):
                                    self.qwen_round_streamed_live = True
                                    data["round"] = self.config.round_num
                                    yield f"data: {json.dumps(data)}\n\n"
                                else:
                                    current_round_resp = self._round_response_text.text
                                    next_visible = incremental_qwen_visible_text(current_round_resp)
                                    if (
                                        next_visible
                                        and next_visible.startswith(self.qwen_live_visible_text)
                                    ):
                                        live_delta = next_visible[len(self.qwen_live_visible_text):]
                                        if live_delta:
                                            self.qwen_live_visible_text = next_visible
                                            self.qwen_round_streamed_live = True
                                            live_data = dict(data)
                                            live_data["delta"] = live_delta
                                            live_data["round"] = self.config.round_num
                                            yield f"data: {json.dumps(live_data)}\n\n"

                        elif stream_event.kind is StreamEventKind.ERROR_PAYLOAD:
                            err_msg = data.get("error", "unknown")
                            logger.error(
                                "Agent round %s: stream error: %s",
                                self.config.round_num,
                                err_msg,
                            )
                            yield f'data: {json.dumps({"delta": chr(10) + chr(10) + "*[Stream error: " + str(err_msg) + "]*"})}\n\n'

                    except json.JSONDecodeError:
                        if self.config.round_num == 1:
                            yield chunk

                elif stream_event.kind is StreamEventKind.OTHER_EVENT:
                    yield chunk

        finally:
            if hasattr(self.stream, "aclose"):
                try:
                    await self.stream.aclose()
                except Exception:
                    pass
    def get_result(self) -> ProviderRoundResult:
        """Return the immutable summary of accumulated round state."""
        return ProviderRoundResult(
            round_response=self.round_response,
            round_reasoning=self.round_reasoning,
            full_response=self.full_response,
            native_tool_calls=list(self.native_tool_calls),
            round_first_event_logged=self.round_first_event_logged,
            round_first_token_logged=self.round_first_token_logged,
            first_token_received=self.first_token_received,
            time_to_first_token=self.time_to_first_token,
            actual_model=self.actual_model,
            round_actual_model=self.round_actual_model,
            actual_endpoint_id=self.actual_endpoint_id,
            round_actual_endpoint_id=self.round_actual_endpoint_id,
            actual_endpoint_label=self.actual_endpoint_label,
            round_actual_endpoint_label=self.round_actual_endpoint_label,
            actual_endpoint_cost_tracked=self.actual_endpoint_cost_tracked,
            candidate_index=self.candidate_index,
            retry_max_tokens=self.retry_max_tokens,
            is_terminal=self.is_terminal,
            deadline_exceeded=self.deadline_exceeded,
            fallback_data=self.fallback_data,
            usage_observations=list(self.usage_observations),
            qwen_round_streamed_live=self.qwen_round_streamed_live,
        )
