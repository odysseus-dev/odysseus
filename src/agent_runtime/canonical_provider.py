"""Owned provider round for the disabled canonical engine candidate.

The pump is the sole iterator/closer, under copied invocation bindings. Its
ToolTask owner absorbs repeated consumer cancellation until nested transport
cleanup settles. llm_core retains native payloads, termination and admission.

Observability of a failed round. ToolTask deliberately retrieves and discards
the outcome of a task it had to cancel. For a provider round that hides a real
transport cleanup failure, so the provider-specific owner below tracks whether
the round's failure was delivered to its consumer through ``result()``. An
undelivered failure is never silent:

* nothing in flight: ``__aexit__`` raises ``ProviderCleanupError`` chained from
  the failure, so a clean context exit always means cleanup was acknowledged;
* anything in flight (an ``Exception``, ``CancelledError`` including a repeated
  cancellation, or ``GeneratorExit``): that exception keeps precedence and is
  left untouched. The failure is recorded synchronously on ``cleanup_error``
  and logged. No new await runs, so repeated cancellation is not shortened.

Under cancellation or ``GeneratorExit`` no terminal event can be emitted.
The synchronous receipt still reaches the holder after the task has unwound.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from typing import TYPE_CHECKING, Callable

from src import llm_core
from src.text_helpers import THINKING_END
from .canonical_errors import RunValidationError
from .provider_stream import StreamEventKind, classify_stream_chunk
from .tool_transport import TextCallFilter
from .runtime_hooks import RoundExitV1, RuntimeHook
from .tool_task import ToolTask

if TYPE_CHECKING:
    from .live_d13 import D13Provider

logger = logging.getLogger(__name__)


class ProviderCleanupError(RuntimeError):
    """An owned provider round failed and its owner never observed that failure.

    Typically a transport cleanup exception raised while the stream was closed
    early. The underlying exception is chained as ``__cause__``.
    """


@dataclass(frozen=True)
class D13Submission:
    """Fixed request bytes and the holder's private read-only send guard."""

    provider: D13Provider
    target: str
    body: bytes = field(repr=False)
    tokens: int
    input_budget: int
    register: Callable[[asyncio.Task], None] = field(repr=False)
    recheck: Callable[..., None] = field(repr=False)
    refusals: list[Exception] = field(default_factory=list, init=False, repr=False, compare=False)

    def require_current(self, *, final):
        from src.context_projection import ContextCompactionBlocked

        try:
            if final:
                tokens = self.provider.count_input(self.body)
                if (type(tokens) is not int or tokens <= 0 or tokens != self.tokens
                        or tokens > self.input_budget):
                    raise ContextCompactionBlocked("D13 final input budget evidence changed")
            self.recheck(final=final)
        except Exception as error:
            # The pump can distinguish this exact exception after client and
            # admission scopes unwind. A new cleanup error takes precedence.
            self.refusals.append(error)
            raise


CANDIDATE_ROUND_FRAMING_ERRORS = frozenset({
    "Duplicate completion event",
    "Provider error after round termination",
    "Invalid native tool batch release",
    "Provider content after round termination",
    "Provider event after round termination",
    "Malformed provider event",
})


def _public_provider_failure_message(status):
    if status is not None:
        return f'Provider request failed (HTTP {status}).'
    return 'Provider request failed.'


@dataclass
class CandidateRound:
    text: str = ''
    reasoning: str = ''
    calls: list[dict] = field(default_factory=list)
    usage: list[dict] = field(default_factory=list)
    done: bool = False
    error: str | None = None
    native_seen: bool = False
    secondary_framing_error: bool = False
    native_tools_rejected: bool = False
    actual_model: str = ''
    fallback_route: dict | None = None
    text_calls: TextCallFilter = field(default_factory=TextCallFilter)

    def observe(self, chunk: str, *, hold_answer: bool = False, round_number: int = 1,
                hide_text_calls: bool = False) -> list[str]:
        event = classify_stream_chunk(chunk)
        data = event.data or {}
        if chunk.strip() == 'data: [DONE]':
            if self.done:
                raise RunValidationError('Duplicate completion event')
            self.done = True
            if hide_text_calls and not hold_answer and (rest := self.text_calls.finish()):
                return ['data: ' + json.dumps({'delta': rest}, ensure_ascii=False) + '\n\n']
        elif event.kind is StreamEventKind.UNCONFIRMED_EOF:
            self.error = self.error or llm_core._incomplete_stream_event()
        elif event.kind in {StreamEventKind.ERROR_EVENT, StreamEventKind.ERROR_PAYLOAD}:
            payload = data
            if event.kind is StreamEventKind.ERROR_EVENT:
                try:
                    payload = json.loads(chunk.partition("data:")[2])
                except ValueError:
                    payload = None
            if not isinstance(payload, dict):
                payload = {}
            self.native_tools_rejected |= llm_core.native_tools_rejected(chunk)
            secondary_framing = bool(payload.get('secondary_framing_error'))
            self.secondary_framing_error |= secondary_framing
            status = llm_core._normalize_http_status(payload.get('status'))
            message = _public_provider_failure_message(status)
            if payload.get('error') in ('Incomplete provider stream', llm_core.TRUNCATED_PROVIDER_ROUND):
                message = payload['error']
            public = {'error': message, 'status': status}
            if isinstance(eligibility := payload.get('fallback_eligible'), bool):
                public['fallback_eligible'] = eligibility
            if secondary_framing:
                public['secondary_framing_error'] = 'Malformed provider trailer'
            error_text = 'event: error\ndata: ' + json.dumps(public) + '\n\n'
            if self.done:
                self.error = self.error or error_text
                raise RunValidationError("Provider error after round termination")
            self.error = self.error or error_text
        elif event.kind is StreamEventKind.TOOL_CALLS:
            # A second release, even after DONE, is ambiguous. No partial batch.
            if self.done or self.native_seen or not isinstance(data.get('calls'), list):
                raise RunValidationError('Invalid native tool batch release')
            self.native_seen = True
            self.calls = data['calls']
        elif event.kind is StreamEventKind.USAGE:
            self.usage.append(data)
            if isinstance(data.get('data'), dict):
                self.actual_model = data['data'].get('model') or self.actual_model
        elif event.kind is StreamEventKind.FALLBACK:
            if self.done or self.fallback_route is not None:
                raise RunValidationError('Provider event after round termination' if self.done else 'Malformed provider event')
            self.fallback_route = data
            self.actual_model = data.get('answered_by') or self.actual_model
            if 'reason' not in data:
                return [chunk]
            failures = data.get('failures') or []
            first = failures[0] if isinstance(failures, list) and failures else None
            status = llm_core._normalize_http_status(first.get('status')) if isinstance(first, dict) else None
            notice = {**data, 'reason': _public_provider_failure_message(status)}
            return ['data: ' + json.dumps(notice) + '\n\n']
        elif event.kind is StreamEventKind.PROMPT_PROGRESS:
            return [] if self.done else [chunk]
        elif event.kind is StreamEventKind.MODEL_ACTUAL:
            if self.done:
                raise RunValidationError('Provider event after round termination')
            self.actual_model = data.get('model') or self.actual_model
            return [chunk]
        elif event.kind is StreamEventKind.DELTA:
            if self.done:
                raise RunValidationError('Provider content after round termination')
            if data.get('thinking') is True:
                self.reasoning += str(data.get('delta') or '')
            elif data.get('delta') == THINKING_END:
                # The text so far was reasoning without an opening tag.
                self.reasoning, self.text, unmarked = self.reasoning + self.text, '', self.text
                # A call that the reasoning began and never closed must not hide the answer.
                held, self.text_calls = self.text_calls.finish(), TextCallFilter()
                if held and hide_text_calls and not hold_answer:
                    return ['data: ' + json.dumps({'delta': part}, ensure_ascii=False) + '\n\n'
                            for part in (held, THINKING_END)]
                if hold_answer:
                    return ['data: ' + json.dumps({'delta': unmarked, 'thinking': True}, ensure_ascii=False) + '\n\n']
            else:
                self.text += str(data.get('delta') or '')
            if isinstance(data.get('thinking'), str):
                self.reasoning += data['thinking']
            if hold_answer and 'delta' in data and data.get('thinking') is not True:
                return []
            shown = {key: data[key] for key in ('delta', 'thinking') if key in data}
            if hide_text_calls and data.get('thinking') is not True and isinstance(shown.get('delta'), str):
                shown['delta'] = self.text_calls.feed(shown['delta'])
                if not shown['delta'] and 'thinking' not in shown:
                    return []
            return ['data: ' + json.dumps(shown, ensure_ascii=False) + '\n\n']
        elif event.kind in {StreamEventKind.INVALID_JSON, StreamEventKind.MALFORMED_PAYLOAD}:
            # Do not turn invalid provider data into executable recovery text.
            raise RunValidationError('Malformed provider event')
        elif event.kind is StreamEventKind.MODEL_RESPONSE_REF:
            if self.done:
                raise RunValidationError('Provider event after round termination')
            reference = {key: data[key] for key in ("type", "response_id", "model") if key in data}
            reference["round"] = round_number
            return ["data: " + json.dumps(reference) + "\n\n"]
        return []


class OwnedProviderRound(ToolTask):
    """ToolTask whose failed outcome cannot be dropped by an early exit.

    Delivery means the failure reached the consumer as the exception raised by
    ``result()``. A cancelled wait or a wait that ends in cancellation is not
    delivery. ``ToolTask`` itself is unchanged and keeps its semantics for tool
    dispatch.
    """

    __slots__ = (
        "cleanup_error",
        "delivered_error",
        "stream_error",
        "transport_cleanup_error",
        "done_seen",
        "generation_failed",
        "exit_error",
        "exit_disposition",
        "cleanup_disposition",
        "failure_ref",
        "delivery_error",
        "round_id",
        "round_receipt",
        "_delivered",
        "_receipt_delivered",
        "_hook",
        "_closing_transport",
        "_d13_submission",
    )

    def __init__(self, dispatch, *, round_id: str | None = None, hook: RuntimeHook | None = None,
                 d13_submission=None):
        super().__init__(dispatch, on_start=d13_submission.register if d13_submission else None)
        self._d13_submission = d13_submission
        self.cleanup_error: BaseException | None = None
        self.delivered_error: BaseException | None = None
        self.stream_error: BaseException | None = None
        self.transport_cleanup_error: BaseException | None = None
        self.done_seen: bool = False
        self.generation_failed = False
        self.exit_error: BaseException | None = None
        self.exit_disposition: str = "UNKNOWN"
        self.cleanup_disposition: str = "UNKNOWN"
        self.failure_ref: str | None = None
        self.delivery_error: BaseException | None = None
        self.round_id: str | None = round_id
        self.round_receipt: RoundExitV1 | None = None
        self._delivered = False
        self._receipt_delivered = False
        self._hook = hook
        self._closing_transport = False

    async def result(self):
        task = self._task
        try:
            return await super().result()
        except BaseException as raised:
            # Identity, not type: the consumer's own cancellation can surface
            # here without being this task's outcome.
            if task.done() and not task.cancelled() and raised is task.exception():
                self._delivered = True
                self.delivered_error = raised
            raise

    async def next_progress(self, *, finish=None):
        if finish is None:
            return await super().next_progress()
        if finish.is_set():
            return None
        async with asyncio.TaskGroup() as group:
            progress = group.create_task(super().next_progress())
            stop = group.create_task(finish.wait())
            await asyncio.wait({progress, stop}, return_when=asyncio.FIRST_COMPLETED)
            if finish.is_set():
                progress.cancel()
                return None
            stop.cancel()
            return progress.result()

    async def __aenter__(self):
        try:
            return await super().__aenter__()
        except BaseException as exc:
            await self.__aexit__(type(exc), exc, exc.__traceback__)
            raise

    def _undelivered_failure(self):
        task = self._task
        if task is None or not task.done() or task.cancelled() or self._delivered:
            return None
        return task.exception()

    async def __aexit__(self, exc_type, exc, traceback):
        if self.round_receipt is not None:
            return
        self.exit_error = exc
        super_exc = None
        try:
            await self._cancel_and_join(cancel=not self._closing_transport)
        except BaseException as raised:
            # Repeated cancellation, raised only after the task fully unwound.
            super_exc = raised

        failure = self._record(self._undelivered_failure())

        if (exc is not None or self.stream_error is not None or super_exc is not None
                or self.delivered_error is not None or failure is not None or self.generation_failed):
            self.exit_disposition = "FAILED"
        else:
            self.exit_disposition = "CLEAN"

        # A pump failure after DONE can come from the transport's own
        # finalizer while advancing the iterator, before explicit aclose().
        if self.transport_cleanup_failed:
            self.cleanup_disposition = "FAILED"
            self.failure_ref = "provider_transport_cleanup_failed"
        elif failure is not None:
            self.cleanup_disposition = "FAILED"
            self.failure_ref = "provider_round_failure_unobserved"
        elif ((isinstance(self.stream_error, Exception) or self.delivered_error is not None)
              and not (self._d13_submission is not None and any(
                  self.stream_error is refusal for refusal in self._d13_submission.refusals))):
            self.cleanup_disposition = "UNKNOWN"
            self.failure_ref = "provider_transport_cleanup_unknown"
        else:
            self.cleanup_disposition = "CLEAN"
            self.failure_ref = "provider_round_failed" if self.exit_disposition == "FAILED" else None

        if self.round_id is not None:
            self.round_receipt = RoundExitV1(
                round_id=self.round_id,
                exit_disposition=self.exit_disposition,
                cleanup_disposition=self.cleanup_disposition,
                failure_ref=self.failure_ref,
            )
            self._deliver_receipt()

        if super_exc is not None:
            raise super_exc

        if failure is not None and exc_type is None:
            raise ProviderCleanupError(
                'Provider round failed without being observed by its owner '
                '(for example transport cleanup after early closure)') from failure

        if self.delivery_error is not None and exc_type is None and not self.generation_failed:
            if not isinstance(self.delivery_error, Exception):
                raise self.delivery_error
            raise ProviderCleanupError('Provider round exit reporting failed') from self.delivery_error

    @property
    def transport_cleanup_failed(self):
        return (self.transport_cleanup_error is not None
                or (self.done_seen and isinstance(self.stream_error, Exception)))

    def _deliver_receipt(self):
        if self._receipt_delivered:
            return
        self._receipt_delivered = True
        if self._hook is not None:
            try:
                self._hook.round_exited(self.round_receipt)
            except BaseException as delivery_exc:
                self.delivery_error = delivery_exc
                logger.error("Failed to synchronously deliver round exit receipt")

    def _record(self, failure):
        if failure is not None and self.cleanup_error is None:
            self.cleanup_error = failure
            logger.error('Owned provider round failure was not delivered to its consumer')
        return failure


def owned_provider_round(*, round_id: str | None = None, hook: RuntimeHook | None = None, d13_submission=None,
                         fallback_candidates=None, fallback_statuses=None, candidate_route_descriptors=None,
                         **request) -> OwnedProviderRound:
    """Start inside the owner's bindings; no global inference or run mutex."""
    if fallback_candidates and fallback_statuses is None:
        raise RunValidationError("Canonical provider fallbacks require explicit eligible statuses")
    if fallback_candidates and d13_submission is not None:
        raise RunValidationError("A sealed provider submission is bound to one candidate")

    async def pump(push):
        stream = None
        try:
            call_kwargs = {**request, "_completion": llm_core.StreamCompletion.STRICT}
            if d13_submission is not None:
                call_kwargs["_d13_submission"] = d13_submission
            else:
                call_kwargs["_strict_retry"] = llm_core.StrictProviderRetry()
            if fallback_candidates:
                primary = (request["url"], request["model"], request.get("headers") or {})
                candidates = [primary, *list(fallback_candidates)]
                messages = call_kwargs.pop("messages")
                call_kwargs.pop("url")
                call_kwargs.pop("model")
                call_kwargs.pop("headers", None)
                stream = llm_core.stream_llm_with_fallback(
                    candidates,
                    messages,
                    fallback_statuses=fallback_statuses,
                    fallback_on_empty=False,
                    candidate_route_descriptors=candidate_route_descriptors,
                    **call_kwargs,
                )
            elif d13_submission is not None:
                stream = llm_core.stream_llm(**call_kwargs)
            else:
                messages = call_kwargs.pop("messages")
                url = call_kwargs.pop("url")
                model = call_kwargs.pop("model")
                headers = call_kwargs.pop("headers", None)
                stream = llm_core._stream_candidate_with_context_recovery(
                    url,
                    model,
                    messages,
                    headers=headers,
                    kwargs=call_kwargs,
                    strict_settlement=True,
                )
            async for chunk in stream:
                if chunk.strip() == 'data: [DONE]':
                    round_handle.done_seen = True
                await push({'chunk': chunk})
        except BaseException as exc:
            round_handle.stream_error = exc
            if isinstance(exc, llm_core.ProviderTransportCleanupError):
                round_handle.transport_cleanup_error = exc
            raise
        finally:
            close = getattr(stream, 'aclose', None)
            if close is not None:
                round_handle._closing_transport = True
                try:
                    await close()
                except BaseException as cleanup_exc:
                    round_handle.transport_cleanup_error = cleanup_exc
                    if round_handle.stream_error is None:
                        raise
                finally:
                    round_handle._closing_transport = False

    round_handle = OwnedProviderRound(pump, round_id=round_id, hook=hook, d13_submission=d13_submission)
    return round_handle
