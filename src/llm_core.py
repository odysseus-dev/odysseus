# src/llm_core.py
import httpx
import asyncio
import copy
import time
import json
import logging
import hashlib
import threading
import re
import os
import math
import ipaddress
from collections import deque
from enum import Enum
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from fastapi import HTTPException
from typing import Optional, Dict, List, Tuple
from src.ajax_model import hide_bare_model
from src.model_context import get_context_length, get_context_length_known, DEFAULT_CONTEXT, is_local_endpoint
from src.model_profiles import is_odysseus_merged_tools_model
from src.prompt_security import untrusted_context_message
from src.text_helpers import THINKING_END
from src import model_customization
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _is_managed_stream_endpoint(url: str) -> bool:
    """Whether a stream is served by a host we control closely enough to watchdog.

    Endpoint records can be marked ``api`` for routing/auth purposes even when
    the URL points at our private GPU service.  Those services must still get
    the bounded first-event watchdog; otherwise an accepted HTTP request can
    hang for the full stream timeout.  Public provider URLs retain their
    historical behavior.
    """
    if is_local_endpoint(url):
        return True
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
        address = ipaddress.ip_address(host)
        return address.is_private or address in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False

_LOCAL_MODEL_LOCKS: Dict[str, "_CrossLoopLock"] = {}
_LOCAL_MODEL_WAITING_FOREGROUND: Dict[str, int] = {}
_LOCAL_MODEL_WAITERS: Dict[str, int] = {}
_LOCAL_MODEL_BACKGROUND_QUEUE: dict[str, deque] = {}
_LOCAL_MODEL_WAITER_RECORDS: Dict[str, list] = {}
_LOCAL_MODEL_CURRENT: Dict[str, Dict[str, object]] = {}


def _normalize_usage_counts(input_value=0, output_value=0):
    """Return safe integer token counts, or ``None`` for malformed usage."""

    def _count(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, int):
            count = value
        else:
            if not math.isfinite(value) or not value.is_integer():
                return None
            count = int(value)
        if count < 0 or count > (2**63 - 1):
            return None
        return count

    input_tokens = _count(input_value)
    output_tokens = _count(output_value)
    if input_tokens is None or output_tokens is None:
        return None
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _normalize_http_status(value) -> Optional[int]:
    """Accept only genuine three-digit integral HTTP status values."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        status = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        status = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"\d{3}", text):
            return None
        status = int(text)
    else:
        return None
    return status if 100 <= status <= 599 else None


def _local_model_gate_enabled() -> bool:
    return os.getenv("ODYSSEUS_LOCAL_MODEL_GATE", "true").lower() not in {"0", "false", "no", "off"}


def _local_model_gate_key(target_url: str) -> str:
    """Identify one independently schedulable local inference endpoint."""
    parsed = urlparse(str(target_url or ""))
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in {"localhost", "::1", "::ffff:127.0.0.1"}:
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme.lower()}://{host}:{port}"


def _gate_workload(workload: Optional[str]) -> str:
    return "background" if str(workload or "").lower() == "background" else "foreground"


def _loop_eligible(loop: asyncio.AbstractEventLoop) -> bool:
    """True when ``loop`` is live and not currently stopping."""
    return not loop.is_closed() and loop.is_running() and not getattr(loop, "_stopping", False)


def _resolve_waiter(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


class _LockWaiter:
    __slots__ = ("loop", "future", "notified")

    def __init__(self, loop: asyncio.AbstractEventLoop, future: asyncio.Future):
        self.loop = loop
        self.future = future
        self.notified = False


class _CrossLoopLock:
    """FIFO lock usable from tasks on different event loops (asyncio.Lock API subset).

    The local model gate serializes one generation pipe for the whole process,
    and B5-L-S runs provider rounds on caller-loop workers as well as on the
    ASGI loop. Cross-loop notification never transfers ownership: release()
    clears _locked and wakes the next eligible waiter, and the waiter acquires
    _locked atomically under _mutex when it resumes on its own loop.
    """

    def __init__(self):
        self._mutex = threading.Lock()
        self._locked = False
        self._waiters: deque = deque()
        self._retired = False

    def locked(self) -> bool:
        with self._mutex:
            return self._locked

    def _evict_ineligible_locked(self) -> None:
        """Drop waiters whose loops are closed, stopped, or stopping.

        Stopped-but-unclosed loops still receive a wakeup callback so a loop
        that later resumes re-enters acquire() cleanly without blocking live work.
        """
        if not self._waiters:
            return
        kept = deque()
        for entry in self._waiters:
            if _loop_eligible(entry.loop):
                kept.append(entry)
                continue
            if not entry.loop.is_closed() and not entry.notified:
                entry.notified = True
                try:
                    entry.loop.call_soon_threadsafe(_resolve_waiter, entry.future)
                except RuntimeError:
                    pass
        self._waiters = kept

    def _can_acquire_locked(self, entry: Optional[_LockWaiter]) -> bool:
        if self._locked:
            return False
        if not self._waiters:
            return True
        return entry is not None and self._waiters[0] is entry

    def _wake_next_locked(self) -> None:
        if self._locked:
            return
        self._evict_ineligible_locked()
        while self._waiters:
            head = self._waiters[0]
            if not head.notified:
                try:
                    head.loop.call_soon_threadsafe(_resolve_waiter, head.future)
                except RuntimeError:
                    self._waiters.popleft()
                    continue
                head.notified = True
            break

    def retire_if_idle(self) -> bool:
        """Permanently invalidate this registry incarnation before unlinking it."""
        with self._mutex:
            if self._locked:
                return False
            self._retired = True
            self._evict_ineligible_locked()
            return True

    async def acquire(self) -> bool:
        loop = asyncio.get_running_loop()
        entry: Optional[_LockWaiter] = None
        try:
            while True:
                with self._mutex:
                    if self._retired:
                        if entry in self._waiters:
                            self._waiters.remove(entry)
                        return False
                    self._evict_ineligible_locked()
                    if self._can_acquire_locked(entry):
                        if entry is not None and self._waiters and self._waiters[0] is entry:
                            self._waiters.popleft()
                        self._locked = True
                        return True
                    future = loop.create_future()
                    if entry is None:
                        entry = _LockWaiter(loop, future)
                        self._waiters.append(entry)
                    else:
                        entry.future = future
                        entry.notified = False
                        if entry not in self._waiters:
                            self._waiters.append(entry)
                    if not self._locked:
                        self._wake_next_locked()
                # A notified head's loop may stop before the task resumes.
                # Each live waiter rechecks without relying on a remote timer.
                try:
                    async with asyncio.timeout(0.02):
                        await future
                except TimeoutError:
                    continue
        except BaseException:
            if entry is not None:
                if not loop.is_closed():
                    try:
                        entry.future.cancel()
                    except RuntimeError:
                        pass
                with self._mutex:
                    try:
                        self._waiters.remove(entry)
                    except ValueError:
                        pass
                    if not self._locked:
                        self._wake_next_locked()
            raise

    def release(self) -> None:
        with self._mutex:
            if not self._locked:
                raise RuntimeError("Lock is not acquired")
            self._locked = False
            self._wake_next_locked()


class _CrossLoopEvent:
    """One-shot event set from any thread and awaited on its creator's loop."""

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._future = self._loop.create_future()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def set(self) -> None:
        def mark():
            if not self._future.done():
                self._future.set_result(True)
        if threading.get_ident() == getattr(self._loop, "_thread_id", None):
            mark()
            return
        try:
            self._loop.call_soon_threadsafe(mark)
        except RuntimeError:
            pass  # the waiter's loop is gone

    async def wait(self) -> bool:
        return await asyncio.shield(self._future)


class _GateWaiter:
    __slots__ = ("loop", "kind", "background_turn", "counted")

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        kind: str,
        background_turn: Optional[_CrossLoopEvent] = None,
    ):
        self.loop = loop
        self.kind = kind
        self.background_turn = background_turn
        self.counted = True


_LOCAL_MODEL_STATE_LOCK = threading.Lock()


def _cancel_scoped_background_task(gate_key: str, task: asyncio.Task, scope: object) -> None:
    """Cancel ``task`` on its own loop only if ``scope`` still owns ``gate_key``."""
    with _LOCAL_MODEL_STATE_LOCK:
        current = _LOCAL_MODEL_CURRENT.get(gate_key)
        still_active = (
            current is not None
            and current.get("scope") is scope
            and current.get("task") is task
            and current.get("workload") == "background"
        )
    if still_active and not task.done() and not task.cancelling():
        task.cancel()


def _remove_waiter_locked(gate_key: str, waiter: _GateWaiter) -> None:
    """Decrement waiter accounting once for ``waiter`` and advance background queue if head."""
    if not waiter.counted:
        return
    waiter.counted = False
    records = _LOCAL_MODEL_WAITER_RECORDS.get(gate_key)
    if records is not None:
        try:
            records.remove(waiter)
        except ValueError:
            pass
        if not records:
            del _LOCAL_MODEL_WAITER_RECORDS[gate_key]
    remaining = _LOCAL_MODEL_WAITERS.get(gate_key, 0) - 1
    if remaining > 0:
        _LOCAL_MODEL_WAITERS[gate_key] = remaining
    else:
        _LOCAL_MODEL_WAITERS.pop(gate_key, None)
    if waiter.kind == "foreground":
        fg_remaining = _LOCAL_MODEL_WAITING_FOREGROUND.get(gate_key, 0) - 1
        if fg_remaining > 0:
            _LOCAL_MODEL_WAITING_FOREGROUND[gate_key] = fg_remaining
        else:
            _LOCAL_MODEL_WAITING_FOREGROUND.pop(gate_key, None)
    elif waiter.background_turn is not None:
        background_queue = _LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key)
        if background_queue is not None:
            try:
                was_head = background_queue[0] is waiter.background_turn
                background_queue.remove(waiter.background_turn)
            except (IndexError, ValueError):
                was_head = False
            if not background_queue:
                _LOCAL_MODEL_BACKGROUND_QUEUE.pop(gate_key, None)
            elif was_head:
                _advance_background_queue_locked(gate_key)


def _prune_abandoned_waiters_locked(gate_key: str) -> None:
    """Evict queued waiters whose event loops stopped or closed.

    Only queued waiters are evicted; active ownership in _LOCAL_MODEL_CURRENT is
    never revoked here. Stopped-but-unclosed background waiters are still
    signalled so a later loop resumption wakes and re-registers cleanly.
    """
    records = _LOCAL_MODEL_WAITER_RECORDS.get(gate_key)
    if not records:
        return
    abandoned = [w for w in list(records) if not _loop_eligible(w.loop)]
    for waiter in abandoned:
        if waiter.background_turn is not None and not waiter.loop.is_closed():
            waiter.background_turn.set()
        _remove_waiter_locked(gate_key, waiter)


def _advance_background_queue_locked(gate_key: str) -> None:
    """Ensure the head of ``_LOCAL_MODEL_BACKGROUND_QUEUE[gate_key]`` is live and signalled."""
    background_queue = _LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key)
    if not background_queue:
        return
    while background_queue and not _loop_eligible(background_queue[0].loop):
        stale = background_queue.popleft()
        if not stale.loop.is_closed():
            stale.set()
    if not background_queue:
        _LOCAL_MODEL_BACKGROUND_QUEUE.pop(gate_key, None)
    else:
        background_queue[0].set()


def _retire_local_model_lock(key: str, lock: _CrossLoopLock) -> None:
    if key not in _LOCAL_MODEL_WAITERS and _LOCAL_MODEL_LOCKS.get(key) is lock and lock.retire_if_idle():
        del _LOCAL_MODEL_LOCKS[key]


def _register_local_model_waiter(gate_key: str, kind: str) -> tuple[_CrossLoopLock, _GateWaiter]:
    from src.interactive_gate import has_foreground_activity

    capacity = LLMConfig.LOCAL_MODEL_QUEUE_LIMIT
    loop = asyncio.get_running_loop()
    background_turn = None
    # Gate state is shared by every event loop in the process (ASGI loop and
    # B5-L-S caller-loop workers); mutate and inspect it only under the state lock.
    with _LOCAL_MODEL_STATE_LOCK:
        _prune_abandoned_waiters_locked(gate_key)
        waiting = _LOCAL_MODEL_WAITERS.get(gate_key, 0)
        if waiting >= capacity:
            raise _LocalModelAdmissionError(503, "Local model queue is full")
        background_queue = _LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key)
        if kind == "background":
            # Keep one waiting place available to foreground inference. With a
            # one-place queue background work can still enter a free origin.
            if capacity == 1:
                lock = _LOCAL_MODEL_LOCKS.get(gate_key)
                if (lock is not None and lock.locked()) or has_foreground_activity():
                    raise _LocalModelAdmissionError(503, "Local model queue is full")
            elif background_queue is not None and len(background_queue) >= capacity - 1:
                raise _LocalModelAdmissionError(503, "Local model queue is full")
            background_turn = _CrossLoopEvent()
            if background_queue is None:
                background_queue = deque()
                _LOCAL_MODEL_BACKGROUND_QUEUE[gate_key] = background_queue
                background_turn.set()
            background_queue.append(background_turn)

        gate_lock = _LOCAL_MODEL_LOCKS.get(gate_key)
        if gate_lock is None:
            gate_lock = _LOCAL_MODEL_LOCKS[gate_key] = _CrossLoopLock()
        waiter_record = _GateWaiter(loop, kind, background_turn)
        _LOCAL_MODEL_WAITER_RECORDS.setdefault(gate_key, []).append(waiter_record)
        _LOCAL_MODEL_WAITERS[gate_key] = waiting + 1
        if kind == "foreground":
            _LOCAL_MODEL_WAITING_FOREGROUND[gate_key] = _LOCAL_MODEL_WAITING_FOREGROUND.get(gate_key, 0) + 1
        return gate_lock, waiter_record


@asynccontextmanager
async def _local_model_slot(target_url: str, model: str, workload: Optional[str] = None):
    """Serialize local model traffic, with foreground chat taking priority.

    Most local servers expose one GPU/CPU generation pipe even when their HTTP
    API accepts multiple requests. Letting scheduled email/tasks and foreground
    chat hit that pipe together creates the user-visible "streams crossed" and
    "prompt waited behind a task" failure mode. Cloud providers are left alone.
    """
    if not _local_model_gate_enabled() or not is_local_endpoint(target_url):
        yield
        return

    gate_key = _local_model_gate_key(target_url)
    kind = _gate_workload(workload)
    from src.interactive_gate import has_foreground_activity

    scope = object()
    current = {
        "task": asyncio.current_task(),
        "scope": scope,
        "workload": kind,
        "url": target_url,
        "model": model,
    }
    try:
        async with asyncio.timeout(LLMConfig.STREAM_TIMEOUT):
            while True:
                gate_lock, waiter_record = _register_local_model_waiter(gate_key, kind)
                admitted = False
                try:
                    if kind == "foreground":
                        with _LOCAL_MODEL_STATE_LOCK:
                            active = _LOCAL_MODEL_CURRENT.get(gate_key)
                        if active is not None and active["workload"] == "background":
                            bg_task, bg_scope = active["task"], active["scope"]
                            logger.info("[model-gate] cancelling background generation for model=%s", model)
                            try:
                                bg_task.get_loop().call_soon_threadsafe(
                                    _cancel_scoped_background_task, gate_key, bg_task, bg_scope,
                                )
                            except RuntimeError:
                                pass
                    else:
                        while True:
                            try:
                                async with asyncio.timeout(0.25):
                                    await waiter_record.background_turn.wait()
                            except TimeoutError:
                                with _LOCAL_MODEL_STATE_LOCK:
                                    _prune_abandoned_waiters_locked(gate_key)
                                continue
                            break

                    while True:
                        with _LOCAL_MODEL_STATE_LOCK:
                            _prune_abandoned_waiters_locked(gate_key)
                            if not waiter_record.counted:
                                break
                            foreground_waiting = _LOCAL_MODEL_WAITING_FOREGROUND.get(gate_key, 0)
                        if kind == "background":
                            if foreground_waiting or has_foreground_activity():
                                await asyncio.sleep(0.25)
                                continue
                        if not await gate_lock.acquire():
                            break
                        try:
                            with _LOCAL_MODEL_STATE_LOCK:
                                _prune_abandoned_waiters_locked(gate_key)
                                foreground_waiting = _LOCAL_MODEL_WAITING_FOREGROUND.get(gate_key, 0)
                                if waiter_record.counted and (kind == "foreground" or not (
                                        foreground_waiting or has_foreground_activity())):
                                    current["started"] = time.time()
                                    _remove_waiter_locked(gate_key, waiter_record)
                                    _LOCAL_MODEL_CURRENT[gate_key] = current
                                    admitted = True
                        finally:
                            if not admitted:
                                gate_lock.release()
                        if admitted:
                            break
                finally:
                    if not admitted:
                        with _LOCAL_MODEL_STATE_LOCK:
                            _remove_waiter_locked(gate_key, waiter_record)
                            _prune_abandoned_waiters_locked(gate_key)
                            _retire_local_model_lock(gate_key, gate_lock)
                if admitted:
                    break
                # Eviction invalidates this admission, including queue accounting.
                # Rejoin the current incarnation within the original deadline.
    except TimeoutError as error:
        raise _LocalModelAdmissionError(503, "Local model admission timed out") from error

    try:
        yield
    finally:
        with _LOCAL_MODEL_STATE_LOCK:
            current = _LOCAL_MODEL_CURRENT.get(gate_key)
            if current is not None and current.get("scope") is scope:
                _LOCAL_MODEL_CURRENT.pop(gate_key, None)
            gate_lock.release()
            _prune_abandoned_waiters_locked(gate_key)
            _advance_background_queue_locked(gate_key)
            _retire_local_model_lock(gate_key, gate_lock)


class LLMConfig:
    """Configuration constants for LLM operations."""
    DEFAULT_TIMEOUT = 30
    DEFAULT_TEMPERATURE = 1.0
    DEFAULT_MAX_TOKENS = 32768
    MAX_RETRIES = 3
    RETRY_DELAY = 0.5
    STREAM_TIMEOUT = 300
    LOCAL_MODEL_QUEUE_LIMIT = 32
    # TCP+TLS connect budget for a SINGLE attempt. The old hard-coded 3.0s
    # assumed LAN/Tailscale peers ('SYN in <100ms'); it is too tight for public
    # cloud endpoints (offshore APIs take ~0.5-1.5s cold, with jitter), so a
    # brief blip on the first connect of an idle chat surfaced as a 503 on the
    # streaming path (which, unlike llm_call, does not retry the connect). A
    # genuinely dead upstream stays bounded by the dead-host cooldown. Override
    # with env LLM_CONNECT_TIMEOUT (seconds).
    CONNECT_TIMEOUT = float(os.getenv('LLM_CONNECT_TIMEOUT', '10') or '10')


class _FallbackIneligibleHTTPException(HTTPException):
    """HTTP-shaped provider failure that must never advance a route chain."""

    fallback_eligible = False


class _LocalModelAdmissionError(_FallbackIneligibleHTTPException):
    """Local resource backpressure before the upstream request starts."""


def _call_timeout(read_timeout) -> httpx.Timeout:
    """Per-request timeout for non-streaming LLM calls (connect from config)."""
    return httpx.Timeout(connect=LLMConfig.CONNECT_TIMEOUT, read=float(read_timeout), write=10.0, pool=5.0)


def _stream_timeout(read_timeout) -> httpx.Timeout:
    """Per-request timeout for streaming LLM calls (connect from config)."""
    return httpx.Timeout(connect=LLMConfig.CONNECT_TIMEOUT, read=float(read_timeout), write=30.0, pool=5.0)


# Reading speed allowed for a server that does not report progress. A small model
# on a laptop CPU reads an 11,000-token agent prompt at about 230 tokens a second,
# and larger models are several times slower.
_SLOW_PROMPT_TOKENS_PER_SECOND = 50


def _first_token_timeout(url: str, stream_timeout: int, prompt_tokens: int = 0) -> float:
    """Return a bounded first-event budget for local streaming endpoints.

    A provider can accept a request with HTTP 200 and then never emit an SSE
    event.  The normal read timeout is intentionally generous for slow tokens,
    but that makes this particular failure look like a hung agent.  Keep the
    watchdog local-only and configurable so hosted providers retain their
    existing behavior.

    Reading a long prompt is silent too, so the budget grows with its size.
    Cancelling a server that is still reading loses the work and never helps.
    """
    raw = os.getenv("ODYSSEUS_FIRST_TOKEN_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        return max(0.0, min(value, float(stream_timeout)))
    if _is_managed_stream_endpoint(url):
        return min(60.0 + prompt_tokens / _SLOW_PROMPT_TOKENS_PER_SECOND, float(stream_timeout))
    return 0.0


# Cache for LLM responses
def _cache_header_identity(headers) -> str:
    """Return a non-secret identity for credential-distinct request routes."""

    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except (TypeError, ValueError, json.JSONDecodeError):
            headers = {"_raw": headers}
    if not isinstance(headers, dict):
        headers = {}
    canonical = [
        (str(key).strip().lower(), str(value))
        for key, value in headers.items()
    ]
    canonical.sort()
    encoded = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _sampling_cache_kwargs(url: str, model: str) -> Dict[str, Dict]:
    """Pass ``sampling`` only for customized models so uncustomized calls keep their call shape."""
    sampling = model_customization.cache_key_settings(url, model)
    return {"sampling": sampling} if sampling else {}


def _get_cache_key(url: str, model: str, messages: List[Dict],
                   temperature: float, max_tokens: int, headers=None,
                   thinking_mode: Optional[str] = None,
                   reasoning_effort: Optional[str] = None,
                   sampling: Optional[Dict] = None) -> str:
    """Generate a cache key partitioned by endpoint and credential identity."""
    hashable_messages = []
    for msg in messages:
        sorted_items = tuple(sorted(msg.items()))
        hashable_messages.append(sorted_items)
    
    key = {
        'url': url,
        'model': model, 
        'messages': hashable_messages,
        'temp': temperature,
        'max_tokens': max_tokens,
        'thinking_mode': _normalize_thinking_mode(thinking_mode),
        'reasoning_effort': str(reasoning_effort or "").strip().lower(),
        # Never put credentials in a cache key or loggable cache payload.  The
        # digest only prevents responses from one configured account/route
        # being returned under another route with the same URL and model.
        'header_identity': _cache_header_identity(headers),
    }
    if sampling:
        # Only customized calls carry this, so uncustomized keys stay unchanged.
        key['sampling'] = sampling
    content = json.dumps(key, sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()

_response_cache = {}
_response_model_cache = {}

# Dead-host cooldown: maps host (scheme://host:port) -> unix ts when cooldown expires.
# When a connect to a host fails, we mark it dead for DEAD_HOST_COOLDOWN seconds so
# subsequent calls fail instantly instead of waiting on the connect timeout. Keeps
# one unreachable upstream from jamming chat across the rest of the app.
#
# But a SINGLE transient blip (local model briefly busy, a momentary
# Tailscale hiccup) used to trip a full 60s lockout — the user saw a
# 503 and thought the model died when it was fine a second later. So:
#   - require FAIL_THRESHOLD consecutive failures before cooling
#   - shorter cooldown so recovery is quick
#   - any success resets the failure counter immediately
DEAD_HOST_COOLDOWN = 20.0
_HOST_FAIL_THRESHOLD = 2
_dead_hosts: Dict[str, float] = {}
_host_fails: Dict[str, int] = {}
# Guards the two maps above. The synchronous llm_call() runs inside FastAPI's
# threadpool (sync routes such as /sessions/auto-sort) while llm_call_async()
# runs on the event loop, so these maps are mutated from multiple OS threads.
# Without the lock the get()+1+set on _host_fails is a read-modify-write that
# loses failure counts under concurrent connect errors (issue #659).
_host_health_lock = threading.Lock()
_model_activity: Dict[str, float] = {}

_HARMONY_MARKER_RE = re.compile(
    r"<\|channel\|>(analysis|commentary|final)"
    r"|<\|start\|>(?:assistant|system|user|tool)?"
    r"|<\|message\|>"
    r"|<\|end\|>"
    r"|<\|return\|>"
    r"|<\|call\|>"
)
_HARMONY_MARKERS = (
    "<|channel|>analysis",
    "<|channel|>commentary",
    "<|channel|>final",
    "<|start|>assistant",
    "<|start|>system",
    "<|start|>user",
    "<|start|>tool",
    "<|start|>",
    "<|message|>",
    "<|end|>",
    "<|return|>",
    "<|call|>",
)
_HARMONY_MAX_MARKER_LEN = max(len(marker) for marker in _HARMONY_MARKERS)

_VISIBLE_CHAT_TEMPLATE_ARTIFACT_RE = re.compile(
    # Match legacy bare template fragments, but not Harmony's structured
    # `<|end|>` token. Stripping the inner `|end|` from that token leaves a
    # visible `<>` tail before the Harmony router can consume it.
    r"<\|end\|>\s*assistan(?:t)?(?:\s*<\|message\|>)?"
    r"|(?<!<)(?:\|end\|)+\|?assistan(?:t)?\|?"
    r"|(?<!<)\|assistan(?:t)?\|"
    r"|(?<!<)(?:\|end\|?)+(?!>)"
    r"|<\|im_start\|>\s*assistant"
    r"|<\|im_end\|>",
    re.IGNORECASE,
)


def _strip_visible_chat_template_artifacts(text: str) -> str:
    return _VISIBLE_CHAT_TEMPLATE_ARTIFACT_RE.sub("", text or "")


def _harmony_suffix_hold_len(text: str) -> int:
    """Return how many trailing chars could be the start of a harmony marker."""
    limit = min(len(text), _HARMONY_MAX_MARKER_LEN - 1)
    for n in range(limit, 0, -1):
        suffix = text[-n:]
        if any(marker.startswith(suffix) for marker in _HARMONY_MARKERS):
            return n
    return 0


class _HarmonyStreamRouter:
    """Route OpenAI harmony analysis/final channels without leaking markers."""

    def __init__(self) -> None:
        self._buf = ""
        self._seen_harmony = False
        self._channel: Optional[str] = None
        self._in_message = False

    def feed(self, text: str) -> List[Tuple[str, bool]]:
        if not text:
            return []
        self._buf += text
        return self._drain(final=False)

    def flush(self) -> List[Tuple[str, bool]]:
        return self._drain(final=True)

    def _append_text(self, out: List[Tuple[str, bool]], text: str) -> None:
        if not text:
            return
        if not self._seen_harmony:
            out.append((text, False))
            return
        if self._in_message:
            # analysis + commentary (tool-call preambles / function-arg bodies)
            # are internal, not user-facing — route them to thinking so they
            # don't leak into the visible answer; only `final` is visible.
            out.append((text, self._channel in ("analysis", "commentary")))

    def _handle_marker(self, match: re.Match[str]) -> None:
        marker = match.group(0)
        self._seen_harmony = True
        if marker.startswith("<|channel|>"):
            self._channel = match.group(1)
            self._in_message = False
        elif marker == "<|message|>":
            self._in_message = True
        else:
            self._in_message = False
            if marker in {"<|end|>", "<|return|>", "<|call|>"}:
                self._channel = None

    def _drain(self, *, final: bool) -> List[Tuple[str, bool]]:
        out: List[Tuple[str, bool]] = []
        while True:
            match = _HARMONY_MARKER_RE.search(self._buf)
            if not match:
                break
            self._append_text(out, self._buf[:match.start()])
            self._handle_marker(match)
            self._buf = self._buf[match.end():]

        hold = 0 if final else _harmony_suffix_hold_len(self._buf)
        emit = self._buf if hold == 0 else self._buf[:-hold]
        self._buf = "" if hold == 0 else self._buf[-hold:]
        self._append_text(out, emit)
        return out


_INLINE_THINK_TAG = re.compile(
    r"</?(?:mm:)?(?:think(?:ing)?|thought)(?:\s[^<>]*)?>"
    r"|<\|channel>(?:thought|response)|<channel\|>", re.I,
)
_INLINE_THINK_PREFIXES = tuple(
    f"<{slash}{namespace}{name}"
    for slash in ("", "/") for namespace in ("", "mm:") for name in ("think", "thinking", "thought")
) + ("<|channel>thought", "<|channel>response", "<channel|>")


class _InlineThinkingStream:
    """Split inline reasoning tags even when SSE splits the tags themselves.

    Some servers leave out the opening tag, because the chat template already put
    it into the prompt. The first closing tag then shows that the text before it
    was reasoning, if there is a line break next to it. That tag is passed on.
    """

    def __init__(self):
        self.depth = 0
        self.pending = ""
        self._may_be_unopened = True
        self._text_seen = False
        self._last_char = ""
        self._tag_waits = False

    def feed(self, text: str, *, final: bool = False) -> List[Tuple[str, bool]]:
        buffer = self.pending + text
        self.pending = ""
        parts = []
        if self._tag_waits and buffer:
            self._tag_waits = False
            if buffer[0] == "\n":
                parts.append((THINKING_END, False))
        start = 0
        for match in _INLINE_THINK_TAG.finditer(buffer):
            if match.start() > start:
                parts.append((buffer[start:match.start()], self.depth > 0))
                self._note(buffer[start:match.start()])
            tag = match.group().lower()
            if tag in {"<channel|>", "<|channel>response"}:
                self.depth = 0
            elif tag.startswith("</"):
                if self._may_be_unopened and self._text_seen:
                    if self._last_char == "\n" or buffer[match.end():match.end() + 1] == "\n":
                        parts.append((THINKING_END, False))
                    else:
                        self._tag_waits = match.end() == len(buffer)
                self.depth = max(0, self.depth - 1)
            else:
                self.depth += 1
            self._may_be_unopened = False
            start = match.end()
        tail = buffer[start:]
        tag_start = tail.rfind("<")
        if tag_start >= 0:
            suffix = tail[tag_start:].lower()
            name = suffix.split(None, 1)[0]
            attribute_prefix = (name in _INLINE_THINK_PREFIXES and len(suffix) > len(name)
                                and suffix[len(name)].isspace() and ">" not in suffix)
            if any(prefix.startswith(suffix) for prefix in _INLINE_THINK_PREFIXES) or attribute_prefix:
                if not final:
                    self.pending = tail[tag_start:]
                    tail = tail[:tag_start]
                elif suffix not in {"<", "</"}:
                    tail = tail[:tag_start]
        if tail:
            parts.append((tail, self.depth > 0))
            self._note(tail)
        return parts

    def _note(self, text: str) -> None:
        self._text_seen = self._text_seen or bool(text.strip())
        self._last_char = text[-1]


def _stream_delta_event(text: str, *, thinking: bool = False) -> str:
    payload = {"delta": text}
    if thinking:
        payload["thinking"] = True
    return f"data: {json.dumps(payload)}\n\n"


_WORD_CHARS = r"A-Za-z0-9_\u0370-\u03ff\u0400-\u04ff"
_DELIM_RE = re.compile(rf"[^{_WORD_CHARS}+\-.]")
_NUMERIC_PATTERN = rf"(?<![{_WORD_CHARS}])[+-]?(?:[0-9]+\.[0-9]+|\.[0-9]+|[0-9]+)(?:[eE][+-]?[0-9]+)?(?![{_WORD_CHARS}])"
_NUMERIC_FULLMATCH_RE = re.compile(rf"^[+-]?(?:[0-9]+\.[0-9]+|\.[0-9]+|[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_DEGENERATE_WORD_RE = re.compile(rf"[{_WORD_CHARS}]+")
_TOKEN_RE = re.compile(rf"(?P<NUM>{_NUMERIC_PATTERN})|(?P<WORD>[{_WORD_CHARS}]+)")


def _is_numeric_token(token: str) -> bool:
    if token.isdigit():
        return True
    return _NUMERIC_FULLMATCH_RE.fullmatch(token) is not None


class _DegenerateStreamGuard:
    """Detect local-model token collapse before it floods the UI.

    Some self-hosted models fail by repeating one token forever ("Var Var Var",
    "Summer Summer ..."). This is not a useful response and can burn context,
    browser memory, and GPU time. Keep the guard conservative: only fire on long
    same-token runs or a very dominant repeated token in the recent window.
    Repetition made only of numbers is data (a zero or identity matrix, a
    padded buffer), so it only stops at a long all-numeric backstop.
    """

    def __init__(self, model: str):
        self.model = model or "model"
        self.last_token = ""
        self.same_run = 0
        self.numeric_run = 0
        self.recent_tokens: List[str] = []
        self.periodic_tokens: List[str] = []
        self.total_chars = 0
        self._buffer = ""

    def check(self, text: str) -> Optional[str]:
        if not text:
            return None
        self.total_chars += len(text)
        self._buffer += text

        m_delims = list(_DELIM_RE.finditer(self._buffer))
        if m_delims:
            split_idx = m_delims[-1].end()
            head = self._buffer[:split_idx]
            self._buffer = self._buffer[split_idx:]
        elif len(self._buffer) >= 256:
            head = self._buffer
            self._buffer = ""
        else:
            return None

        tokens = []
        for m in _TOKEN_RE.finditer(head):
            tokens.append((m.group(0).lower(), m.lastgroup == "NUM"))
        if not tokens:
            return None

        for token, is_num in tokens:
            if token == self.last_token:
                self.same_run += 1
            else:
                self.last_token = token
                self.same_run = 1
            self.numeric_run = self.numeric_run + 1 if is_num else 0
            self.recent_tokens.append(token)
            self.periodic_tokens.append(token)
        if len(self.recent_tokens) > 96:
            self.recent_tokens = self.recent_tokens[-96:]
        if len(self.periodic_tokens) > 2048:
            self.periodic_tokens = self.periodic_tokens[-2048:]

        reason = None
        if self.same_run >= 28 and self.total_chars >= 100 and not _is_numeric_token(self.last_token):
            reason = f"repeated '{self.last_token}' {self.same_run} times"
        elif len(self.recent_tokens) >= 72:
            top = max(set(self.recent_tokens), key=self.recent_tokens.count)
            count = self.recent_tokens.count(top)
            if count >= 60 and count / max(len(self.recent_tokens), 1) >= 0.78 and not _is_numeric_token(top):
                reason = f"repeated '{top}' {count}/{len(self.recent_tokens)} recent tokens"
        if (
            not reason
            and len(self.recent_tokens) >= 48
            # A window that is mostly numbers is matrix/table data; its
            # periodicity is real. Mixed loops still hit the exact-block check.
            and sum(_is_numeric_token(t) for t in self.recent_tokens) * 2 < len(self.recent_tokens)
        ):
            # Detect a periodic suffix instead of counting repeated n-grams.
            # Reused property names are normal in CSS/SVG/JSON; a collapsed
            # generation repeats nearly every token at a short fixed period.
            recent = self.recent_tokens
            for period in range(2, 13):
                cycles = len(recent) // period
                if cycles < 8:
                    continue
                comparisons = len(recent) - period
                equal = sum(
                    recent[index] == recent[index - period]
                    for index in range(period, len(recent))
                )
                if comparisons and equal / comparisons >= 0.92:
                    phrase = " ".join(recent[-period:])
                    reason = f"repeated phrase '{phrase}' for {cycles} cycles"
                    break

        if not reason and len(self.periodic_tokens) >= 48:
            # Catch verbatim repetition of a long paragraph/list. The short
            # periodic guard above deliberately stops at 12 tokens, so a model
            # can otherwise repeat a 30-100 token result until the provider's
            # full read timeout. Anchor on the latest ten tokens, then require
            # two *exactly* equal blocks; exactness keeps legitimate repeated
            # structured rows with changing values out of this circuit breaker.
            history = self.periodic_tokens
            anchor_size = 10
            current_anchor = len(history) - anchor_size
            anchor = history[current_anchor:]
            lower = max(0, current_anchor - 512)
            for previous in range(current_anchor - anchor_size, lower - 1, -1):
                if history[previous:previous + anchor_size] != anchor:
                    continue
                period = current_anchor - previous
                if period < 24 or len(history) < period * 2 or self.numeric_run >= period:
                    continue
                if history[-2 * period:-period] == history[-period:] and not all(_is_numeric_token(t) for t in history[-period:]):
                    reason = f"repeated an exact {period}-token block twice"
                    break

        if not reason and self.numeric_run >= 2048:
            reason = f"emitted {self.numeric_run} numbers in a row"

        if not reason:
            return None

        logger.warning("[degenerate-stream] aborting model=%s reason=%s", self.model, reason)
        message = (
            f"Stopped generation: {self.model} started repeating tokens "
            f"({reason}). Try a different model or lower temperature."
        )
        return f'event: error\ndata: {json.dumps({"status": 502, "text": message, "error": message, "fallback_eligible": False})}\n\n'


def _model_activity_key(url: str, model: str) -> str:
    return f"{(url or '').strip()}|{(model or '').strip()}"

def _same_model_identity(left: str, right: str) -> bool:
    return (left or "").strip().lower() == (right or "").strip().lower()

def _reported_model_name(value) -> str:
    """Return a provider model identifier only when it is usable metadata."""
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _model_actual_event(requested_model: str, reported_model) -> Optional[str]:
    """Build a provenance event when a provider resolves a different model."""
    actual_model = _reported_model_name(reported_model)
    if not actual_model or _same_model_identity(actual_model, requested_model):
        return None
    return f'data: {json.dumps({"type": "model_actual", "requested_model": requested_model, "model": actual_model})}\n\n'


def _annotate_usage_model(usage: dict, requested_model: str, actual_model: str) -> dict:
    """Attach provider model provenance to a normalized usage payload."""
    actual_model = _reported_model_name(actual_model)
    if actual_model:
        usage["model"] = actual_model
        if not _same_model_identity(actual_model, requested_model):
            usage["requested_model"] = requested_model
    return usage


def note_model_activity(url: str, model: str):
    """Record that a real upstream request used this endpoint/model."""
    if not url or not model:
        return
    _model_activity[_model_activity_key(url, model)] = time.time()

def seconds_since_model_activity(url: str, model: str) -> Optional[float]:
    """Seconds since the endpoint/model was last used in this process."""
    ts = _model_activity.get(_model_activity_key(url, model))
    if not ts:
        return None
    return max(0.0, time.time() - ts)

def _host_key(url: str) -> str:
    from urllib.parse import urlsplit
    s = urlsplit(url)
    return f"{s.scheme}://{s.netloc}" if s.scheme and s.netloc else url

def _is_host_dead(url: str) -> bool:
    key = _host_key(url)
    with _host_health_lock:
        exp = _dead_hosts.get(key)
        if exp is None:
            return False
        if time.time() >= exp:
            _dead_hosts.pop(key, None)
            return False
        return True

def _mark_host_dead(url: str) -> bool:
    """Record a connect failure. Only actually cools the host after
    _HOST_FAIL_THRESHOLD consecutive failures. Returns True if the host
    is now cooled (so callers can log accurately), False if it's still
    within its allowed-failure grace."""
    key = _host_key(url)
    with _host_health_lock:
        n = _host_fails.get(key, 0) + 1
        _host_fails[key] = n
        if n >= _HOST_FAIL_THRESHOLD:
            _dead_hosts[key] = time.time() + DEAD_HOST_COOLDOWN
            return True
        return False

def _clear_host_dead(url: str) -> None:
    key = _host_key(url)
    with _host_health_lock:
        _dead_hosts.pop(key, None)
        _host_fails.pop(key, None)


# Provider HTTP clients. Reusing a client keeps connections warm: repeat
# calls to api.anthropic.com / api.openai.com / openrouter skip the
# 100-500ms TCP+TLS handshake. An AsyncClient's pooled connections belong to
# the event loop that opened them, so a client is only ever used on its owner
# loop:
# - ``_http_client`` is the primary client, owned by the first loop that
#   needs one (the ASGI loop in a served process). A client installed here
#   from outside is adopted by the loop that next asks for it.
# - Every other running loop (B5-L-S caller-loop workers) gets its own client
#   in ``_loop_http_clients``. Entries exist only for live loops; a loop that
#   owns resources closes its client on that loop with
#   ``aclose_loop_http_client`` before it stops.
_http_client: Optional[httpx.AsyncClient] = None
_http_client_owner: tuple = (None, None)  # (client, owner loop) recorded at creation or adoption
_loop_http_clients: dict = {}
_http_client_lock = threading.Lock()
_http_limits = httpx.Limits(max_connections=100, max_keepalive_connections=30, keepalive_expiry=30.0)


def _new_http_client() -> httpx.AsyncClient:
    from src.endpoint_resolver import is_known_model_host
    from src.tls_overrides import llm_verify
    from src.url_safety import SafeAsyncTransport

    # Use the same DNS-pinned, direct route as the model endpoint probes.
    # Passing HTTPX limits to a custom transport would not configure its pool.
    return httpx.AsyncClient(
        transport=SafeAsyncTransport(
            block_private=_model_endpoint_block_private(),
            private_hosts=is_known_model_host,
            verify=llm_verify(),
            limits=_http_limits,
        ),
        trust_env=False,
        follow_redirects=False,
    )


def _get_http_client() -> httpx.AsyncClient:
    """Return the provider client owned by the running loop. Per-request timeout is passed at call time."""
    global _http_client, _http_client_owner
    loop = asyncio.get_running_loop()
    with _http_client_lock:
        for other in [other for other in _loop_http_clients if other.is_closed()]:
            # A closed loop can no longer close its client. Drop the reference
            # so the registry stays bounded by live loops.
            del _loop_http_clients[other]
        client = _http_client
        owned, owner = _http_client_owner
        if client is not None and not client.is_closed:
            if client is not owned:
                _http_client_owner = (client, loop)
                return client
            if owner is loop:
                return client
        if client is None or client.is_closed or owner is None or owner.is_closed():
            # No usable primary: promote this live loop's existing open client
            # before creating a replacement so live pools are never orphaned.
            existing = _loop_http_clients.pop(loop, None)
            if existing is not None and not existing.is_closed:
                _http_client, _http_client_owner = existing, (existing, loop)
                return existing
            client = _new_http_client()
            _http_client, _http_client_owner = client, (client, loop)
            return client
        client = _loop_http_clients.get(loop)
        if client is None or client.is_closed:
            client = _loop_http_clients[loop] = _new_http_client()
        return client


async def aclose_loop_http_client() -> None:
    """Close the provider client owned by the running loop, on that loop."""
    global _http_client, _http_client_owner
    loop = asyncio.get_running_loop()
    with _http_client_lock:
        client = _loop_http_clients.pop(loop, None)
        if client is None and _http_client_owner[1] is loop and _http_client is _http_client_owner[0]:
            client, _http_client, _http_client_owner = _http_client, None, (None, None)
    if client is not None and not client.is_closed:
        await client.aclose()

def _get_cached_response(cache_key: str) -> Optional[str]:
    """Get cached response if it exists."""
    return _response_cache.get(cache_key)


def _get_cached_response_model(cache_key: str) -> Optional[str]:
    """Return provider-reported model metadata paired with a cached reply."""
    model = _response_model_cache.get(cache_key)
    return model if isinstance(model, str) and model.strip() else None


def _set_cached_response(
    cache_key: str,
    response: str,
    *,
    actual_model: Optional[str] = None,
) -> None:
    """Store response in cache."""
    if len(_response_cache) > 128:
        keys_to_remove = list(_response_cache.keys())[:64]
        for key in keys_to_remove:
            # pop(), not del: another thread (sync llm_call runs in FastAPI's
            # threadpool) may have already evicted the same snapshotted key,
            # and del would raise KeyError mid-eviction (issue #659).
            _response_cache.pop(key, None)
            _response_model_cache.pop(key, None)
    _response_cache[cache_key] = response
    if isinstance(actual_model, str) and actual_model.strip():
        _response_model_cache[cache_key] = actual_model.strip()
    else:
        _response_model_cache.pop(cache_key, None)

# ── Anthropic native API adapter ──

# Used when Anthropic's own list is not available. The first one is the default choice.
ANTHROPIC_MODELS = [
    "claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5", "claude-fable-5-2",
    "claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5", "claude-opus-5",
    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5",
]


def _is_ollama_native_url(url: str) -> bool:
    """Return True for native Ollama API URLs, including Ollama Cloud."""
    try:
        parsed = urlparse(url or "")
    except Exception as e:
        logger.warning("Failed to parse URL for Ollama detection", exc_info=e)
        return False
    host = parsed.hostname or ""
    path = (parsed.path or "").rstrip("/")
    if _host_match(url, "ollama.com"):
        return True
    if path.startswith("/v1"):
        return False
    local_ollama_host = host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or parsed.port == 11434
    return local_ollama_host and (path == "" or path == "/api" or path.startswith("/api/"))


def _is_ollama_openai_compat_url(url: str) -> bool:
    """Return True for local Ollama's OpenAI-compatible /v1 surface.

    Mirrors the host detection used by ``_is_ollama_native_url`` so that the
    two helpers stay in lockstep: a localhost Ollama on a non-default port
    (custom ``OLLAMA_HOST``, reverse proxy, container port remap) is treated
    the same way here as it is on the native ``/api`` path.
    """
    try:
        parsed = urlparse(url or "")
    except Exception:
        return False
    host = parsed.hostname or ""
    path = (parsed.path or "").rstrip("/")
    local_ollama_host = host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or parsed.port == 11434
    return local_ollama_host and (path == "/v1" or path.startswith("/v1/"))


_OLLAMA_CHECK_SECONDS = 600.0
# (host, port) -> (is it Ollama, expiry)
_ollama_servers: Dict[Tuple[str, Optional[int]], Tuple[bool, float]] = {}


def _is_known_ollama(url: str) -> Optional[bool]:
    """Whether the server behind a local ``/v1`` address is Ollama. None: not checked yet.

    vLLM, llama.cpp and others also listen on such addresses.
    """
    parsed = urlparse(url)
    if parsed.port == 11434:
        return True
    known, expiry = _ollama_servers.get((parsed.hostname or "", parsed.port), (None, 0.0))
    return known if expiry > time.monotonic() else None


def _must_identify_ollama(url: str, model: str, thinking_mode: Optional[str]) -> bool:
    return (_ollama_thinking_is_off(url, model, thinking_mode) and _is_ollama_openai_compat_url(url)
            and _is_known_ollama(url) is None)


def _identify_ollama(url: str) -> None:
    """Ask a local server whether it is Ollama and remember the answer. Blocks."""
    from src.endpoint_resolver import get_from_model_server
    from src.tls_overrides import llm_verify

    parsed = urlparse(url)
    kept_for = _OLLAMA_CHECK_SECONDS
    try:
        answer = get_from_model_server(
            f"{parsed.scheme}://{parsed.netloc}/api/version", timeout=2.0, verify=llm_verify())
        is_ollama = answer.status_code == 200 and isinstance(answer.json().get("version"), str)
    except httpx.HTTPError:
        # It does not answer now. Do not wait for it again with every request.
        is_ollama, kept_for = False, 30.0
    except (ValueError, AttributeError):
        is_ollama = False
    _ollama_servers[parsed.hostname or "", parsed.port] = (is_ollama, time.monotonic() + kept_for)


def _ollama_api_root(url: str) -> str:
    """Return a native Ollama API root such as https://ollama.com/api."""
    url = (url or "").strip().rstrip("/")
    parsed = urlparse(url)
    path = (parsed.path or "").rstrip("/")
    if path.endswith("/api/chat"):
        return url[: -len("/chat")]
    if path.endswith("/api/tags"):
        return url[: -len("/tags")]
    if path.endswith("/api/generate"):
        return url[: -len("/generate")]
    if path.endswith("/api"):
        return url
    if path == "":
        return url + "/api"
    if _host_match(url, "ollama.com"):
        root = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://ollama.com"
        return root.rstrip("/") + "/api"
    return url


def _normalize_ollama_url(url: str) -> str:
    """Ensure a native Ollama URL points at /api/chat."""
    base = _ollama_api_root(url)
    return base.rstrip("/") + "/chat"


def _normalize_openai_chat_url(url: str) -> str:
    """Ensure an OpenAI-compatible base URL points at /chat/completions."""
    base = (url or "").strip().rstrip("/")
    if not base:
        return base
    if base.endswith("/chat/completions") or base.endswith("/completions"):
        return base
    if base.endswith("/models"):
        base = base[: -len("/models")].rstrip("/")
    return base + "/chat/completions"


def _ollama_normalize_messages(messages: List[Dict]) -> List[Dict]:
    """Adapt Odysseus' canonical OpenAI-style messages to native Ollama /api/chat.

    Translate canonical chat fields to the native Ollama wire shape:

    1. Tool calls: Odysseus carries `function.arguments` as a JSON *string*.
       Native Ollama expects a JSON *object* and rejects the string form with
       HTTP 400 ("Value looks like object, but can't find closing '}' symbol"),
       aborting every follow-up (tool-result) round. Parse the arguments back
       into an object here, on a shallow copy, leaving non-tool messages
       untouched. The opaque Gemini `extra_content` (thought_signature) is
       dropped — it is meaningless to Ollama and only matters when the
       conversation is replayed to Gemini.

    2. Images (issue #4723): Odysseus carries multimodal user content as an
       OpenAI-style list ``[{type: "text", ...}, {type: "image_url",
       image_url: {url: "data:image/...;base64,XXX"}}, ...]``. Native Ollama
       does not accept a list for ``content`` — it wants ``content`` as a
       string plus a separate ``images`` array of raw base64 strings (no
       ``data:`` prefix). Without this conversion the image blocks pass
       through untouched, the vision-capable model never sees the picture,
       and the user gets "I can't see any image" even though the request
       succeeded.

    Tool results identify their function with ``tool_name``. Resolve it only
    from the adjacent assistant batch, since route-generated call IDs can
    repeat in later rounds. Assistant ``reasoning_content`` becomes native
    ``thinking``; neither field is synthesized when reasoning is absent.
    """
    out: List[Dict] = []
    result_names: Dict[str, str] = {}
    for m in messages or []:
        if not isinstance(m, dict):
            result_names = {}
            out.append(m)
            continue

        nm = dict(m)
        if nm.get("role") != "tool":
            result_names = {}
        elif (name := result_names.get(str(nm.get("tool_call_id") or ""))):
            nm["tool_name"] = name
        if nm.get("role") == "assistant" and "reasoning_content" in nm:
            nm.setdefault("thinking", nm.pop("reasoning_content"))

        # 1. Tool-call argument strings -> objects.
        tcs = nm.get("tool_calls")
        if tcs:
            new_calls = []
            for tc in tcs:
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                call: Dict = {"function": {"name": fn.get("name", ""), "arguments": args or {}}}
                if tc.get("id"):
                    call["id"] = tc["id"]
                    if nm.get("role") == "assistant" and fn.get("name"):
                        result_names[str(tc["id"])] = fn["name"]
                new_calls.append(call)
            nm["tool_calls"] = new_calls

        # 2. Multimodal content list -> native content string + images array.
        content = nm.get("content")
        if isinstance(content, list):
            text_parts: List[str] = []
            images: List[str] = list(nm.get("images") or [])
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text")
                    if t:
                        text_parts.append(str(t))
                elif btype == "image_url":
                    url = (block.get("image_url") or {}).get("url", "")
                    if not url:
                        continue
                    if url.startswith("data:"):
                        # Strip the ``data:[...];base64,`` prefix — native
                        # Ollama wants only the base64 bytes.
                        _, _, b64 = url.partition(",")
                        if b64:
                            images.append(b64)
                    else:
                        # Native Ollama images[] is base64-only; it does
                        # not fetch HTTP URLs.  Skip unsupported schemes
                        # rather than sending a non-base64 string that the
                        # model silently ignores.
                        logger.warning(
                            "Skipping non-data image_url (Ollama images[] "
                            "requires base64): %s",
                            url[:80],
                        )
            nm["content"] = "\n".join(text_parts).strip()
            if images:
                nm["images"] = images

        out.append(nm)
    return out


# Backward-compatible alias for callers/tests that imported the older name
# (it only handled tool messages originally — issue #4723 broadened scope).
_ollama_normalize_tool_messages = _ollama_normalize_messages


def _build_ollama_payload(
    model: str,
    messages: List[Dict],
    temperature: float,
    max_tokens: int,
    stream: bool = False,
    tools: Optional[List[Dict]] = None,
    num_ctx: Optional[int] = None,
) -> Dict:
    """Build the JSON payload for Ollama's /api/chat endpoint.

    ``num_ctx`` sets the input context window. Ollama defaults to 2048
    when the option is omitted, so a model with a larger advertised
    window is silently truncated there, and a model with a smaller one
    gets an oversized window it can't service. Pass the discovered
    context length through ``num_ctx``; this builder only emits it when
    the value is trusted (not the ``DEFAULT_CONTEXT`` fallback), so we
    don't guess for unknown models but do tell Ollama the real window
    when we know it — even if it's smaller than 2048.
    """
    payload: Dict = {
        "model": model,
        "messages": _ollama_normalize_messages(messages),
        "stream": stream,
    }
    options: Dict = {}
    if temperature is not None:
        options["temperature"] = temperature
    if max_tokens and max_tokens > 0:
        options["num_predict"] = max_tokens
    if num_ctx is not None and num_ctx > 0 and num_ctx != DEFAULT_CONTEXT:
        options["num_ctx"] = num_ctx
    if options:
        payload["options"] = options
    if tools:
        payload["tools"] = _alias_harmony_tools(tools, model)
    return payload


def _parse_ollama_response(data: dict) -> str:
    message = data.get("message") or {}
    return message.get("content") or data.get("response") or ""


def _host_match(url: str, *domains: str) -> bool:
    """Return True if url's hostname equals any of `domains` or is a subdomain of one.

    Used by helpers that want "is this Anthropic?" / "is this OpenRouter?"
    style checks. Prefer this over substring matching on the URL: the
    substring form gives wrong answers for unrelated paths or query strings
    that happen to contain the domain text.
    """
    if not url:
        return False
    try:
        # rstrip(".") so a fully-qualified host with a trailing dot
        # ("api.anthropic.com.") still matches "anthropic.com".
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


# Kimi Code subscription keys (api.kimi.com/coding/v1) require a whitelisted
# coding-agent User-Agent; otherwise the API returns 403 access_terminated_error.
# Tried in order; first success is cached per base URL for later requests.
KIMI_CODE_USER_AGENTS: tuple[str, ...] = (
    "claude-code/0.1.0",
    "claude-code/1.0.0",
    "KimiCLI/1.0",
    "Kilo-Code/1.0",
    "Roo-Code/1.0",
    "Cursor/1.0",
)
KIMI_CODE_USER_AGENT = KIMI_CODE_USER_AGENTS[0]
_kimi_code_ua_cache: dict[str, str] = {}


def _is_kimi_code_url(url: str) -> bool:
    if not url or not _host_match(url, "kimi.com"):
        return False
    try:
        return "/coding" in (urlparse(url).path or "")
    except Exception:
        return False


def _kimi_code_base_key(url: str) -> str:
    """Normalize a Kimi Code chat/models URL to its OpenAI base (.../coding/v1)."""
    parsed = urlparse(url)
    path = (parsed.path or "").rstrip("/")
    for suffix in ("/chat/completions", "/models", "/completions"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    path = path.rstrip("/") or "/coding/v1"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _is_kimi_code_access_denied(status: int, body: bytes | str) -> bool:
    if status != 403:
        return False
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else (body or "")
    lower = text.lower()
    return (
        "access_terminated_error" in lower
        or "coding agents" in lower
        or "only available for coding" in lower
    )


def _kimi_code_ua_candidates(url: str) -> list[str]:
    if not _is_kimi_code_url(url):
        return []
    base_key = _kimi_code_base_key(url)
    cached = _kimi_code_ua_cache.get(base_key)
    if cached:
        return [cached] + [ua for ua in KIMI_CODE_USER_AGENTS if ua != cached]
    return list(KIMI_CODE_USER_AGENTS)


def _remember_kimi_code_user_agent(url: str, user_agent: str) -> None:
    _kimi_code_ua_cache[_kimi_code_base_key(url)] = user_agent


def _model_endpoint_block_private() -> bool:
    return os.getenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "false").lower() == "true"


def apply_kimi_code_headers(headers: Optional[Dict], url: str) -> Dict[str, str]:
    """Pick a Kimi Code User-Agent (cached probe when possible)."""
    h = dict(headers or {})
    if not _is_kimi_code_url(url):
        return h
    base_key = _kimi_code_base_key(url)
    cached = _kimi_code_ua_cache.get(base_key)
    if cached:
        h["User-Agent"] = cached
        return h
    models_url = base_key.rstrip("/") + "/models"
    from src.endpoint_resolver import is_known_model_host
    from src.tls_overrides import llm_verify
    from src.url_safety import safe_httpx_request
    for ua in KIMI_CODE_USER_AGENTS:
        trial = dict(h)
        trial["User-Agent"] = ua
        try:
            r = safe_httpx_request(
                "GET",
                models_url,
                block_private=_model_endpoint_block_private(),
                private_hosts=is_known_model_host,
                verify=llm_verify(),
                follow_redirects=False,
                httpx_module=httpx,
                headers=trial,
                timeout=8,
            )
        except Exception:
            continue
        if _is_kimi_code_access_denied(r.status_code, r.content):
            logger.debug("Kimi Code rejected User-Agent %s (403), trying next", ua)
            continue
        if r.status_code < 400:
            _remember_kimi_code_user_agent(url, ua)
            h["User-Agent"] = ua
            return h
        break
    h.setdefault("User-Agent", KIMI_CODE_USER_AGENT)
    return h


async def apply_kimi_code_headers_async(client, headers: Optional[Dict], url: str) -> Dict[str, str]:
    """Pick a Kimi Code User-Agent without blocking the event loop."""
    h = dict(headers or {})
    if not _is_kimi_code_url(url):
        return h
    base_key = _kimi_code_base_key(url)
    cached = _kimi_code_ua_cache.get(base_key)
    if cached:
        h["User-Agent"] = cached
        return h
    models_url = base_key.rstrip("/") + "/models"
    for ua in KIMI_CODE_USER_AGENTS:
        trial = dict(h)
        trial["User-Agent"] = ua
        try:
            r = await client.get(models_url, headers=trial, timeout=8)
        except Exception:
            continue
        if _is_kimi_code_access_denied(r.status_code, r.content):
            logger.debug("Kimi Code rejected User-Agent %s (403), trying next", ua)
            continue
        if r.status_code < 400:
            _remember_kimi_code_user_agent(url, ua)
            h["User-Agent"] = ua
            return h
        break
    h.setdefault("User-Agent", KIMI_CODE_USER_AGENT)
    return h


def httpx_get_kimi_aware(url: str, headers: Optional[Dict], *, host_named_by_admin: bool = False, **kwargs):
    """GET from a model server. A private address needs a host that the operator named.

    An administrator who tests or adds a server names it with that request, before it
    is stored: ``host_named_by_admin``. Link-local and metadata addresses stay blocked.
    """
    from src.endpoint_resolver import is_known_model_host
    from src.tls_overrides import llm_verify
    from src.url_safety import safe_httpx_request
    private_hosts = None if host_named_by_admin else is_known_model_host
    h = apply_kimi_code_headers(headers, url)
    verify = kwargs.pop("verify", llm_verify())
    follow_redirects = kwargs.pop("follow_redirects", False)
    if not _is_kimi_code_url(url):
        return safe_httpx_request(
            "GET",
            url,
            block_private=_model_endpoint_block_private(),
            private_hosts=private_hosts,
            verify=verify,
            follow_redirects=follow_redirects,
            httpx_module=httpx,
            headers=h,
            **kwargs,
        )
    last = None
    for ua in _kimi_code_ua_candidates(url):
        trial = dict(h)
        trial["User-Agent"] = ua
        last = safe_httpx_request(
            "GET",
            url,
            block_private=_model_endpoint_block_private(),
            private_hosts=private_hosts,
            verify=verify,
            follow_redirects=follow_redirects,
            httpx_module=httpx,
            headers=trial,
            **kwargs,
        )
        if not _is_kimi_code_access_denied(last.status_code, last.content):
            if last.status_code < 400:
                _remember_kimi_code_user_agent(url, ua)
            return last
    return last


def httpx_post_kimi_aware(url: str, headers: Optional[Dict], **kwargs):
    from src.endpoint_resolver import is_known_model_host
    from src.tls_overrides import llm_verify
    from src.url_safety import safe_httpx_request

    h = apply_kimi_code_headers(headers, url)
    verify = kwargs.pop("verify", llm_verify())
    follow_redirects = kwargs.pop("follow_redirects", False)

    def post(trial):
        return safe_httpx_request(
            "POST",
            url,
            block_private=_model_endpoint_block_private(),
            private_hosts=is_known_model_host,
            verify=verify,
            follow_redirects=follow_redirects,
            httpx_module=httpx,
            headers=trial,
            **kwargs,
        )

    if not _is_kimi_code_url(url):
        return post(h)
    last = None
    for ua in _kimi_code_ua_candidates(url):
        trial = dict(h)
        trial["User-Agent"] = ua
        last = post(trial)
        if not _is_kimi_code_access_denied(last.status_code, last.content):
            if last.status_code < 400:
                _remember_kimi_code_user_agent(url, ua)
            return last
    return last


async def httpx_post_kimi_aware_async(client, url: str, headers: Optional[Dict], **kwargs):
    h = await apply_kimi_code_headers_async(client, headers, url)
    if not _is_kimi_code_url(url):
        return await client.post(url, headers=h, **kwargs)
    last = None
    for ua in _kimi_code_ua_candidates(url):
        trial = dict(h)
        trial["User-Agent"] = ua
        last = await client.post(url, headers=trial, **kwargs)
        if not _is_kimi_code_access_denied(last.status_code, last.content):
            if last.status_code < 400:
                _remember_kimi_code_user_agent(url, ua)
            return last
    return last


def _detect_provider(url: str) -> str:
    """Detect the API provider from a configured endpoint URL.

    Matches on hostname (exact or subdomain) rather than substring, so a URL
    that merely contains a provider's domain in its path or query — or a
    look-alike host such as ``anthropic.com.example`` — is not misclassified.
    Unknown hosts fall back to the OpenAI-compatible default, which the
    majority of providers implement.
    """
    if _is_ollama_native_url(url):
        return "ollama"
    if _host_match(url, "anthropic.com"):
        return "anthropic"
    if _host_match(url, "opencode.ai/zen/go"):
        return "opencode-go"
    if _host_match(url, "opencode.ai/zen"):
        return "opencode-zen"
    if _host_match(url, "openrouter.ai"):
        return "openrouter"
    if _host_match(url, "groq.com"):
        return "groq"
    if _host_match(url, "nvidia.com"):
        return "nvidia"
    if _is_kimi_code_url(url):
        return "kimi-code"
    if _host_match(url, "moonshot.ai") or _host_match(url, "moonshot.cn"):
        return "moonshot"
    from src.chatgpt_subscription import is_chatgpt_subscription_base
    if is_chatgpt_subscription_base(url):
        return "chatgpt-subscription"
    from src.copilot import is_copilot_base
    if is_copilot_base(url):
        return "copilot"
    if _host_match(url, "featherless.ai"):
        return "featherless"
    if _host_match(url, "cerebras.ai"):
        return "cerebras"
    if _host_match(url, "mistral.ai"):
        return "mistral"
    return "openai"


def _is_self_hosted_openai_compatible(url: str) -> bool:
    """True for custom/local OpenAI-compatible servers (llama.cpp, LM Studio,
    vLLM, text-generation-webui, etc.) as opposed to cloud APIs.

    Used to gate llama.cpp-server-specific payload extras (``session_id``,
    ``cache_prompt``) used for KV-cache slot affinity (issue #2927). Strict
    cloud providers reject unrecognized top-level fields (api.openai.com
    returns 400, Mistral returns 422 "extra_forbidden", issue #3793), and any
    unknown OpenAI-compatible host used to be treated as self-hosted, so those
    fields leaked to every strict provider added as a custom endpoint.

    A server only counts as self-hosted when it also resolves as local:
    loopback/private/tailscale host, or the endpoint explicitly configured
    with kind "local". A self-hosted server exposed via a public hostname
    loses the affinity hint unless its endpoint kind is set to "local" -
    a lost perf hint, versus a hard 4xx on every request the other way.
    """
    if _detect_provider(url) != "openai" or _host_match(url, "openai.com"):
        return False
    from src.model_context import is_local_endpoint
    return is_local_endpoint(url)


def _apply_local_cache_affinity(payload: Dict, url: str, session_id: Optional[str]) -> None:
    """Add llama.cpp-server slot-affinity hints to an outgoing payload, in place.

    As diagnosed in issue #2927, llama.cpp assigns requests to processing
    slots via LRU when no stable identifier is present ("session_id=<empty>
    server-selected (LCP/LRU)"), which means consecutive turns of the same
    chat can land on different slots and lose their cached prefix entirely.
    Sending a stable ``session_id`` (derived from the Odysseus session) lets
    the server keep routing the same conversation to the same slot, and
    ``cache_prompt: true`` asks it to retain/reuse the prefix it already has.

    Both fields are llama.cpp / LM Studio extensions to the OpenAI schema; we
    only set them for self-hosted OpenAI-compatible endpoints (never
    api.openai.com or other cloud providers, which reject unrecognized
    top-level request fields).
    """
    if not _is_self_hosted_openai_compatible(url):
        return
    if payload.get("stream"):
        # llama.cpp then says how much of the prompt it has read, which tells a
        # slow server from a stuck one. Other servers ignore the field.
        payload.setdefault("return_progress", True)
    if not session_id:
        return
    payload.setdefault("session_id", str(session_id))
    payload.setdefault("cache_prompt", True)


def _prompt_progress(payload: Dict) -> Optional[Dict[str, int]]:
    """Read llama.cpp's ``prompt_progress``, or None when absent or malformed."""
    progress = payload.get("prompt_progress")
    if not isinstance(progress, dict):
        return None
    processed, total = progress.get("processed"), progress.get("total")
    if type(processed) is not int or type(total) is not int or not 0 <= processed <= total or not total:
        return None
    return {"processed": processed, "total": total}


def _is_local_minimax_mlx_request(url: str, model: str) -> bool:
    """Local MLX MiniMax-family endpoints need conservative sampling defaults.

    The OpenAI-compatible MLX server accepts repetition/frequency penalties.
    Some large quantized MiniMax/MoE ports otherwise fall into visible reasoning
    loops ("Also be...", "No.", etc.) even for trivial prompts.
    """
    if not model:
        return False
    m = model.lower()
    if "minimax" not in m and "mini-max" not in m:
        return False
    try:
        from src.model_context import is_local_endpoint
        return is_local_endpoint(url)
    except Exception:
        return False


def _is_odysseus_qwen_native_model(model: str) -> bool:
    """Recognize the supported local Qwen 3.6/3.8 27B MLX family."""
    value = str(model or "").lower()
    return bool(re.search(r"\bqwen3(?:\.?(?:6|8))-27b-(?:mlx|fp8)(?:\b|[-_/])", value))


def _is_odysseus_qwen_tool_router_model(model: str) -> bool:
    """Recognize local Qwen tool-router LoRAs trained for Odysseus tools."""
    value = str(model or "").lower()
    return (
        "qwen38-tool-router" in value
        or "qwen35-9b-tool-router" in value
        or "qwen3.5-9b-tool-router" in value
        or "odysseus-qwen3.5-9b" in value
        or is_odysseus_merged_tools_model(value)
        or "qwen35-email" in value
        or "qwen3.5-email" in value
        or "qwen35-calendar" in value
        or "qwen3.5-calendar" in value
    )


def _normalize_thinking_mode(value: Optional[str]) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in {"on", "off"} else ""


def _apply_local_qwen_thinking_mode(
    payload: Dict,
    url: str,
    model: str,
    thinking_mode: Optional[str],
) -> bool:
    """Control Qwen chat-template reasoning for local OpenAI-compatible servers.

    vLLM accepts this as ``chat_template_kwargs.enable_thinking``.  Keep it
    scoped to local Qwen/Odysseus models so hosted providers do not receive an
    unknown parameter, and so teacher/eval callers can opt in per request.
    Returns True when ``reasoning_effort="none"`` was injected from the local
    thinking-conflict cache.
    """

    mode = _normalize_thinking_mode(thinking_mode)
    if not mode:
        return False
    if not is_local_endpoint(url):
        return False
    if not (_supports_thinking(model) or _is_odysseus_qwen_tool_router_model(model)):
        return False
    # The Omni templates have no such switch. llama.cpp then ends the answer at
    # once or repeats the prompt.
    if "omni" in str(model or "").lower():
        return False
    kwargs = payload.setdefault("chat_template_kwargs", {})
    if not isinstance(kwargs, dict):
        kwargs = {}
        payload["chat_template_kwargs"] = kwargs
    kwargs["enable_thinking"] = mode == "on"
    if mode == "off" and payload.get("reasoning_effort") is None:
        with _reasoning_cache_lock:
            needs_effort_none = (url, model) in _LOCAL_THINKING_NEEDS_EFFORT_NONE
        if needs_effort_none:
            payload["reasoning_effort"] = "none"
            return True
    return False


def _ollama_thinking_is_off(url: str, model: str, thinking_mode: Optional[str]) -> bool:
    return (_normalize_thinking_mode(thinking_mode) != "on" and _supports_thinking(model)
            and not _is_odysseus_qwen_tool_router_model(model)
            and (_is_ollama_openai_compat_url(url) or _is_ollama_native_url(url)))


def _apply_ollama_thinking_mode(payload: Dict, url: str, model: str, thinking_mode: Optional[str]) -> None:
    """Turn reasoning off on Ollama, unless the user asked for it.

    Its thinking models reason by default and can spend the whole output budget
    on it. The native API takes ``think``. ``/v1`` takes ``reasoning_effort`` and
    ignores ``think``, except in old versions, so it gets both. Other servers can
    refuse the effort "none", so only a server that is known to be Ollama gets it.
    """
    if not _ollama_thinking_is_off(url, model, thinking_mode):
        return
    payload["think"] = False
    if _is_ollama_openai_compat_url(url) and _is_known_ollama(url):
        payload["reasoning_effort"] = "none"


def _apply_hosted_thinking_mode(
    payload: Dict,
    provider: str,
    model: str,
    thinking_mode: Optional[str],
    target: str = "",
) -> None:
    """Translate the shared thinking switch for hosted APIs that support it."""
    mode = _normalize_thinking_mode(thinking_mode)
    model_id = str(model or "").lower()
    if not mode:
        return
    if provider == "openrouter":
        with _reasoning_cache_lock:
            mandatory = _reasoning_route(target, model, payload) in _OPENROUTER_REASONING_MANDATORY
        if mode == "off" and (mandatory or model_id.split(":", 1)[0] in {"x-ai/grok-4.5", "grok-4.5"}):
            payload.pop("reasoning", None)
            return
        payload["reasoning"] = {"enabled": True} if mode == "on" else {"effort": "none"}
    elif provider in {"moonshot", "kimi-code"} and "kimi" in model_id:
        payload["thinking"] = {"type": "enabled" if mode == "on" else "disabled"}


# Only an explicit refusal of our opt-out establishes this capability.
_OPENROUTER_REASONING_MANDATORY = {}
# Local servers (e.g. llama-server --reasoning-effort high) that reject
# chat_template_kwargs.enable_thinking=false unless reasoning_effort="none"
# also clears the server's CLI effort default.
_LOCAL_THINKING_NEEDS_EFFORT_NONE = {}
_REASONING_CACHE_LIMIT = 128
_reasoning_cache_lock = threading.Lock()


def _reasoning_route(target, model, payload):
    return target, model, json.dumps(payload.get("provider"), sort_keys=True)


def _openrouter_refused_disabled_reasoning(raw, payload, model, target):
    reasoning = payload.get("reasoning")
    if not isinstance(reasoning, dict) or reasoning.get("effort") != "none":
        return False
    try:
        error = json.loads(raw)["error"]
        message = error["message"]
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(message, str) or not re.match(r"^\s*Reasoning is mandatory\b", message, re.I):
        return False
    key = _reasoning_route(target, model, payload)
    with _reasoning_cache_lock:
        _OPENROUTER_REASONING_MANDATORY[key] = True
        if len(_OPENROUTER_REASONING_MANDATORY) > _REASONING_CACHE_LIMIT:
            del _OPENROUTER_REASONING_MANDATORY[next(iter(_OPENROUTER_REASONING_MANDATORY))]
    return True


def _local_thinking_effort_conflict(raw, payload, model, target):
    kwargs = payload.get("chat_template_kwargs")
    if not isinstance(kwargs, dict) or kwargs.get("enable_thinking") is not False:
        return False
    if payload.get("reasoning_effort") is not None:
        return False
    try:
        error = json.loads(raw)["error"]
        message = error["message"]
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(message, str) or not re.search(
        r"conflicting\s+thinking\s+settings.{0,200}?enable_thinking\s*=\s*false.{0,200}?reasoning_effort",
        message,
        re.I | re.S,
    ):
        return False
    key = (target, model)
    with _reasoning_cache_lock:
        _LOCAL_THINKING_NEEDS_EFFORT_NONE[key] = True
        if len(_LOCAL_THINKING_NEEDS_EFFORT_NONE) > _REASONING_CACHE_LIMIT:
            del _LOCAL_THINKING_NEEDS_EFFORT_NONE[next(iter(_LOCAL_THINKING_NEEDS_EFFORT_NONE))]
    return True


def _default_output_budget(url: str, model: str, max_tokens: Optional[int]) -> Optional[int]:
    """Give a local tool-router request that names no output budget one that fits its window.

    Chats set to "No limit" and skill tests send no budget. The default must fit a
    whole file and still end a looping reply. Some servers reject a request whose
    prompt and budget exceed the window, so a small window gets an eighth of it.

    This waits for the network, so async code calls it through ``asyncio.to_thread``.
    """
    if (max_tokens and max_tokens > 0) or not (
            _is_odysseus_qwen_tool_router_model(model) and is_local_endpoint(url)
            and _detect_provider(url) != "ollama"):
        return max_tokens
    try:
        window, known = get_context_length_known(url, model)
    except Exception:
        window, known = 0, False
    return min(8192, max(1024, window // 8)) if known and window else 8192


def _local_rejected_cached_effort_none(raw, payload, model, target, *, injected_from_cache=False):
    if not injected_from_cache:
        return False
    kwargs = payload.get("chat_template_kwargs")
    if not isinstance(kwargs, dict) or kwargs.get("enable_thinking") is not False:
        return False
    if payload.get("reasoning_effort") != "none":
        return False
    if "reasoning_effort" not in (raw or "").lower():
        return False
    with _reasoning_cache_lock:
        _LOCAL_THINKING_NEEDS_EFFORT_NONE.pop((target, model), None)
    return True


def _apply_local_generation_stability(payload: Dict, url: str, model: str) -> None:
    if _is_odysseus_qwen_tool_router_model(model) and is_local_endpoint(url):
        payload["temperature"] = 0.0
        payload["top_p"] = 1.0
        # vLLM accepts at most 4; "|end" also covers "|end|", "<|end|>" and "<|endoftext|>".
        payload.setdefault("stop", ["|end", "<|im_end|>", "</s>"])
        # Preserve the caller's explicit output budget. File-writing calls put
        # the complete body inside function arguments, so silently clamping an
        # 8K agent budget to 1K truncates otherwise valid JSON after ``path``.
        # Keep 1K only as the fallback when a caller supplied no budget.
        if not payload.get("max_tokens") and not payload.get("max_completion_tokens"):
            payload["max_tokens"] = 1024
        return
    if _is_odysseus_qwen_native_model(model) and is_local_endpoint(url):
        payload["temperature"] = 0.0
        payload["top_p"] = 1.0
        payload["top_k"] = 0
        payload["max_tokens"] = min(int(payload.get("max_tokens") or 1024), 1024)
        return
    if not _is_local_minimax_mlx_request(url, model):
        return
    if "temperature" in payload:
        try:
            # MiniMax MLX quantized ports are very sensitive to chat/agent
            # harness size. Character presets can ask for a warmer voice, but
            # local MiniMax needs a final compatibility clamp or trivial
            # prompts can fall into visible reasoning/repetition loops.
            payload["temperature"] = min(float(payload.get("temperature") or 0.2), 0.2)
        except (TypeError, ValueError):
            payload["temperature"] = 0.2
    payload.setdefault("top_p", 0.9)
    payload.setdefault("top_k", 20)
    payload.setdefault("repetition_penalty", 1.12)
    payload.setdefault("repetition_context_size", 256)
    payload.setdefault("frequency_penalty", 0.08)
    payload.setdefault("frequency_context_size", 256)
    payload.setdefault("presence_penalty", 0.02)
    payload.setdefault("presence_context_size", 256)
    payload.setdefault("stop", ["<|im_end|>", "<|endoftext|>", "</s>"])
    # A max_tokens of 0 means "server default/unbounded" for many local
    # endpoints. Keep simple chats from running forever when the model loops.
    if not payload.get("max_tokens") and not payload.get("max_completion_tokens"):
        payload["max_tokens"] = 2048


def _provider_headers(provider: str, headers: Optional[Dict] = None) -> Dict[str, str]:
    h = {"Content-Type": "application/json"}
    if isinstance(headers, dict):
        h.update(headers)
    if provider == "openrouter":
        h.setdefault("HTTP-Referer", "https://github.com/odysseus-dev/odysseus")
        h.setdefault("X-OpenRouter-Title", "Odysseus")
    if provider == "copilot":
        # Ensure the Copilot-required headers are present even when the caller
        # didn't pass pre-built headers (e.g. model listing). build_headers()
        # already injects these for the live chat path; setdefault keeps any
        # request-specific values (x-initiator/vision) the caller set.
        from src.copilot import copilot_headers
        for k, v in copilot_headers(None).items():
            h.setdefault(k, v)
    return h


def _provider_label(url: str) -> str:
    """Human-friendly provider name for error messages."""
    if not url:
        return "provider"
    if _host_match(url, "anthropic.com"): return "Anthropic"
    if _host_match(url, "ollama.com"): return "Ollama Cloud"
    if _host_match(url, "x.ai"): return "xAI"
    if _host_match(url, "openai.com"): return "OpenAI"
    if _host_match(url, "openrouter.ai"): return "OpenRouter"
    if _host_match(url, "opencode.ai/zen/go"): return "OpenCode Go"
    if _host_match(url, "opencode.ai/zen"): return "OpenCode Zen"
    if _host_match(url, "groq.com"): return "Groq"
    from src.chatgpt_subscription import is_chatgpt_subscription_base
    if is_chatgpt_subscription_base(url): return "ChatGPT Subscription"
    from src.copilot import is_copilot_base
    if is_copilot_base(url): return "GitHub Copilot"
    if _host_match(url, "featherless.ai"): return "Featherless.ai"
    if _host_match(url, "cerebras.ai"):
        return "cerebras"
    if _host_match(url, "mistral.ai"): return "Mistral"
    if _host_match(url, "deepseek.com"): return "DeepSeek"
    if _host_match(url, "nvidia.com"): return "NVIDIA"
    if _host_match(url, "googleapis.com"): return "Google"
    if _host_match(url, "together.xyz", "together.ai"): return "Together"
    if _host_match(url, "fireworks.ai"): return "Fireworks"
    if _host_match(url, "kimi.com"):
        try:
            if "/coding" in (urlparse(url).path or ""):
                return "Kimi Code"
        except Exception:
            pass
    if _is_ollama_native_url(url): return "Ollama"
    try:
        _parsed_local = urlparse(url)
        host = (_parsed_local.hostname or "").lower()
        port = _parsed_local.port
    except Exception:
        return "provider"
    if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
        # A port alone is not authoritative: vLLM, SGLang, llama.cpp and plain
        # OpenAI-compatible servers all routinely share 8000/8080, so naming the
        # serving tool from the port here would mislabel real setups. The tool is
        # identified by probing llama-server's native /props endpoint during
        # discovery (see ModelDiscovery._fingerprint_provider); this stays neutral.
        return "local endpoint"
    return host or "provider"


def _is_openai_hosted_chat_url(url: str) -> bool:
    try:
        parsed = urlparse(url or "")
    except Exception:
        return False
    path = (parsed.path or "").rstrip("/")
    return _host_match(url, "openai.com") and path.endswith("/chat/completions")


_OPENAI_GPT = re.compile(r"^(?:openai/)?gpt-(\d+)(?:\.(\d+))?(?:[-_:].*)?$")


def _openai_gpt_version(model: str) -> Tuple[int, int]:
    """(6, 1) for "gpt-6.1-sol", (0, 0) for a name of another kind."""
    match = _OPENAI_GPT.match((model or "").strip().lower())
    return (int(match[1]), int(match[2] or 0)) if match else (0, 0)


def refuses_native_tools(url: str, model: str) -> bool:
    """Whether this provider can never take function schemas for *model*.

    ChatGPT Subscription requests carry no tools at all. OpenAI rejects tools
    for GPT-6 on Chat Completions: most of these models only take them on the
    Responses API, the others only with reasoning switched off.
    """
    if _detect_provider(url) == "chatgpt-subscription":
        return True
    return _openai_gpt_version(model)[0] >= 6 and _is_openai_hosted_chat_url(_normalize_openai_chat_url(url))


# gpt-oss (harmony) ships BUILT-IN tools named `python` and `browser`, invoked
# with the raw body as the argument (`to=python` + bare source), while custom
# functions use `to=functions.NAME` + JSON. A tool we expose under a built-in's
# name therefore gets called with the built-in convention: the model emits raw
# code, the server tries to parse it as JSON, and the whole request dies
# ("error parsing tool call: raw='import sys, ...'"). In streaming mode Ollama
# does not even report it — it truncates the stream, so the turn looks like an
# empty response. `bash` collides the same way in practice.
#
# Measured on gpt-oss:20b via Ollama /v1 with a fixed agentic prompt:
#   tools named python+bash ............ 2/6 succeeded (4 parse failures)
#   python renamed ..................... 5/6
#   python and bash renamed ............ 6/6
#
# So rename the colliding tools on the way out and map the names back on the
# way in. Confined to the transport layer: callers keep using the real names.
_HARMONY_TOOL_ALIASES = {
    "python": "run_python_code",
    "bash": "run_shell_command",
    "browser": "web_browser_tool",
}
_HARMONY_TOOL_ALIASES_REVERSE = {v: k for k, v in _HARMONY_TOOL_ALIASES.items()}


def _is_harmony_model(model: str) -> bool:
    """True for gpt-oss / harmony-format models, which have built-in tool names."""
    return "gpt-oss" in (model or "").lower()


def _alias_harmony_tools(tools: Optional[List[Dict]], model: str) -> Optional[List[Dict]]:
    """Rename tools that collide with harmony built-ins. Returns a copy."""
    if not tools or not _is_harmony_model(model):
        return tools
    out = []
    for t in tools:
        fn = t.get("function") or {}
        alias = _HARMONY_TOOL_ALIASES.get(fn.get("name"))
        if alias:
            t = copy.deepcopy(t)
            t["function"]["name"] = alias
        out.append(t)
    return out


def _unalias_harmony_tool_name(name: str, model: str) -> str:
    """Map an aliased tool name in a model response back to the real name."""
    if not _is_harmony_model(model):
        return name
    return _HARMONY_TOOL_ALIASES_REVERSE.get(name, name)


def _scrub_openai_chat_tool_reasoning(payload: Dict, target_url: str, model: str) -> None:
    if not payload.get("tools"):
        return
    if not _is_openai_hosted_chat_url(target_url):
        return
    version = _openai_gpt_version(model)
    if version == (5, 0) or version[0] >= 6:
        # GPT-5.0 and GPT-6.x reject literal "none" alongside tools; drop the field.
        payload.pop("reasoning_effort", None)
    elif version[0] >= 5:
        payload["reasoning_effort"] = "none"


def _apply_deepseek_v4_reasoning_defaults(
    payload: Dict,
    target_url: str,
    model: str,
    thinking_mode: Optional[str] = None,
) -> None:
    """Apply DeepSeek V4 reasoning defaults without overriding an explicit toggle."""
    if not _host_match(target_url, "deepseek.com"):
        return
    if not re.search(
        r"(?:^|[/_-])deepseek-v4(?:[-_/]|$)",
        str(model or ""),
        re.IGNORECASE,
    ):
        return
    if _normalize_thinking_mode(thinking_mode) == "off":
        payload["thinking"] = {"type": "disabled"}
        payload["reasoning_effort"] = "none"
        return
    payload.setdefault("thinking", {"type": "enabled"})
    payload.setdefault("reasoning_effort", _DEEPSEEK_REASONING_EFFORT)


def _normalize_chatgpt_subscription_url(url: str) -> str:
    base = (url or "").strip().rstrip("/")
    if base.endswith("/responses"):
        return base
    return base + "/responses"


def _message_content_as_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                if part:
                    parts.append(str(part))
                continue
            if isinstance(part.get("text"), str):
                parts.append(part["text"])
                continue
            if isinstance(part.get("content"), str):
                parts.append(part["content"])
        return "\n".join(parts)
    return "" if content is None else str(content)


def _chatgpt_subscription_instructions(messages: List[Dict]) -> str:
    instructions = [
        _message_content_as_text(msg.get("content")).strip()
        for msg in messages or []
        if (msg.get("role") or "") == "system"
    ]
    instructions = [part for part in instructions if part]
    if instructions:
        return "\n\n".join(instructions)
    return "You are a helpful AI assistant."


# Provider-native agentic surfaces that must never be sent on the ChatGPT
# Subscription route. ChatGPT provides model inference only; Odysseus is the
# only agent (planning, tool selection/execution, filesystem, shell, browser,
# MCP). Odysseus' own text tool protocol travels inside ``instructions``/``input``.
CHATGPT_FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "web_search",
    "web_search_preview",
    "file_search",
    "computer",
    "computer_use",
    "computer_use_preview",
    "shell",
    "local_shell",
    "code_interpreter",
    "image_generation",
    "mcp",
    "function",
    "functions",
    "include",
    "previous_response_id",
    "background",
})


def _build_chatgpt_responses_payload(
    model: str,
    messages: List[Dict],
    temperature: float,
    max_tokens: int,
    *,
    stream: bool = False,
    tools: Optional[List[Dict]] = None,
    reasoning_effort: Optional[str] = None,
    **_ignored,
) -> Dict:
    """Build the ChatGPT/Codex Responses request: model inference only.

    ``tools`` (and any other provider-native tool declaration) is accepted for
    signature compatibility with the other transports and deliberately
    discarded. See :data:`CHATGPT_FORBIDDEN_PAYLOAD_KEYS`.
    """
    from src.chatgpt_subscription import build_responses_input

    del tools, _ignored
    conversation = [msg for msg in (messages or []) if (msg.get("role") or "") != "system"]
    payload: Dict = {
        "model": model,
        "instructions": _chatgpt_subscription_instructions(messages),
        "input": build_responses_input(conversation),
        "stream": stream,
        "store": False,
    }
    # ChatGPT plan Responses requests reject temperature for every model.
    # The common caller still passes its preset value, but this provider must
    # omit the field even for model names outside the known reasoning families.
    # ChatGPT Subscription Codex API does not support max_output_tokens —
    # passing it returns HTTP 400 "Unsupported parameter: max_output_tokens".
    # Do not include it in the payload.
    if reasoning_effort and str(reasoning_effort).strip().lower() not in {"", "default"}:
        payload["reasoning"] = {"effort": str(reasoning_effort).strip().lower()}
    return _strip_chatgpt_native_tool_surfaces(payload)


CHATGPT_ALLOWED_PAYLOAD_KEYS = frozenset({
    "model", "instructions", "input", "stream", "store", "temperature", "reasoning",
})


def _strip_chatgpt_native_tool_surfaces(payload: Dict) -> Dict:
    """Only explicitly approved inference fields may cross this boundary."""
    return {key: value for key, value in payload.items() if key in CHATGPT_ALLOWED_PAYLOAD_KEYS}


def _chatgpt_safe_error(message: str, headers: Dict) -> str:
    """Upstream diagnostics must never echo the request bearer to the UI."""
    result = str(message)
    for key, value in (headers or {}).items():
        if key.lower() in {"authorization", "x-api-key"} and value:
            secret = str(value).removeprefix("Bearer ")
            result = result.replace(str(value), "[redacted]").replace(secret, "[redacted]")
    return result


def _format_chatgpt_subscription_error(status_code: int, text: str) -> str:
    if status_code in (401, 403):
        return "ChatGPT Subscription credentials expired or were rejected. Reconnect the provider."
    if status_code == 429:
        return "ChatGPT Subscription quota or rate limit was reached. Retry after the upstream limit resets."
    return _format_upstream_error(status_code, text, "https://chatgpt.com/backend-api/codex")


def _format_upstream_error(status: int, body: bytes | str, url: str) -> str:
    """Turn an upstream HTTP error into a user-readable sentence.

    Auth failures (401/403) become 'xAI rejected the API key' etc., so the UI
    stops showing raw JSON like '{"error":{"message":"User not found."}}'.
    """
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8", errors="replace")
        except Exception:
            body = str(body)
    provider = _provider_label(url)
    # Try to pull a message out of the body
    detail = ""
    try:
        j = json.loads(body) if body else {}
        if isinstance(j, dict):
            err = j.get("error") or j
            if isinstance(err, dict):
                detail = (err.get("message") or err.get("detail") or "").strip()
            elif isinstance(err, str):
                detail = err.strip()
    except Exception:
        detail = (body or "").strip()[:240]

    if status in (401, 403):
        msg = f"{provider} rejected the API key"
        if status == 403:
            msg = f"{provider} denied access (403)"
        if detail:
            msg += f" — {detail}"
        msg += ". Check Model Endpoints → {} and re-paste the key.".format(provider)
        return msg
    if status == 404:
        return f"{provider} returned 404 — check the base URL and model name." + (f" ({detail})" if detail else "")
    if status == 429:
        return f"{provider} rate-limited the request (429)." + (f" {detail}" if detail else "")
    if status >= 500:
        return f"{provider} is having an outage (HTTP {status})." + (f" {detail}" if detail else "")
    return f"{provider} returned HTTP {status}" + (f": {detail}" if detail else "")

# Models that require max_completion_tokens instead of max_tokens
_MAX_COMPLETION_TOKENS_MODELS = {"o1", "o3", "o4", "gpt-4.5", "gpt-5", "gpt-6"}

def _uses_max_completion_tokens(model: str) -> bool:
    """Check if a model requires max_completion_tokens instead of max_tokens."""
    if not model:
        return False
    m = model.lower()
    return any(m.startswith(p) or f"/{p}" in m for p in _MAX_COMPLETION_TOKENS_MODELS)

# OpenAI reasoning models (o1, o3, o4, gpt-5, gpt-6) only accept the default
# temperature. Sending any explicit value — even 0.0 — returns HTTP 400
# ("Only the default (1) value is supported"). That otherwise breaks chat when a
# preset sets a non-default temperature, and makes endpoint probing report a
# perfectly good model as failing. For these models we omit the field and let
# the API use its required default. (gpt-4.5 is intentionally excluded — it is
# not a reasoning model and accepts temperature normally.)
_FIXED_TEMPERATURE_MODELS = ("o1", "o3", "o4", "gpt-5", "gpt-6", "kimi-for-coding")

def _restricts_temperature(model: str) -> bool:
    """Check if a model rejects any non-default temperature."""
    if not model:
        return False
    m = model.lower()
    return any(m.startswith(p) or f"/{p}" in m for p in _FIXED_TEMPERATURE_MODELS)


# The official Moonshot API fixes temperature at 1.0 in thinking mode and 0.6
# when thinking is explicitly disabled for Kimi K2.5/K2.6. Any other explicit
# value returns HTTP 400. Odysseus does not currently send the `thinking` mode
# control, so omit temperature and let Moonshot use its default thinking mode.
# Keep the gate provider-specific: self-hosted Kimi deployments may accept
# custom sampling values, and older Moonshot models have different defaults.
def _moonshot_rejects_custom_temperature(provider: str, model: str) -> bool:
    """Check if the official Moonshot API fixes temperature for this model."""
    if provider != "moonshot" or not isinstance(model, str):
        return False
    model_id = model.lower().rsplit("/", 1)[-1]
    return bool(re.match(r"^kimi-k2\.(?:5|6)(?:$|[-_:])", model_id))


def _omit_temperature(provider: str, model: str) -> bool:
    """Check if a request should use the provider's default temperature."""
    return _restricts_temperature(model) or _moonshot_rejects_custom_temperature(
        provider, model
    )


# `claude-<family>-<major>[-<minor>]`, or a bare family name behind a proxy
# prefix. The lookbehind keeps `octopus-4-8` from reading as Opus. Both version
# parts are capped at two digits so a snapshot date is never read as a version:
# `claude-opus-4-20250514` is 4.0, and version-first ids such as
# `claude-3-opus-20240229` do not match at all.
_ANTHROPIC_VERSION_RE = re.compile(
    r"(?<![a-z])(?:claude[-_][a-z]+|opus|sonnet|haiku|fable|mythos)"
    r"[-_]?(\d{1,2})(?!\d)(?:[-_.](\d{1,2})(?!\d))?"
)


def _anthropic_version(model: str) -> Tuple[int, int]:
    """Return (major, minor) for a family-first Claude id, or (0, 0)."""
    match = _ANTHROPIC_VERSION_RE.search(model.lower()) if isinstance(model, str) else None
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2) or 0))


def _anthropic_rejects_temperature(model: str) -> bool:
    """Claude 4.7 and later, in every family, answer HTTP 400 to `temperature`."""
    return _anthropic_version(model) >= (4, 7)


def _anthropic_thinks_by_default(model: str) -> bool:
    """Claude 5 thinks unless told otherwise, and some models always do.

    Thinking is spent from `max_tokens`, so a limit sized for the visible answer
    can run out before the answer starts.
    """
    return _anthropic_version(model) >= (5, 0)


# Room added for thinking when a limit was sized for the visible answer alone.
_ANTHROPIC_THINKING_RESERVE = 4096
# Largest `max_tokens` every Claude 5 model accepts.
_ANTHROPIC_MAX_OUTPUT_TOKENS = 128000

# Reasoning effort level sent to Mistral thinking-capable models. Mistral's
# API accepts "high", "medium", "low", "none" — see
# https://docs.mistral.ai/capabilities/reasoning/. Override via env var
# ODYSSEUS_MISTRAL_REASONING_EFFORT (e.g. set to "medium" for cheaper chat).
_MISTRAL_REASONING_EFFORT = os.getenv("ODYSSEUS_MISTRAL_REASONING_EFFORT", "high")

# DeepSeek V4 defaults complex agent requests to maximum reasoning. Keep the
# normal TUI/agent path explicit and overridable for operators who want max.
_DEEPSEEK_REASONING_EFFORT = os.getenv(
    "ODYSSEUS_DEEPSEEK_REASONING_EFFORT", "high"
).strip().lower()
if _DEEPSEEK_REASONING_EFFORT not in {"high", "max"}:
    _DEEPSEEK_REASONING_EFFORT = "high"

# Models that support structured thinking — may output </think> without opening tag
_THINKING_MODEL_PATTERNS = (
    "qwen3", "qwen4", "qwq", "ajax", "deepseek-r1", "deepseek-reasoner", "deepseek-v4",
    "minimax", "m2-reap", "gemma", "stepfun", "step-3", "step3",
    "magistral", "mistral-small", "mistral-medium",
)

def _supports_thinking(model: str) -> bool:
    """Check if model supports structured thinking output."""
    if not model:
        return False
    m = model.lower()
    return any(p in m for p in _THINKING_MODEL_PATTERNS)

def _normalize_mistral_content(content):
    """Mistral returns content as a structured array when reasoning is on:
        [{"type": "thinking", "thinking": [{"type": "text", "text": "..."}], "closed": true},
         {"type": "text", "text": "...final answer..."}]
    Convert to (text, thinking) tuple of plain strings. Pass through strings
    unchanged so non-Mistral OpenAI-compat endpoints are unaffected.
    """
    if isinstance(content, str):
        return content, ""
    if not isinstance(content, list):
        return "", ""
    text_parts = []
    thinking_parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            t = block.get("text", "")
            if t:
                text_parts.append(t)
        elif btype == "thinking":
            inner = block.get("thinking", [])
            if isinstance(inner, list):
                for tb in inner:
                    if isinstance(tb, dict) and tb.get("text"):
                        thinking_parts.append(tb["text"])
            elif isinstance(inner, str):
                thinking_parts.append(inner)
    return "".join(text_parts), "".join(thinking_parts)


def _convert_openai_content_to_anthropic(content):
    """Convert OpenAI multimodal content blocks to Anthropic format.

    Converts image_url blocks (data URI) → Anthropic image blocks.
    Passes text blocks through unchanged.
    """
    if not isinstance(content, list):
        return content
    converted = []
    for block in content:
        if not isinstance(block, dict):
            converted.append(block)
            continue
        if block.get("type") == "image_url":
            url = (block.get("image_url") or {}).get("url", "")
            # Parse data URI: data:image/<fmt>;base64,<data>
            if url.startswith("data:"):
                try:
                    header, b64_data = url.split(",", 1)
                    media_type = header.split(";")[0].replace("data:", "")
                except (ValueError, IndexError):
                    continue
                converted.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": b64_data,
                    },
                })
            else:
                # External URL — use Anthropic's URL source
                converted.append({
                    "type": "image",
                    "source": {"type": "url", "url": url},
                })
        elif block.get("type") == "text":
            converted.append(block)
        else:
            converted.append(block)
    return converted


def _build_anthropic_payload(model, messages, temperature, max_tokens, stream=False, tools=None,
                             thinking_mode=None):
    """Convert OpenAI-style messages to Anthropic format."""
    system_parts = []
    chat_messages = []
    for m in messages:
        if m.get("role") == "system":
            system_parts.append(m.get("content") or "")
        elif m.get("role") == "tool":
            # Parallel results belong to one user turn immediately after the
            # assistant tool_use batch. Keep ordinary user text separate.
            result = {
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id", ""),
                "content": m.get("content", ""),
            }
            previous = chat_messages[-1] if chat_messages else {}
            blocks = previous.get("content")
            if (
                previous.get("role") == "user"
                and isinstance(blocks, list)
                and blocks
                and all(isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks)
            ):
                blocks.append(result)
            else:
                chat_messages.append({"role": "user", "content": [result]})
        elif m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            # Convert OpenAI assistant tool_calls to Anthropic format
            content = []
            if m.get("content"):
                content.append({"type": "text", "text": m["content"]})
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                args_str = fn.get("arguments") or "{}"
                try:
                    args = json.loads(args_str) if isinstance(args_str, str) else args_str
                except (json.JSONDecodeError, TypeError):
                    args = {}
                content.append({
                    "type": "tool_use",
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "input": args,
                })
            chat_messages.append({"role": "assistant", "content": content})
        else:
            # Convert multimodal content (image_url → image) for Anthropic
            content = _convert_openai_content_to_anthropic(m["content"])
            chat_messages.append({"role": m["role"], "content": content})
    # Anthropic only accepts temperature in [0.0, 1.0] and 400s on anything above
    # 1.0. Clamp here (in the Anthropic builder only) so presets/sliders that use
    # the wider OpenAI 0.0-2.0 range — e.g. the shipped "Nietzsche" preset at 1.2
    # — don't hard-break every Claude request. OpenAI's own path is left untouched.
    if temperature is not None:
        temperature = max(0.0, min(temperature, 1.0))
    thinks = _anthropic_thinks_by_default(model)
    if not max_tokens or max_tokens <= 0:
        max_tokens = LLMConfig.DEFAULT_MAX_TOKENS if thinks else 4096
    elif thinks and (thinking_mode == "off" or not stream):
        # Titles, labels, search queries and probes pass limits as small as 5.
        # A streamed chat limit is the user's own setting and is sent unchanged.
        max_tokens = min(max_tokens + _ANTHROPIC_THINKING_RESERVE, _ANTHROPIC_MAX_OUTPUT_TOKENS)
    payload = {
        "model": model,
        "messages": chat_messages,
        "max_tokens": max_tokens,
    }
    if thinks and thinking_mode == "off":
        # Most Claude 5 models reject `thinking: disabled`; low effort is the
        # closest request that all of them accept.
        payload["output_config"] = {"effort": "low"}
    if not _anthropic_rejects_temperature(model):
        payload["temperature"] = temperature
    if system_parts:
        system_text = "\n\n".join(system_parts)
        # Send `system` as a structured text block so we can attach a prompt-cache
        # breakpoint. The agent loop re-sends this same large prefix every round;
        # caching it makes Anthropic re-read it from cache (~90% cheaper, lower TTFB)
        # instead of re-billing it. Skip caching tiny one-off prompts, where the
        # cache-WRITE premium wouldn't pay back (no reuse). Presence of `tools`
        # means an agentic/multi-round call, where the prefix is always reused.
        system_block = {"type": "text", "text": system_text}
        if tools or len(system_text) > 4000:
            system_block["cache_control"] = {"type": "ephemeral"}
        payload["system"] = [system_block]
    if stream:
        payload["stream"] = True
    # Convert OpenAI-format tools to Anthropic format
    if tools:
        anthropic_tools = []
        for t in tools:
            if t.get("type") == "function":
                fn = t["function"]
                anthropic_tools.append({
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                })
        if anthropic_tools:
            # Cache the tool schemas too — they're stable for the whole agent run.
            # The breakpoint caches all tool defs preceding it in the request.
            anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
            payload["tools"] = anthropic_tools
    return payload

def _build_anthropic_headers(headers):
    """Convert Bearer auth to x-api-key for Anthropic."""
    h = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
    if headers:
        for k, v in headers.items():
            if k.lower() == "authorization" and isinstance(v, str) and v.startswith("Bearer "):
                h["x-api-key"] = v[7:]
            else:
                h[k] = v
    return h

def _parse_anthropic_response(data: dict) -> str:
    """Extract text from an Anthropic response.

    The Messages API `content` is an array that can hold more than one text
    block (e.g. text split around a tool_use block, or citation-segmented
    text). Concatenate them all instead of returning only the first, which
    silently dropped the rest of the reply.
    """
    return "".join(
        block.get("text", "")
        for block in data.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


def _anthropic_reply_text(data: dict) -> str:
    """Return the reply text, or raise when the model stopped before writing any.

    Both cases are HTTP 200, so returning "" would pass a failure off as an answer.
    """
    text = _parse_anthropic_response(data)
    if not text:
        reason = data.get("stop_reason")
        if reason == "max_tokens":
            raise _FallbackIneligibleHTTPException(
                502, "The model used its whole output limit before answering. Increase the output limit.",
            )
        if reason == "refusal":
            raise _FallbackIneligibleHTTPException(502, "The model declined to answer this request.")
    return text


def _as_content_blocks(content) -> List[Dict]:
    """Coerce a message `content` into a list of content blocks.

    A list (multimodal: text + image parts) passes through; a non-empty string
    becomes a single text block; None/empty yields no blocks. Used when merging
    consecutive user messages so multimodal content isn't str()-ed away.
    """
    if isinstance(content, list):
        return content
    if content:
        return [{"type": "text", "text": str(content)}]
    return []


def _is_untrusted_context_content(content) -> bool:
    if isinstance(content, str):
        return (
            content.startswith("UNTRUSTED SOURCE DATA\n")
            or "<<<UNTRUSTED_SOURCE_DATA>>>" in content
        )
    if isinstance(content, list):
        return any(
            isinstance(block, dict)
            and block.get("type") == "text"
            and _is_untrusted_context_content(block.get("text") or "")
            for block in content
        )
    return False


# Some providers reject consecutive user messages.  When Odysseus injects
# reference/search context as a user-scoped untrusted block immediately before
# the real user request, we need a minimal assistant turn between them.  This
# must not be natural language: visible acknowledgements have leaked back as
# final answers ("Reference context received.").  U+2063 is an invisible
# separator, so even if a weak model parrots it, the user does not see a fake
# answer.
_REFERENCE_CONTEXT_BOUNDARY = "\u2063"


def _sanitize_llm_messages(messages: List[Dict]) -> List[Dict]:
    """Strip Odysseus-only metadata before sending messages to providers.

    Per the OpenAI chat format: user/system messages must have content; a tool
    message needs content + tool_call_id; an assistant message may carry content,
    tool_calls, or both. The old guard required content on every message, which
    dropped a valid assistant message that has only tool_calls — e.g. the
    follow-up message _append_tool_results builds for a no-prose native tool call
    (content=None, since Gemini/Ollama reject tool_calls alongside ""). Dropping
    it leaves the tool result dangling and breaks the next round.
    """
    allowed = {"role", "content", "name", "tool_call_id", "tool_calls", "function_call", "reasoning_content"}
    cleaned = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        item = {k: v for k, v in msg.items() if k in allowed and v is not None}
        role = item.get("role")
        if not role:
            continue
        metadata = msg.get("metadata")
        if role == "system" and isinstance(metadata, dict) and metadata.get("trusted") is False:
            # Summaries and research reports hold text from outside.
            role = "user"
            item = {"role": role, "content": untrusted_context_message(
                str(metadata.get("source") or "context"), item.get("content"))["content"]}
        if role == "assistant":
            if "tool_calls" in item and not isinstance(item["tool_calls"], list):
                item.pop("tool_calls")
            # Re-add an explicit content=None when the message is tool-calls-only
            # (the None was stripped above) so the provider gets the spec-correct
            # `content: null`, not an omitted key.
            if "content" not in item and item.get("tool_calls"):
                item["content"] = None
            if "content" in item or item.get("tool_calls"):
                cleaned.append(item)
        elif role == "tool":
            if "content" in item and "tool_call_id" in item:
                cleaned.append(item)
        elif "content" in item:
            cleaned.append(item)

    # Repair tool-call adjacency before sending to any OpenAI-compatible
    # provider. Trimming/compaction/retries can leave `role:"tool"` messages
    # without their immediately-preceding assistant `tool_calls` parent, which
    # DeepSeek rejects with:
    # "Messages with role 'tool' must be a response to a preceding message with
    # 'tool_calls'". Also strip unanswered assistant tool_calls; some providers
    # reject those as incomplete conversations.
    repaired: List[Dict] = []
    i = 0
    while i < len(cleaned):
        msg = cleaned[i]
        role = msg.get("role")

        if role == "tool":
            # Orphan tool result. There is no valid assistant tool_calls parent
            # immediately before this batch, so it cannot be sent.
            logger.debug("Dropping orphan tool message before provider request")
            i += 1
            continue

        tool_calls = msg.get("tool_calls") if role == "assistant" else None
        if not tool_calls:
            repaired.append(msg)
            i += 1
            continue

        call_ids = [
            str(tc.get("id"))
            for tc in tool_calls
            if isinstance(tc, dict) and tc.get("id")
        ]
        # Ambiguous identities may describe effects that already happened.
        # Refuse the request instead of silently erasing their observations.
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("Duplicate native tool-call IDs in assistant batch")
        expected = set(call_ids)
        answered_ids = []
        tool_batch = []
        j = i + 1
        while j < len(cleaned) and cleaned[j].get("role") == "tool":
            tid = str(cleaned[j].get("tool_call_id") or "")
            if tid in expected and tid not in answered_ids:
                answered_ids.append(tid)
                tool_batch.append(cleaned[j])
            else:
                logger.debug("Dropping unmatched/duplicate tool message before provider request")
            j += 1

        if not tool_batch:
            plain = {k: v for k, v in msg.items() if k != "tool_calls"}
            content = plain.get("content")
            if (isinstance(content, str) and content.strip()) or (isinstance(content, list) and content):
                repaired.append(plain)
            else:
                logger.debug("Dropping unanswered assistant tool_calls before provider request")
            i = j
            continue

        answered = set(answered_ids)
        pruned_calls = [
            tc for tc in tool_calls
            if isinstance(tc, dict) and str(tc.get("id")) in answered
        ]
        fixed = dict(msg)
        fixed["tool_calls"] = pruned_calls
        if "content" not in fixed:
            fixed["content"] = None
        repaired.append(fixed)
        repaired.extend(tool_batch)
        if len(pruned_calls) != len(tool_calls):
            logger.debug("Pruned unanswered assistant tool_calls before provider request")
        i = j

    # Merge consecutive user messages to satisfy strict role alternation
    # requirements after invalid tool-call fragments have been removed.
    merged: List[Dict] = []
    for item in repaired:
        if not merged:
            merged.append(item)
            continue

        last = merged[-1]
        if last.get("role") == "user" and item.get("role") == "user":
            if _is_untrusted_context_content(last.get("content")):
                merged.append({"role": "assistant", "content": _REFERENCE_CONTEXT_BOUNDARY})
                merged.append(item)
                continue
            last_copy = dict(last)
            lc = last_copy.get("content")
            ic = item.get("content")
            if isinstance(lc, list) or isinstance(ic, list):
                # Preserve multimodal content blocks (e.g. an image part) by
                # concatenating the block lists. str()-ing a list turned an
                # image message into its Python repr and dropped the image.
                merged_blocks = _as_content_blocks(lc) + _as_content_blocks(ic)
                if merged_blocks:
                    last_copy["content"] = merged_blocks
                else:
                    last_copy.pop("content", None)
            else:
                last_str = str(lc) if lc is not None else ""
                item_str = str(ic) if ic is not None else ""
                new_content = "\n\n".join(part for part in (last_str, item_str) if part)
                if new_content:
                    last_copy["content"] = new_content
                else:
                    last_copy.pop("content", None)
            merged[-1] = last_copy
        else:
            merged.append(item)

    return merged


def _normalize_anthropic_url(url: str) -> str:
    """Ensure Anthropic URL points to /v1/messages."""
    url = url.rstrip("/")
    if url.endswith("/v1/messages"):
        return url
    if url.endswith("/v1"):
        return url + "/messages"
    return url + "/v1/messages"


def _model_list_base(url: str) -> str:
    """Normalize model/chat URLs to the configured endpoint base."""
    base = (url or "").strip().rstrip("/")
    for suffix in ("/models", "/chat/completions", "/completions", "/v1/messages", "/responses"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    for suffix in ("/chat", "/tags", "/generate"):
        if base.endswith("/api" + suffix):
            base = base[: -len(suffix)].rstrip("/")
    return base


def _parse_model_cache(raw) -> List[str]:
    if not raw:
        return []
    try:
        models = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(models, list):
        return []
    out = []
    seen = set()
    for item in models:
        mid = str(item or "").strip()
        if not mid or mid in seen:
            continue
        out.append(mid)
        seen.add(mid)
    return out


def _configured_cached_model_ids(
    endpoint_url: str,
    *,
    owner: Optional[str] = None,
    endpoint_id: Optional[str] = None,
) -> List[str]:
    """Return cached models for a configured endpoint matching endpoint_url."""
    target = _model_list_base(endpoint_url)
    if not target:
        return []
    try:
        from src.database import SessionLocal, ModelEndpoint
    except Exception:
        return []
    db = SessionLocal()
    try:
        q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
        if endpoint_id:
            q = q.filter(ModelEndpoint.id == endpoint_id)
        if owner:
            from src.auth_helpers import owner_filter
            q = owner_filter(q, ModelEndpoint, owner)
        rows = q.all()
        for ep in rows:
            if _model_list_base(getattr(ep, "base_url", "")) != target:
                continue
            models = _parse_model_cache(getattr(ep, "cached_models", None) or getattr(ep, "models", None))
            if not models:
                continue
            hidden = set(_parse_model_cache(getattr(ep, "hidden_models", None)))
            return [m for m in models if m not in hidden]
    except Exception:
        return []
    finally:
        try:
            db.close()
        except Exception:
            pass
    return []


def list_model_ids(
    base_chat_url: str,
    timeout: int = LLMConfig.DEFAULT_TIMEOUT,
    headers: Optional[Dict] = None,
    *,
    owner: Optional[str] = None,
    endpoint_id: Optional[str] = None,
) -> List[str]:
    """List available model IDs from an endpoint."""
    cached = _configured_cached_model_ids(base_chat_url, owner=owner, endpoint_id=endpoint_id)
    if cached:
        return cached
    provider = _detect_provider(base_chat_url)
    if provider == "anthropic":
        return list(ANTHROPIC_MODELS)
    try:
        h = {}
        if headers:
            h.update(headers)
        if provider == "ollama":
            models_url = _ollama_api_root(base_chat_url) + "/tags"
        else:
            from src.endpoint_resolver import build_models_url

            models_url = build_models_url(base_chat_url)
        r = httpx_get_kimi_aware(models_url, h, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        # Some OpenAI-compatible APIs (e.g. Together) return a bare list here.
        items = data if isinstance(data, list) else (data.get("data") or [])
        model_ids = hide_bare_model([m.get("id") for m in items if isinstance(m, dict) and m.get("id")])
        if not model_ids and isinstance(data, dict):
            model_ids = [
                m.get("name") or m.get("model")
                for m in (data.get("models") or [])
                if m.get("name") or m.get("model")
            ]
        return model_ids
    except Exception:
        try:
            if ":11434" in base_chat_url or "ollama" in base_chat_url.lower():
                from src.endpoint_resolver import is_known_model_host
                from src.url_safety import safe_httpx_request
                root = base_chat_url.replace("/v1/chat/completions", "").replace("/chat/completions", "").rstrip("/")
                r = safe_httpx_request(
                    "GET",
                    root + "/api/tags",
                    block_private=_model_endpoint_block_private(),
                    private_hosts=is_known_model_host,
                    follow_redirects=False,
                    httpx_module=httpx,
                    timeout=timeout,
                )
                r.raise_for_status()
                return [m.get("name") or m.get("model") for m in (r.json().get("models") or []) if m.get("name") or m.get("model")]
        except Exception as e:
            logger.warning("Failed to fetch model list from configured endpoint", exc_info=e)
        return []

def normalize_model_id(
    endpoint_url: str,
    requested: str,
    timeout: int = LLMConfig.DEFAULT_TIMEOUT,
    *,
    owner: Optional[str] = None,
    endpoint_id: Optional[str] = None,
) -> Optional[str]:
    """Normalize a model ID to match available models."""
    avail = list_model_ids(endpoint_url, timeout, owner=owner, endpoint_id=endpoint_id)
    if not avail:
        return None
    if requested in avail:
        return requested
    import os as _os
    req_base = _os.path.basename(requested.rstrip("/"))
    for a in avail:
        if _os.path.basename(a.rstrip("/")) == req_base:
            return a
    return None


def _apply_explicit_nonstream_reasoning_effort(
    payload: Dict, reasoning_effort: Optional[str]
) -> None:
    """Apply explicit effort to an OpenAI-compatible non-streaming request.

    No explicit effort preserves existing provider-specific defaults.
    Native Ollama, Anthropic and ChatGPT Responses use separate builders.
    """
    effort = str(reasoning_effort or "").strip().lower()
    if effort and effort != "default":
        payload["reasoning_effort"] = effort


def _nonstream_openai_response_text(msg: Dict) -> str:
    """Return only visible answer text from non-streaming messages."""
    from src.text_helpers import strip_think

    content = msg.get("content")
    if isinstance(content, list):
        content, _ = _normalize_mistral_content(content)
    return strip_think(content, prompt_echo=False) if isinstance(content, str) else ""


def llm_call(url: str, model: str, messages: List[Dict], temperature: Optional[float] = None,
             max_tokens: int = LLMConfig.DEFAULT_MAX_TOKENS, headers: Optional[Dict] = None,
             timeout: int = LLMConfig.DEFAULT_TIMEOUT, prompt_type: Optional[str] = None,
             thinking_mode: Optional[str] = None,
             reasoning_effort: Optional[str] = None) -> str:
    """Synchronous LLM call with optional prompt type enhancement."""
    temperature = model_customization.resolve_temperature(url, model, temperature)
    h = _provider_headers(_detect_provider(url))
    # Tolerate headers that arrive as a JSON string (some sessions stored them
    # double-encoded) — otherwise h.update() throws "dictionary update sequence
    # element #0 has length 1; 2 is required".
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except Exception:
            headers = None
    if isinstance(headers, dict):
        h.update(headers)

    messages_copy = _sanitize_llm_messages(messages)

    # Consolidate multiple system messages into one at the start.
    sys_parts = []
    non_sys = []
    for m in messages_copy:
        if m.get("role") == "system":
            sys_parts.append(m.get('content') or '')
        else:
            non_sys.append(m)
    if sys_parts:
        messages_copy = [{"role": "system", "content": "\n\n".join(sys_parts)}] + non_sys
    else:
        messages_copy = non_sys

    max_tokens = _default_output_budget(url, model, max_tokens)
    provider = _detect_provider(url)
    if _must_identify_ollama(url, model, thinking_mode):
        _identify_ollama(url)
    cache_key = _get_cache_key(
        url, model, messages_copy, temperature, max_tokens, headers=headers,
        thinking_mode=thinking_mode, reasoning_effort=reasoning_effort,
        **_sampling_cache_kwargs(url, model),
    )
    cached_response = _get_cached_response(cache_key)
    if cached_response:
        logger.debug(f"Returning cached response for key: {cache_key}")
        return cached_response

    cached_effort_none = False
    if provider == "anthropic":
        target_url = _normalize_anthropic_url(url)
        h = _build_anthropic_headers(headers)
        payload = _build_anthropic_payload(
            model, messages_copy, temperature, max_tokens, thinking_mode=thinking_mode,
        )
    elif provider == "ollama":
        target_url = _normalize_ollama_url(url)
        payload = _build_ollama_payload(
            model, messages_copy, temperature, max_tokens,
            stream=False, num_ctx=get_context_length(url, model),
        )
        _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
        model_customization.apply_sampling(payload, url, model)
    else:
        target_url = _normalize_openai_chat_url(url)
        if provider == "copilot":
            from src.copilot import apply_request_headers
            apply_request_headers(h, messages_copy)
        payload = {
            "model": model,
            "messages": messages_copy,
            "temperature": temperature,
        }
        if _omit_temperature(provider, model):
            payload.pop("temperature", None)
        if max_tokens and max_tokens > 0:
            tok_key = "max_completion_tokens" if _uses_max_completion_tokens(model) else "max_tokens"
            payload[tok_key] = max_tokens
        _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
        model_customization.apply_sampling(payload, url, model)
        _apply_local_generation_stability(payload, target_url, model)
        cached_effort_none = _apply_local_qwen_thinking_mode(
            payload, target_url, model, thinking_mode
        )
        _apply_hosted_thinking_mode(payload, provider, model, thinking_mode, target_url)
        _apply_deepseek_v4_reasoning_defaults(
            payload, target_url, model, thinking_mode
        )
        if provider == "mistral" and _supports_thinking(model):
            payload["reasoning_effort"] = _MISTRAL_REASONING_EFFORT
            cached_effort_none = False
        _apply_explicit_nonstream_reasoning_effort(payload, reasoning_effort)
        if str(reasoning_effort or "").strip().lower() not in {"", "default"}:
            cached_effort_none = False
    try:
        note_model_activity(target_url, model)
        r = httpx_post_kimi_aware(target_url, h, json=payload, timeout=timeout)
    except Exception as e:
        raise HTTPException(502, f"POST {target_url} failed: {e}")
    if (
        r.status_code in (400, 500)
        and provider not in ("anthropic", "ollama")
        and is_local_endpoint(target_url)
    ):
        if _local_thinking_effort_conflict(r.text, payload, model, target_url):
            payload["reasoning_effort"] = "none"
            try:
                r = httpx_post_kimi_aware(target_url, h, json=payload, timeout=timeout)
            except Exception as e:
                raise HTTPException(502, f"POST {target_url} failed: {e}")
        elif _local_rejected_cached_effort_none(
            r.text, payload, model, target_url, injected_from_cache=cached_effort_none
        ):
            payload.pop("reasoning_effort", None)
            try:
                r = httpx_post_kimi_aware(target_url, h, json=payload, timeout=timeout)
            except Exception as e:
                raise HTTPException(502, f"POST {target_url} failed: {e}")
    if not r.is_success:
        raise HTTPException(502, f"Upstream {target_url} -> {r.status_code}: {r.text}")
    data = r.json()
    try:
        if provider == "anthropic":
            response = _anthropic_reply_text(data)
        elif provider == "ollama":
            response = _parse_ollama_response(data)
        else:
            response = _nonstream_openai_response_text(data["choices"][0]["message"])
        _set_cached_response(cache_key, response)
        return response
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, f"Unexpected schema from {target_url}: {str(data)[:400]}")


def _candidate_is_configured(candidate) -> bool:
    return bool(
        isinstance(candidate, (tuple, list))
        and len(candidate) == 3
        and isinstance(candidate[0], str)
        and candidate[0].strip()
        and isinstance(candidate[1], str)
        and candidate[1].strip()
    )


def _safe_route_descriptor(value) -> dict:
    value = value if isinstance(value, dict) else {}
    endpoint_id = value.get("endpoint_id")
    endpoint_label = value.get("endpoint_label")
    endpoint_cost_tracked = value.get("endpoint_cost_tracked")
    return {
        "endpoint_id": endpoint_id if isinstance(endpoint_id, str) and endpoint_id else None,
        "endpoint_label": (
            endpoint_label
            if isinstance(endpoint_label, str) and endpoint_label.strip()
            else "Selected route"
        ),
        "endpoint_cost_tracked": (
            endpoint_cost_tracked
            if isinstance(endpoint_cost_tracked, bool)
            else None
        ),
    }


def _dedupe_model_candidates_with_descriptors(candidates, descriptors=None):
    """Dedupe routes and their parallel non-secret descriptors together."""

    seen = []
    out = []
    out_descriptors = []
    descriptors = list(descriptors or [])
    for index, candidate in enumerate(candidates or []):
        if not _candidate_is_configured(candidate):
            continue
        route = (candidate[0], candidate[1], candidate[2] or {})
        if any(route == prior for prior in seen):
            continue
        seen.append(route)
        out.append(candidate)
        raw_descriptor = descriptors[index] if index < len(descriptors) else {}
        out_descriptors.append(_safe_route_descriptor(raw_descriptor))
    return out, out_descriptors


def dedupe_model_candidates(candidates):
    """Filter malformed entries and drop a later repeat of an already-seen
    ``(url, model, headers)`` route, preserving order (first occurrence wins).

    The chain is the primary target followed by any caller-authorized
    fallbacks.  A fallback that repeats the session's current model would
    otherwise make the chain re-attempt the very route that just failed: a
    wasted round-trip plus a spurious ``fallback`` notice for a switch that did
    not happen. Credentials are part of route identity: two configured
    endpoints may intentionally use the same provider URL/model with different
    keys, and rate limiting on one must not discard the other candidate.
    """
    out, _descriptors = _dedupe_model_candidates_with_descriptors(candidates)
    return out


def llm_call_with_fallback(candidates, messages, **kwargs) -> str:
    """Sync `llm_call` with an ordered fallback chain.

    `candidates` is a list of (url, model, headers). The first one that returns
    without an exception wins. Connection / 5xx-style failures fall through to
    the next candidate. The dead-host cooldown inside `llm_call` makes repeat
    attempts at an offline primary effectively free.
    """
    cands = dedupe_model_candidates(candidates)
    if not cands:
        raise HTTPException(503, "No model endpoint configured")
    last_err = None
    for i, (url, model, headers) in enumerate(cands):
        try:
            return llm_call(url, model, messages, headers=headers, **kwargs)
        except Exception as e:
            last_err = e
            tag = "primary" if i == 0 else "candidate"
            logger.warning(f"[fallback] {tag} {model} failed ({type(e).__name__}); trying next")
            continue
    raise last_err if last_err else HTTPException(503, "All fallback candidates failed")


async def llm_call_async_with_fallback(candidates, messages, **kwargs) -> str:
    """Async variant of `llm_call_with_fallback` — same semantics.

    An optional ``candidate_request_factory(index, url, model, headers)`` may
    return ``{"messages": ..., "kwargs": {...}}`` to adjust the request per
    candidate (same contract as `llm_call_async_with_route_fallback`).
    """
    candidate_request_factory = kwargs.pop("candidate_request_factory", None)
    cands = dedupe_model_candidates(candidates)
    if not cands:
        raise HTTPException(503, "No model endpoint configured")
    last_err = None
    for i, (url, model, headers) in enumerate(cands):
        try:
            candidate_messages = messages
            candidate_kwargs = kwargs
            if candidate_request_factory is not None:
                request = candidate_request_factory(i, url, model, headers) or {}
                if hasattr(request, "__await__"):
                    request = await request
                candidate_messages = request.get("messages", messages)
                candidate_kwargs = {**kwargs, **(request.get("kwargs") or {})}
            return await llm_call_async(
                url, model, candidate_messages, headers=headers, **candidate_kwargs
            )
        except Exception as e:
            last_err = e
            tag = "primary" if i == 0 else "candidate"
            logger.warning(f"[fallback] {tag} {model} failed ({type(e).__name__}); trying next")
            continue
    raise last_err if last_err else HTTPException(503, "All fallback candidates failed")


def _nonstream_error_status(error: Exception) -> Optional[int]:
    """Normalize a non-stream provider failure for explicit fallback policy."""

    status = getattr(error, "status_code", None)
    if not isinstance(status, bool) and status is not None:
        return _normalize_http_status(status)
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        return 503
    if isinstance(error, httpx.ReadTimeout):
        return 504
    return None


async def llm_call_async_with_route_fallback(
    candidates,
    messages,
    *,
    fallback_statuses,
    **kwargs,
):
    """Call an ordered non-stream route chain and return route provenance.

    Unlike the legacy utility helper, this advances only for an explicitly
    eligible status.  A successful empty response still commits the current
    candidate; empty output is not availability evidence.  The third return
    value is the provider-reported model when available, otherwise the exact
    configured candidate model.
    """

    raw_candidates = list(candidates or [])
    if not raw_candidates or not _candidate_is_configured(raw_candidates[0]):
        raise _FallbackIneligibleHTTPException(400, "Selected model endpoint is not configured")
    candidate_request_factory = kwargs.pop("candidate_request_factory", None)
    cands = dedupe_model_candidates(raw_candidates)
    if not cands:
        raise HTTPException(503, "No model endpoint configured")
    eligible_statuses = frozenset(fallback_statuses or ())
    for index, candidate in enumerate(cands):
        url, model, headers = candidate
        try:
            candidate_messages = messages
            candidate_kwargs = kwargs
            if candidate_request_factory is not None:
                request = candidate_request_factory(index, url, model, headers) or {}
                if hasattr(request, "__await__"):
                    request = await request
                candidate_messages = request.get("messages", messages)
                candidate_kwargs = {**kwargs, **(request.get("kwargs") or {})}
            candidate_kwargs = {
                **candidate_kwargs,
                "availability_only_transport": True,
            }
            response = await llm_call_async(
                url,
                model,
                candidate_messages,
                headers=headers,
                return_model_metadata=True,
                **candidate_kwargs,
            )
            actual_model = model
            if (
                isinstance(response, tuple)
                and len(response) == 2
                and isinstance(response[0], str)
            ):
                response, reported_model = response
                if isinstance(reported_model, str) and reported_model.strip():
                    actual_model = reported_model.strip()
            return response, candidate, actual_model
        except Exception as error:
            if getattr(error, "fallback_eligible", None) is False:
                raise
            status = _nonstream_error_status(error)
            if index >= len(cands) - 1 or status not in eligible_statuses:
                raise
            tag = "primary" if index == 0 else "candidate"
            logger.warning(
                "[fallback] %s %s failed with eligible status %s; trying next",
                tag,
                model,
                status,
            )

    raise HTTPException(503, "All fallback candidates failed")


async def _collect_streamed_text(events, model: str) -> tuple[str, str]:
    """The visible text of a streamed reply, and the model that wrote it."""
    from src.text_helpers import strip_think

    parts: List[str] = []
    async with aclosing(events):
        async for chunk in events:
            event_is_error = False
            for line in str(chunk).splitlines():
                if line.startswith("event:"):
                    event_is_error = line[6:].strip() == "error"
                    continue
                raw = line[5:].strip() if line.startswith("data:") else ""
                if raw == "[DONE]":
                    return strip_think("".join(parts), prompt_echo=False), model
                try:
                    data = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("error") == TRUNCATED_PROVIDER_ROUND:
                    # Most of a report is better than none. Asking again would
                    # reach the same limit.
                    break
                if event_is_error or data.get("error") or (data.get("status") and data.get("text")):
                    status = int(data.get("status") or 502)
                    text = data.get("text") or data.get("error") or "The model did not complete its reply"
                    raise (
                        _FallbackIneligibleHTTPException
                        if data.get("fallback_eligible") is False
                        else HTTPException
                    )(status, text)
                if data.get("type") == "model_actual":
                    reported = data.get("model")
                    if isinstance(reported, str) and reported.strip():
                        model = reported.strip()
                delta = data.get("delta")
                if isinstance(delta, str) and not data.get("thinking"):
                    parts.append(delta)
    return strip_think("".join(parts), prompt_echo=False), model


SHORT_REPLY_TOKENS = 1024


async def llm_call_async(
    url: str,
    model: str,
    messages: List[Dict],
    temperature: Optional[float] = None,
    max_tokens: int = LLMConfig.DEFAULT_MAX_TOKENS,
    headers: Optional[Dict] = None,
    timeout: int = LLMConfig.STREAM_TIMEOUT,
    max_retries: int = LLMConfig.MAX_RETRIES,
    prompt_type: Optional[str] = None,
    session_id: Optional[str] = None,
    workload: str = "foreground",
    availability_only_transport: bool = False,
    return_model_metadata: bool = False,
    thinking_mode: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    stream: Optional[bool] = None,
) -> str | tuple[str, str]:
    """Asynchronous LLM call using httpx with connection pooling, timeout, retry logic, and performance logging.

    Without ``stream``, ``timeout`` limits the whole reply, because the server
    sends nothing until it is finished. With it, the text is read as it is
    written and the limit applies to silence. That is the default for
    self-hosted servers, where a slow model may well need several minutes.
    """
    if (thinking_mode is None and not reasoning_effort and 0 < (max_tokens or 0) <= SHORT_REPLY_TOKENS
            and is_local_endpoint(url)):
        # A local reasoning model would spend the whole reply on thinking.
        thinking_mode = "off"
    if stream is None:
        stream = _is_managed_stream_endpoint(url) and not availability_only_transport
    temperature = model_customization.resolve_temperature(url, model, temperature)
    provider = _detect_provider(url)
    if _must_identify_ollama(url, model, thinking_mode):
        await asyncio.to_thread(_identify_ollama, url)
    messages_copy = _sanitize_llm_messages(messages)

    # Consolidate multiple system messages into one at the start.
    sys_parts = []
    non_sys = []
    for m in messages_copy:
        if m.get("role") == "system":
            sys_parts.append(m.get('content') or '')
        else:
            non_sys.append(m)
    if sys_parts:
        messages_copy = [{"role": "system", "content": "\n\n".join(sys_parts)}] + non_sys
    else:
        messages_copy = non_sys

    # Non-streaming background callers historically inherited the 32k global
    # default even when the selected local endpoint exposed a smaller context
    # window.  Streaming requests already apply this bound; enforce the same
    # invariant here before cache-key construction and payload creation.
    max_tokens = await asyncio.to_thread(_default_output_budget, url, model, max_tokens)
    if max_tokens and max_tokens > 0:
        try:
            from src.generation_budget import fit_output_token_budget

            max_tokens = fit_output_token_budget(
                max_tokens,
                await asyncio.to_thread(get_context_length, url, model),
                messages_copy,
            )
        except Exception:
            # Context discovery is best-effort. Preserve the established call
            # path when endpoint metadata is unavailable.
            pass

    cache_key = _get_cache_key(
        url, model, messages_copy, temperature, max_tokens, headers=headers,
        thinking_mode=thinking_mode, reasoning_effort=reasoning_effort,
        **_sampling_cache_kwargs(url, model),
    )
    cached_response = _get_cached_response(cache_key)
    if cached_response:
        logger.debug(f"Returning cached response for key: {cache_key}")
        if return_model_metadata:
            return cached_response, (_get_cached_response_model(cache_key) or model)
        return cached_response

    # ChatGPT/Codex requires streamed Responses requests even for callers that
    # want a plain string (auto-title, memory extraction, etc.).
    if stream or provider == "chatgpt-subscription":
        attempts = max_retries if stream else 1
        for attempt in range(1, attempts + 1):
            try:
                response, actual_model = await _collect_streamed_text(stream_llm(
                    url,
                    model,
                    messages_copy,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    headers=headers,
                    timeout=timeout,
                    workload=workload,
                    session_id=session_id,
                    thinking_mode=thinking_mode,
                    reasoning_effort=reasoning_effort,
                    _retry_silent_local=False,
                ), model)
                break
            except HTTPException as error:
                # 504 means that the server went silent. Asking again would
                # start the same work from the beginning.
                if error.status_code not in (429, 502, 503) or attempt == attempts or not getattr(error, "fallback_eligible", True):
                    raise
                await asyncio.sleep(LLMConfig.RETRY_DELAY)
        _set_cached_response(cache_key, response, actual_model=actual_model)
        return (response, actual_model) if return_model_metadata else response

    cached_effort_none = False
    explicit_reasoning_effort = False
    if provider == "anthropic":
        target_url = _normalize_anthropic_url(url)
        h = _build_anthropic_headers(headers)
        payload = _build_anthropic_payload(
            model, messages_copy, temperature, max_tokens, thinking_mode=thinking_mode,
        )
    elif provider == "ollama":
        target_url = _normalize_ollama_url(url)
        h = {"Content-Type": "application/json"}
        if headers:
            h.update(headers)
        payload = _build_ollama_payload(
            model, messages_copy, temperature, max_tokens,
            stream=False, num_ctx=await asyncio.to_thread(get_context_length, url, model),
        )
        _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
        model_customization.apply_sampling(payload, url, model)
    else:
        target_url = _normalize_openai_chat_url(url)
        h = _provider_headers(provider, headers)
        if provider == "copilot":
            from src.copilot import apply_request_headers
            apply_request_headers(h, messages_copy)
        payload = {
            "model": model,
            "messages": messages_copy,
            "temperature": temperature,
        }
        if _omit_temperature(provider, model):
            payload.pop("temperature", None)
        if max_tokens and max_tokens > 0:
            tok_key = "max_completion_tokens" if _uses_max_completion_tokens(model) else "max_tokens"
            payload[tok_key] = max_tokens
        _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
        if provider == "mistral" and _supports_thinking(model):
            payload["reasoning_effort"] = _MISTRAL_REASONING_EFFORT
        _apply_local_cache_affinity(payload, url, session_id)
        model_customization.apply_sampling(payload, url, model)
        _apply_local_generation_stability(payload, target_url, model)
        cached_effort_none = _apply_local_qwen_thinking_mode(
            payload, target_url, model, thinking_mode
        )
        _apply_hosted_thinking_mode(payload, provider, model, thinking_mode, target_url)
        _apply_deepseek_v4_reasoning_defaults(
            payload, target_url, model, thinking_mode
        )
        _apply_explicit_nonstream_reasoning_effort(payload, reasoning_effort)
        explicit_reasoning_effort = (
            str(reasoning_effort or "").strip().lower() not in {"", "default"}
        )
        if explicit_reasoning_effort:
            cached_effort_none = False

    if _is_host_dead(target_url):
        raise HTTPException(503, f"Upstream {_host_key(target_url)} marked unreachable (cooldown active)")

    call_timeout = _call_timeout(timeout)
    attempt = 0
    reasoning_recovery_attempted = False
    while attempt < max_retries:
        attempt += 1
        start = time.time()
        try:
            async with _local_model_slot(target_url, model, workload):
                note_model_activity(target_url, model)
                client = _get_http_client()
                r = await httpx_post_kimi_aware_async(client, target_url, h, json=payload, timeout=call_timeout)
            duration = time.time() - start
            if not r.is_success:
                friendly = _format_upstream_error(r.status_code, r.text, target_url)
                logger.warning(
                    f"LLM async call to {target_url} failed in {duration:.2f}s "
                    f"(attempt {attempt}): HTTP {r.status_code} {friendly}"
                )
                # Automatic fallback: some OpenAI chat models reject
                # reasoning_effort together with function tools. GPT-6.x also
                # rejects "none", so drop the field entirely; the provider then
                # applies its tool-compatible default.
                if (
                    r.status_code in (400, 500)
                    and not reasoning_recovery_attempted
                    and is_local_endpoint(target_url)
                    and _local_thinking_effort_conflict(r.text, payload, model, target_url)
                ):
                    reasoning_recovery_attempted = True
                    payload["reasoning_effort"] = "none"
                    attempt -= 1
                    logger.warning(
                        "[reasoning-recovery] local server reported conflicting thinking "
                        "settings for model=%s; retrying with reasoning_effort=none",
                        model,
                    )
                    continue
                if (
                    r.status_code in (400, 500)
                    and not reasoning_recovery_attempted
                    and is_local_endpoint(target_url)
                    and _local_rejected_cached_effort_none(
                        r.text, payload, model, target_url, injected_from_cache=cached_effort_none
                    )
                ):
                    reasoning_recovery_attempted = True
                    payload.pop("reasoning_effort", None)
                    attempt -= 1
                    logger.warning(
                        "[reasoning-recovery] local server rejected cached reasoning_effort=none "
                        "for model=%s; evicting cache and retrying without reasoning_effort",
                        model,
                    )
                    continue
                if (
                    r.status_code == 400
                    and attempt < max_retries
                    and not reasoning_recovery_attempted
                    and not (is_local_endpoint(target_url) and explicit_reasoning_effort)
                    and "reasoning_effort" in (r.text or "").lower()
                ):
                    reasoning_recovery_attempted = True
                    payload.pop("reasoning_effort", None)
                    logger.warning(
                        "[reasoning-recovery] provider rejected reasoning_effort for "
                        "model=%s; retrying without reasoning_effort",
                        model,
                    )
                    continue
                if r.status_code in (429, 502, 503, 504) and attempt < max_retries:
                    await asyncio.sleep(LLMConfig.RETRY_DELAY)
                    continue
                raise HTTPException(r.status_code, friendly)
            logger.info(f"LLM async call to {target_url} succeeded in {duration:.2f}s (attempt {attempt})")
            _clear_host_dead(target_url)
            data = r.json()
            if isinstance(data, dict) and data.get("error"):
                provider_error = data["error"]
                status = _provider_stream_error_status(provider_error, default=400)
                if isinstance(provider_error, dict):
                    detail = provider_error.get("message") or provider_error.get("type") or str(provider_error)
                else:
                    detail = str(provider_error)
                raise HTTPException(status, detail or "Upstream request failed")
            try:
                reported_model = data.get("model") if isinstance(data, dict) else None
                actual_model = (
                    reported_model.strip()
                    if isinstance(reported_model, str) and reported_model.strip()
                    else model
                )
                if provider == "anthropic":
                    response = _anthropic_reply_text(data)
                elif provider == "ollama":
                    response = _parse_ollama_response(data)
                else:
                    response = _nonstream_openai_response_text(data["choices"][0]["message"])
                _set_cached_response(
                    cache_key,
                    response,
                    actual_model=actual_model,
                )
                return (
                    (response, actual_model)
                    if return_model_metadata
                    else response
                )
            except HTTPException:
                raise
            except Exception:
                raise _FallbackIneligibleHTTPException(
                    502,
                    f"Unexpected schema from {target_url}: {str(data)[:400]}",
                )
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            _cooled = _mark_host_dead(target_url)
            duration = time.time() - start
            _tail = f" — host cooled for {DEAD_HOST_COOLDOWN:.0f}s" if _cooled else " — transient, will retry"
            logger.warning(f"LLM async connect to {target_url} failed after {duration:.2f}s: {e}{_tail}")
            if _cooled or attempt >= max_retries:
                raise HTTPException(503, f"Cannot reach {_host_key(target_url)}: {e}")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.ReadTimeout as e:
            duration = time.time() - start
            logger.warning(f"LLM async read timed out after {duration:.2f}s: {e}")
            # A local model was still writing. The same request would take as
            # long again, while other work waits for the model.
            if attempt >= max_retries or _is_managed_stream_endpoint(target_url):
                raise HTTPException(504, f"POST {target_url} timed out after {attempt} attempts")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.PoolTimeout as e:
            duration = time.time() - start
            logger.warning(f"LLM async connection pool timed out after {duration:.2f}s: {e}")
            if availability_only_transport:
                raise HTTPException(
                    504,
                    f"POST {target_url} could not acquire an upstream connection",
                )
            if attempt >= max_retries:
                raise HTTPException(504, f"POST {target_url} timed out after {max_retries} attempts")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.WriteTimeout as e:
            duration = time.time() - start
            logger.warning(f"LLM async upstream timeout after {duration:.2f}s: {e}")
            if availability_only_transport:
                raise _FallbackIneligibleHTTPException(
                    504,
                    f"POST {target_url} failed during request delivery",
                )
            if attempt >= max_retries:
                raise HTTPException(504, f"POST {target_url} timed out after {max_retries} attempts")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.ProtocolError as e:
            duration = time.time() - start
            logger.warning(f"LLM async protocol failure after {duration:.2f}s: {e}")
            if availability_only_transport:
                raise _FallbackIneligibleHTTPException(
                    502,
                    f"POST {target_url} failed with a protocol error",
                )
            if attempt >= max_retries:
                raise HTTPException(502, f"POST {target_url} failed after {max_retries} attempts: {e}")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.NetworkError as e:
            duration = time.time() - start
            logger.warning(f"LLM async network failure after {duration:.2f}s: {e}")
            if availability_only_transport:
                raise _FallbackIneligibleHTTPException(
                    502,
                    f"POST {target_url} failed with a network error",
                )
            if attempt >= max_retries:
                raise HTTPException(502, f"POST {target_url} failed after {max_retries} attempts: {e}")
            await asyncio.sleep(LLMConfig.RETRY_DELAY)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else 502
            raise HTTPException(status, str(e))
        except httpx.RequestError as e:
            duration = time.time() - start
            logger.warning(f"LLM async request configuration failed after {duration:.2f}s: {e}")
            raise _FallbackIneligibleHTTPException(
                502,
                f"POST {target_url} could not be configured: {e}",
            )

def _stream_target_url(url: str) -> str:
    provider = _detect_provider(url)
    if provider == "anthropic":
        return _normalize_anthropic_url(url)
    if provider == "ollama":
        return _normalize_ollama_url(url)
    if provider == "chatgpt-subscription":
        return _normalize_chatgpt_subscription_url(url)
    return _normalize_openai_chat_url(url)


def _native_stream_calls_valid(calls):
    """Only complete JSON objects may cross the native dispatch boundary."""
    ids = [call.get("id") for call in calls]
    if len(ids) != len(set(ids)):
        return False
    for call in calls:
        try:
            if not call.get("id") or not call.get("name"):
                return False
            if not isinstance(json.loads(call.get("arguments")), dict):
                return False
        except (ValueError, TypeError):
            return False
    return True


def _tool_calls_event(calls):
    """The finished round's calls. A batch with an unreadable call is released empty, never in part."""
    return f'data: {json.dumps({"type": "tool_calls", "calls": calls if _native_stream_calls_valid(calls) else []})}\n\n'


_OPENAI_SUCCESSFUL_FINISH_REASONS = frozenset({"stop", "tool_calls", "function_call"})


class OpenAIStreamTermination:
    """Whether an OpenAI-compatible stream may release its native tool calls.

    One rule for every consumer of such a stream. Only the first choice is read,
    like the delta that fills the call buffer. A successful ``finish_reason``
    confirms the stream and any other one is unsuccessful for good, so a later
    ``[DONE]`` cannot repair it. An explicit ``[DONE]`` is sufficient without a
    finish reason; end of stream is not. Complete, unique, object-valued calls
    are still required (:func:`_native_stream_calls_valid`).
    """

    __slots__ = ("confirmed", "unsuccessful", "truncated")

    def __init__(self):
        self.confirmed = False
        self.unsuccessful = False
        self.truncated = False

    def observe(self, choices) -> None:
        selected = choices[0] if choices and isinstance(choices[0], dict) else {}
        reason = selected.get("finish_reason")
        if reason is None:
            return
        self.truncated |= reason == "length"
        if reason in _OPENAI_SUCCESSFUL_FINISH_REASONS:
            self.confirmed = True
        else:
            self.unsuccessful = True

    def releases(self, calls, *, done: bool, report_unreadable: bool = False) -> bool:
        """*calls* are ``{id, name, arguments}`` mappings; none means nothing to release.

        With *report_unreadable*, a confirmed stream may also end when a call
        cannot be read. :func:`_tool_calls_event` then releases an empty batch.
        """
        if not calls:
            return True
        if self.unsuccessful or not (done or self.confirmed):
            return False
        return _native_stream_calls_valid(list(calls)) or (report_unreadable and self.confirmed)


TRUNCATED_PROVIDER_ROUND = (
    "The reply reached the output limit before it was finished. "
    "Ask the model to continue, or ask for a shorter answer."
)


def _incomplete_stream_event(*, truncated=False):
    return 'event: error\ndata: ' + json.dumps({
        "error": TRUNCATED_PROVIDER_ROUND if truncated else "Incomplete provider stream", "status": 502,
        "fallback_eligible": False,
    }) + '\n\n'


# Strict owners must reach validated EOF before releasing a tool call. Hosted
# responses can legitimately take hundreds of milliseconds to close after DONE.
# One absolute deadline for the whole trailer (never renewed by incoming data).
_OPENAI_TRAILER_DRAIN_TIMEOUT_S = 1.5
_OPENAI_DISPLAY_TRAILER_TIMEOUT_S = 0.05
_STDLIB_WAIT_FOR = asyncio.wait_for
_OPENAI_MAX_TRAILER_FRAME_BYTES = 16 * 1024
_OPENAI_MAX_TRAILER_TOTAL_BYTES = 64 * 1024
_OPENAI_MAX_TRAILER_FRAMES = 32
_OPENAI_MAX_TRAILER_PHYSICAL_LINES = _OPENAI_MAX_TRAILER_FRAMES * 2 + 4
_OPENAI_MAX_STREAM_LINE_BYTES = 4 * 1024 * 1024
_SSE_MAX_EVENT_LINES = 4096
_SSE_LINE_BREAK = re.compile(br"[\r\n]")
_OPENAI_ALLOWED_TRAILER_TOP_KEYS = frozenset({"usage", "choices", "timings"})
_OPENAI_ALLOWED_TRAILER_USAGE_KEYS = frozenset({
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "prompt_tokens_details",
    "completion_tokens_details",
})
_OPENAI_ALLOWED_TRAILER_TIMINGS_KEYS = frozenset({
    "predicted_per_second",
    "prompt_per_second",
    "predicted_ms",
    "predicted_n",
    "prompt_ms",
    "prompt_n",
    "cache_n",
})


class StreamCompletion(Enum):
    TEXT_COMPATIBILITY = "text_compatibility"
    LEGACY_AGENT = "legacy_agent"
    STRICT = "strict"


_UNCONFIRMED_PROVIDER_EOF = 'data: {"type":"provider_unconfirmed_eof"}\n\n'


class _SSEFramingError(ValueError):
    pass


class _SSEPayloadError(_SSEFramingError):
    pass


class ProviderTransportCleanupError(RuntimeError):
    pass


@asynccontextmanager
async def _provider_stream_context(client, *args, **kwargs):
    response = None
    stream_error = None
    try:
        async with client.stream(*args, **kwargs) as response:
            try:
                yield response
            except BaseException as exc:
                stream_error = exc
                raise
    except (Exception, asyncio.CancelledError) as exc:
        if response is not None and exc is not stream_error:
            raise ProviderTransportCleanupError("Provider transport cleanup failed") from exc
        raise


def _trailer_error_payload(message: str, status: int = 502) -> dict:
    return {"error": message, "status": status, "fallback_eligible": False}


def _trailer_error_chunk(message: str, status: int = 502) -> str:
    return "event: error\ndata: " + json.dumps(_trailer_error_payload(message, status)) + "\n\n"


def _normalize_single_token_count(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    if value < 0 or value > (2**63 - 1):
        return None
    return value


def _valid_trailer_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def _validate_openai_trailer_json(
    t_j,
    *,
    actual_model: str,
    requested_model: str,
):
    """Validate an entire OpenAI-compatible post-[DONE] JSON trailer frame.

    Returns ("usage", usage_dict) only when every field in the frame is valid
    for post-completion accounting. Mixed valid usage + late content, metadata,
    or malformed fields are rejected as ("error", error_payload).
    """
    if not isinstance(t_j, dict):
        return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    if "error" in t_j:
        t_err = t_j.get("error")
        if t_err:
            t_status = _provider_stream_error_status(t_err, default=400)
            t_text = t_err.get("message") if isinstance(t_err, dict) else str(t_err)
            return ("error", _trailer_error_payload(t_text or "Upstream request failed", t_status))
        return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    if "choices" in t_j:
        choices = t_j.get("choices")
        if not isinstance(choices, list):
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        if len(choices) > 0:
            return ("error", _trailer_error_payload("Provider event after round termination", 502))

    extra_keys = set(t_j) - _OPENAI_ALLOWED_TRAILER_TOP_KEYS
    if extra_keys:
        for key in ("id", "model", "response_id", "type"):
            if key in extra_keys and (not isinstance(t_j.get(key), str) or not t_j.get(key).strip()):
                return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        known_late = {
            "id", "model", "response_id", "type", "delta", "message",
            "content", "text", "tool_calls", "function_call", "finish_reason",
            "reasoning", "reasoning_content", "thinking", "object", "created",
            "system_fingerprint", "service_tier",
        }
        if not extra_keys.issubset(known_late):
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        return ("error", _trailer_error_payload("Provider event after round termination", 502))

    parsed_timings = {}
    if "timings" in t_j and t_j.get("timings") is not None:
        t_tm = t_j.get("timings")
        if not isinstance(t_tm, dict) or not set(t_tm).issubset(_OPENAI_ALLOWED_TRAILER_TIMINGS_KEYS):
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        for value in t_tm.values():
            if not _valid_trailer_number(value):
                return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        if t_tm.get("predicted_per_second"):
            parsed_timings["gen_tps"] = round(t_tm["predicted_per_second"], 2)
        if t_tm.get("prompt_per_second"):
            parsed_timings["prefill_tps"] = round(t_tm["prompt_per_second"], 2)

    if "usage" not in t_j:
        return ("error", _trailer_error_payload("Provider event after round termination", 502))

    t_u = t_j.get("usage")
    if (
        not isinstance(t_u, dict)
        or not set(t_u).issubset(_OPENAI_ALLOWED_TRAILER_USAGE_KEYS)
        or ("prompt_tokens" not in t_u and "completion_tokens" not in t_u)
    ):
        return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    t_usage_data = _normalize_usage_counts(
        t_u.get("prompt_tokens", 0),
        t_u.get("completion_tokens", 0),
    )
    if t_usage_data is None:
        return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    if "total_tokens" in t_u and t_u.get("total_tokens") is not None:
        if _normalize_single_token_count(t_u.get("total_tokens")) is None:
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    for details_key in ("prompt_tokens_details", "completion_tokens_details"):
        if details_key in t_u and t_u.get(details_key) is not None and not isinstance(t_u.get(details_key), dict):
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))

    if "cost" in t_u and t_u.get("cost") is not None:
        raw_cost = t_u.get("cost")
        if not _valid_trailer_number(raw_cost):
            return ("error", _trailer_error_payload("Malformed provider trailer", 502))
        if raw_cost > 0:
            t_usage_data["cost_usd"] = float(raw_cost)

    t_usage_data.update(parsed_timings)
    if actual_model:
        t_usage_data["model"] = actual_model
        if not _same_model_identity(actual_model, requested_model):
            t_usage_data["requested_model"] = requested_model
    return ("usage", t_usage_data)


class _SSEStreamReader:
    """Consume one complete SSE event at a time, with raw byte accounting.

    Strict readers (execution-owning completion modes) reject every field
    other than data, event, id and retry. A tolerant reader (display-only
    TEXT_COMPATIBILITY) follows the SSE specification instead: unknown fields
    are ignored, a field line without a colon has an empty value, and an
    event whose data buffer is empty is not dispatched. Ignored lines are
    still charged against every raw byte, line and event bound.
    """

    def __init__(self, response, *, tolerant=False):
        self.tolerant = tolerant
        if isinstance(response, httpx.Response) and not response.is_stream_consumed:
            # Request identity encoding so HTTPX does not inflate an unbounded
            # compressed chunk before the parser can apply its limits.
            encoding = response.headers.get("content-encoding", "identity")
            if encoding.strip().lower() != "identity":
                raise _SSEFramingError("Unsupported provider stream content encoding")
            # The response context owns close. HTTPX's aiter_raw also closes
            # on EOF, which would put cleanup inside a timed fragment read.
            self._bytes = response.stream.__aiter__()
        elif callable(getattr(response, "aiter_bytes", None)):
            self._bytes = response.aiter_bytes()
        else:
            self._bytes = None
        # Older in-process response fixtures expose already separated data
        # records, without the SSE blank lines that exist on the wire.
        self._records = response.aiter_lines() if self._bytes is None else None
        self._chunk = b""
        self._offset = 0
        self._line = bytearray()
        self._first_line = True
        self._after_cr = False
        self._cr_in_trailer = False
        self._data = []
        self._event_name = ""
        self._has_event_fields = False
        self._frame_bytes = 0
        self._frame_lines = 0
        self._separator_bytes = 0
        self._trailer = False
        self._trailer_bytes = 0
        self._trailer_lines = 0
        self._trailer_events = 0
        self._trailer_comments = 0

    @property
    def partial(self):
        return bool(self._line or self._has_event_fields)

    def enter_trailer(self):
        self._trailer = True

    def _fail(self):
        raise _SSEFramingError(
            "Malformed provider trailer" if self._trailer else "Malformed provider event"
        )

    def _count_trailer_bytes(self, size):
        self._trailer_bytes += size
        if self._trailer_bytes > _OPENAI_MAX_TRAILER_TOTAL_BYTES:
            self._fail()

    async def _read(self, iterator, deadline):
        if deadline is None:
            return await anext(iterator)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        if asyncio.wait_for is _STDLIB_WAIT_FOR:
            async with asyncio.timeout(remaining):
                return await anext(iterator)
        return await asyncio.wait_for(anext(iterator), timeout=remaining)

    async def _next_line(self, deadline):
        while True:
            if self._offset == len(self._chunk):
                self._chunk = b""
                self._offset = 0
                self._chunk = await self._read(self._bytes, deadline)
                if not self._chunk:
                    continue
            if self._after_cr:
                self._after_cr = False
                if self._chunk[self._offset] == 10:
                    self._offset += 1
                    if self._cr_in_trailer:
                        self._count_trailer_bytes(1)
                    if self._separator_bytes:
                        self._separator_bytes += 1
                    continue

            start = self._offset
            limit = _OPENAI_MAX_TRAILER_FRAME_BYTES if self._trailer else _OPENAI_MAX_STREAM_LINE_BYTES
            # Look only as far as the next byte that could exceed either cap.
            available = max(0, limit - self._frame_bytes - self._separator_bytes)
            if self._trailer:
                available = min(available, _OPENAI_MAX_TRAILER_TOTAL_BYTES - self._trailer_bytes)
            scan_end = min(len(self._chunk), start + available + 1)
            match = _SSE_LINE_BREAK.search(self._chunk, start, scan_end)
            end = match.start() if match else scan_end
            size = end - start
            if size:
                if self._frame_bytes + self._separator_bytes + size > limit:
                    self._fail()
                self._frame_bytes += self._separator_bytes + size
                self._separator_bytes = 0
            if self._trailer:
                self._count_trailer_bytes(size + bool(match))
            self._line.extend(memoryview(self._chunk)[start:end])
            self._offset = end + bool(match)
            if match is None:
                continue

            self._after_cr = self._chunk[end] == 13
            self._cr_in_trailer = self._trailer and self._after_cr
            try:
                # CR and LF cannot occur within a UTF-8 code point. The
                # bounded physical line retains split code points verbatim.
                line = self._line.decode("utf-8-sig" if self._first_line else "utf-8")
            except UnicodeDecodeError:
                self._fail()
            self._first_line = False
            self._separator_bytes = 1 if self._line else 0
            self._line.clear()
            return line

    def _field(self, line):
        field, colon, value = line.partition(":")
        if self.tolerant:
            if field == "data":
                self._data.append(value.removeprefix(" "))
            elif field == "event":
                self._event_name = value.removeprefix(" ")
            elif field not in ("id", "retry"):
                return  # ignorable per the SSE specification; bytes already charged
            self._has_event_fields = True
            return
        if field == "data" and colon:
            self._data.append(value.removeprefix(" "))
        elif field == "event" and colon:
            self._event_name = value.removeprefix(" ")
        elif field not in ("id", "retry"):
            self._fail()
        self._has_event_fields = True

    async def next_event(self, deadline=None):
        while True:
            try:
                if self._records is None:
                    line = await self._next_line(deadline)
                else:
                    line = await self._read(self._records, deadline)
                    size = len(line.encode("utf-8"))
                    if self._trailer:
                        self._count_trailer_bytes(size + 1)
                    if size > (_OPENAI_MAX_TRAILER_FRAME_BYTES if self._trailer else _OPENAI_MAX_STREAM_LINE_BYTES):
                        self._fail()
            except StopAsyncIteration:
                if self.partial:
                    self._fail()
                raise

            if self._trailer:
                self._trailer_lines += 1
                if self._trailer_lines > _OPENAI_MAX_TRAILER_PHYSICAL_LINES:
                    self._fail()

            if line:
                self._frame_lines += 1
                if self._frame_lines > _SSE_MAX_EVENT_LINES:
                    self._fail()
            if line.startswith(":"):
                if self._trailer:
                    self._trailer_comments += 1
                    if self._trailer_comments > _OPENAI_MAX_TRAILER_FRAMES:
                        self._fail()
                continue
            if line:
                self._field(line)
                if self._records is None or not self._data:
                    continue

            self._frame_bytes = self._separator_bytes = self._frame_lines = 0
            if not self._data and self._event_name and not self.tolerant:
                self._fail()
            data, event_name = self._data, self._event_name
            self._data = []
            self._event_name = ""
            self._has_event_fields = False
            if data:
                if self._trailer:
                    self._trailer_events += 1
                    if self._trailer_events > _OPENAI_MAX_TRAILER_FRAMES:
                        self._fail()
                joined = "\n".join(data)
                if self.tolerant and not joined:
                    continue  # SSE: an empty data buffer dispatches nothing
                return event_name, joined


async def _sse_events(response, *, tolerant=False):
    reader = _SSEStreamReader(response, tolerant=tolerant)
    while True:
        try:
            yield await reader.next_event()
        except StopAsyncIteration:
            return


def _openai_trailer_payload(event_name, data, *, actual_model, requested_model):
    if data == "[DONE]":
        return "error", _trailer_error_payload("Duplicate completion event")
    if event_name not in ("", "message", "error"):
        return "error", _trailer_error_payload("Provider event after round termination")
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        return "error", _trailer_error_payload("Malformed provider trailer")
    if event_name == "error" and isinstance(payload, dict) and "error" not in payload:
        status = _provider_stream_error_status(payload, default=400)
        message = payload.get("message") or payload.get("text") or "Upstream request failed"
        return "error", _trailer_error_payload(str(message), status)
    return _validate_openai_trailer_json(
        payload, actual_model=actual_model, requested_model=requested_model,
    )


async def _openai_trailers(reader, *, require_eof, actual_model, requested_model):
    reader.enter_trailer()
    deadline = time.monotonic() + (_OPENAI_TRAILER_DRAIN_TIMEOUT_S if require_eof else _OPENAI_DISPLAY_TRAILER_TIMEOUT_S)
    while True:
        try:
            name, data = await reader.next_event(deadline)
            if reader.tolerant and name not in ("", "message", "error"):
                continue  # display-only compatibility ignores foreign event types
            stripped = data.strip()
            if stripped == "[DONE]" and name in ("", "message"):
                continue
            kind, payload = _openai_trailer_payload(
                name, stripped, actual_model=actual_model, requested_model=requested_model,
            )
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            if reader.partial:
                yield "framing", _trailer_error_payload("Malformed provider trailer")
            elif require_eof:
                yield "error", _trailer_error_payload("Incomplete provider stream")
            return
        except _SSEFramingError as exc:
            yield "framing", _trailer_error_payload(str(exc))
            return
        except httpx.ReadTimeout:
            yield "error", _trailer_error_payload("Read timeout during trailer drain", 504)
            return
        except httpx.ProtocolError:
            yield "framing", _trailer_error_payload("Malformed provider trailer")
            return
        except httpx.NetworkError:
            yield "error", _trailer_error_payload("Network error during trailer drain")
            return
        if kind == "error" and payload["error"] in (
            "Malformed provider trailer", "Duplicate completion event",
            "Provider event after round termination",
        ):
            kind = "framing"
        yield kind, payload
        if kind != "usage":
            return


def _validate_openai_main_payload(payload):
    if not isinstance(payload, dict):
        raise _SSEFramingError("Malformed provider event")
    if payload.get("error"):
        return
    choices = payload.get("choices")
    if choices is not None and (
        not isinstance(choices, list) or any(not isinstance(choice, dict) for choice in choices)
    ):
        raise _SSEFramingError("Malformed provider event")
    if payload.get("usage") is not None and any(
        key in payload for key in (
            "text", "content", "delta", "message", "tool_calls", "function_call",
            "finish_reason", "thinking", "reasoning", "reasoning_content",
        )
    ):
        # Standard in-band usage may accompany choices and provider metadata.
        # Output at the envelope level would bypass that interpretation.
        raise _SSEFramingError("Malformed provider event")


_STRICT_TRANSIENT_STATUSES = frozenset({408, 429, 502, 503, 504, 529})


class StrictProviderRetry:
    """One budget for all candidates of an owned strict round."""

    def __init__(self):
        self.retries = 0

    def next_delay(self, retry_after):
        from email.utils import parsedate_to_datetime
        from random import uniform

        if self.retries >= 2:
            return None
        delay = uniform(0.8, 1.2) * (1 if self.retries == 0 else 3)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                try:
                    delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - time.time())
                except (ValueError, TypeError, OverflowError):
                    pass
        self.retries += 1
        return min(delay, 15)


def _note_precontent_http_failure(attempt, response):
    if attempt is not None and response.status_code in _STRICT_TRANSIENT_STATUSES:
        attempt["retry_after"] = (getattr(response, "headers", {}) or {}).get("Retry-After", "")


async def stream_llm(url: str, model: str, messages: List[Dict], temperature: Optional[float] = None,
                     max_tokens: int = LLMConfig.DEFAULT_MAX_TOKENS, headers: Optional[Dict] = None,
                     timeout: int = LLMConfig.STREAM_TIMEOUT, prompt_type: Optional[str] = None,
                     tools: Optional[List[Dict]] = None, session_id: Optional[str] = None,
                     tool_choice_none: bool = False, workload: str = "foreground",
                     thinking_mode: Optional[str] = None, reasoning_effort: Optional[str] = None,
                     _d13_submission=None, _completion=StreamCompletion.TEXT_COMPATIBILITY,
                     _strict_retry=None, _retry_silent_local: bool = True,
                     _report_unreadable_calls: bool = False):
    max_tokens = await asyncio.to_thread(_default_output_budget, url, model, max_tokens)
    target_url = _stream_target_url(url)
    try:
        async with _local_model_slot(target_url, model, workload), AsyncExitStack() as stack:
            strict_options = {} if _retry_silent_local else {"_retry_silent_local": False}
            if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                strict_options["_completion"] = _completion
            if _report_unreadable_calls:
                strict_options["_report_unreadable_calls"] = True
            if _d13_submission is not None:
                _d13_submission.require_current(final=False)
                client = await stack.enter_async_context(httpx.AsyncClient(
                    transport=_d13_submission.provider.transport, trust_env=False,
                ))
                strict_options.update({"_d13_submission": _d13_submission, "_d13_client": client})
            retry = (_strict_retry if _completion is StreamCompletion.STRICT
                     and _d13_submission is None and _detect_provider(url) != "chatgpt-subscription"
                     and all(tool.get("type") == "function" for tool in tools or ()) else None)
            from src.agent_runtime.authority import active_request_authority

            reasoning_retry = (
                _d13_submission is None
                and _normalize_thinking_mode(thinking_mode) == "off"
                and (_detect_provider(url) == "openrouter" or is_local_endpoint(url))
            )
            while True:
                # Every provider attempt is a new outbound request for the
                # admitted account, including a pre-content retry.
                authority = active_request_authority()
                if authority is not None and not authority.owner_is_current():
                    raise _FallbackIneligibleHTTPException(403, "The account for this operation is no longer active.")
                attempt = {} if retry is not None or reasoning_retry else None
                if attempt is not None:
                    strict_options["_precontent_attempt"] = attempt
                else:
                    strict_options.pop("_precontent_attempt", None)
                delay = None
                emitted = False
                async with aclosing(_stream_llm_inner(
                    url,
                    model,
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    headers=headers,
                    timeout=timeout,
                    prompt_type=prompt_type,
                    tools=tools,
                    session_id=session_id,
                    tool_choice_none=tool_choice_none,
                    thinking_mode=thinking_mode,
                    reasoning_effort=reasoning_effort,
                    **strict_options,
                )) as stream:
                    async for chunk in stream:
                        if attempt and not emitted and chunk.startswith("event: error"):
                            if (attempt.get("mandatory_reasoning") or attempt.get("local_thinking_conflict")) and reasoning_retry:
                                reasoning_retry = False
                                if retry is None or retry.next_delay(None) is not None:
                                    delay = 0
                            elif retry is not None and "retry_after" in attempt:
                                delay = retry.next_delay(attempt["retry_after"])
                            if delay is not None:
                                break
                        emitted = True
                        yield chunk
                if delay is None:
                    return
                # The failed transport has closed before sleeping. Cancellation
                # exits the owner scope and releases its model slot.
                await asyncio.sleep(delay)

    except _LocalModelAdmissionError as error:
        if _d13_submission is not None:
            raise
        yield "event: error\ndata: " + json.dumps({
            "error": error.detail, "status": error.status_code, "fallback_eligible": False,
        }) + "\n\n"


def _openai_stream_payload(url, target_url, provider, model, messages, temperature, max_tokens,
                           tools, session_id, tool_choice_none, thinking_mode, _meta=None):
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if _omit_temperature(provider, model):
        payload.pop("temperature", None)
    if provider not in {"openrouter", "groq"}:
        payload["stream_options"] = {"include_usage": True}
    if max_tokens and max_tokens > 0:
        tok_key = "max_completion_tokens" if _uses_max_completion_tokens(model) else "max_tokens"
        payload[tok_key] = max_tokens
    if tools:
        payload["tools"] = _alias_harmony_tools(tools, model)
    if tool_choice_none:
        payload["tool_choice"] = "none"
    # Mistral thinking-capable models — send reasoning_effort so Mistral
    # activates thinking mode and returns structured reasoning_content.
    # Effort level is configurable via ODYSSEUS_MISTRAL_REASONING_EFFORT
    # (high / medium / low / none); default "high".
    if provider == "mistral" and _supports_thinking(model):
        payload["reasoning_effort"] = _MISTRAL_REASONING_EFFORT
    _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
    _apply_local_cache_affinity(payload, url, session_id)
    model_customization.apply_sampling(payload, url, model)
    _apply_local_generation_stability(payload, target_url, model)
    cached_effort_none = _apply_local_qwen_thinking_mode(
        payload, target_url, model, thinking_mode
    )
    if _meta is not None:
        _meta["local_cached_effort_none"] = cached_effort_none
    _apply_hosted_thinking_mode(payload, provider, model, thinking_mode, target_url)
    _apply_deepseek_v4_reasoning_defaults(
        payload, target_url, model, thinking_mode
    )
    _scrub_openai_chat_tool_reasoning(payload, target_url, model)
    return payload


def encode_d13_provider_input(provider, messages, *, tools, temperature, session_id):
    """Encode the qualified OpenAI-compatible input with lossless source ordering."""
    from src.context_projection import ContextCompactionBlocked

    if _detect_provider(provider.url) != "openai" or not isinstance(provider.transport, httpx.MockTransport):
        raise ContextCompactionBlocked("D13 provider contract is unavailable")
    # The qualified endpoint accepts adjacent roles and separate system anchors.
    # Metadata is Runtime evidence and does not enter the OpenAI chat protocol.
    wire_messages = [{key: value for key, value in record.items() if key != "metadata"}
                     for record in messages]
    target = _normalize_openai_chat_url(provider.url)
    payload = _openai_stream_payload(
        provider.url, target, "openai", provider.model, copy.deepcopy(wire_messages),
        model_customization.resolve_temperature(provider.url, provider.model, temperature),
        provider.output_reserve, copy.deepcopy(tools), session_id, False, None,
    )
    reserve_key = "max_completion_tokens" if _uses_max_completion_tokens(provider.model) else "max_tokens"
    if (payload["messages"] != wire_messages or payload.get("tools") != (tools or None)
            or payload.get(reserve_key) != provider.output_reserve):
        raise ContextCompactionBlocked("D13 provider adaptation changed protected input")
    # These bytes are sent as the request body; httpx does not reserialize them.
    return target, json.dumps(payload, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")).encode("utf-8")


async def _stream_llm_inner(url: str, model: str, messages: List[Dict], temperature: Optional[float] = None,
                            max_tokens: int = LLMConfig.DEFAULT_MAX_TOKENS, headers: Optional[Dict] = None,
                            timeout: int = LLMConfig.STREAM_TIMEOUT, prompt_type: Optional[str] = None,
                            tools: Optional[List[Dict]] = None, session_id: Optional[str] = None,
                            tool_choice_none: bool = False, thinking_mode: Optional[str] = None,
                            reasoning_effort: Optional[str] = None,
                            _retry_silent_local: bool = True, *, _d13_submission=None, _d13_client=None,
                            _completion=StreamCompletion.TEXT_COMPATIBILITY, _precontent_attempt=None,
                            _report_unreadable_calls: bool = False):
    """Stream LLM responses with improved error handling.

    Yields SSE chunks:
      - data: {"delta": "text"}           — text content
      - data: {"type": "tool_calls", ...}  — accumulated native tool calls (before DONE)
      - event: error                       — errors
      - data: [DONE]                       — end of stream
    """
    _stream_payload_meta = {}
    if _d13_submission is not None:
        _completion = StreamCompletion.STRICT
        provider = "openai"
        target_url = _d13_submission.target
        payload = json.loads(_d13_submission.body)
        h = {"Content-Type": "application/json"}
    else:
        temperature = model_customization.resolve_temperature(url, model, temperature)
        provider = _detect_provider(url)
        if _must_identify_ollama(url, model, thinking_mode):
            await asyncio.to_thread(_identify_ollama, url)
        try:
            messages_copy = _sanitize_llm_messages(messages)
        except ValueError as exc:
            yield 'event: error\ndata: ' + json.dumps({
                "error": str(exc), "status": 502, "fallback_eligible": False,
            }) + '\n\n'
            return

        # Consolidate multiple system messages into one at the start.
        # Some models (e.g. Qwen3.5) reject system messages that aren't first.
        sys_parts = []
        non_sys = []
        for m in messages_copy:
            if m.get("role") == "system":
                sys_parts.append(m.get('content') or '')
            else:
                non_sys.append(m)
        if sys_parts:
            messages_copy = [{"role": "system", "content": "\n\n".join(sys_parts)}] + non_sys
        else:
            messages_copy = non_sys

        if provider == "anthropic":
            target_url = _normalize_anthropic_url(url)
            h = _build_anthropic_headers(headers)
            payload = _build_anthropic_payload(
                model, messages_copy, temperature, max_tokens, stream=True, tools=tools,
                thinking_mode=thinking_mode,
            )
        elif provider == "ollama":
            target_url = _normalize_ollama_url(url)
            h = {"Content-Type": "application/json"}
            if headers:
                h.update(headers)
            payload = _build_ollama_payload(
                model, messages_copy, temperature, max_tokens,
                stream=True, tools=tools, num_ctx=await asyncio.to_thread(get_context_length, url, model),
            )
            _apply_ollama_thinking_mode(payload, url, model, thinking_mode)
            model_customization.apply_sampling(payload, url, model)
        elif provider == "chatgpt-subscription":
            target_url = _normalize_chatgpt_subscription_url(url)
            h = _provider_headers(provider, headers)
            payload = _build_chatgpt_responses_payload(
                model, messages_copy, temperature, max_tokens, stream=True,
                reasoning_effort=reasoning_effort,
            )
        else:
            target_url = _normalize_openai_chat_url(url)
            payload = _openai_stream_payload(
                url, target_url, provider, model, messages_copy, temperature, max_tokens,
                tools, session_id, tool_choice_none, thinking_mode,
                _meta=_stream_payload_meta,
            )
            h = _provider_headers(provider, headers)
            if provider == "copilot":
                from src.copilot import apply_request_headers
                apply_request_headers(h, messages_copy)


    # Connect budget from LLMConfig.CONNECT_TIMEOUT (env LLM_CONNECT_TIMEOUT).
    # The dead-host cooldown still bounds a genuinely unreachable upstream, so a
    # wider connect budget only affects first contact and stops a brief cold
    # connect blip (offshore/public endpoints) surfacing as a 503 on this stream
    # path, which -- unlike llm_call -- does not retry the connect.
    _debug_llm_request_shape(payload, provider=provider, target_url=target_url)
    stream_timeout = _stream_timeout(timeout)

    if _is_host_dead(target_url):
        yield f'event: error\ndata: {json.dumps({"error": f"Upstream {_host_key(target_url)} unreachable (cooldown active)", "status": 503})}\n\n'
        return
    note_model_activity(target_url, model)
    degenerate_guard = _DegenerateStreamGuard(model)

    # ── ChatGPT Subscription / Codex Responses streaming ──
    if provider == "chatgpt-subscription":
        event_name = ""
        input_tokens = 0
        output_tokens = 0
        _responses_actual_model = ""
        _responses_model_announced = False
        h = {**h, "Accept-Encoding": "identity"}
        try:
            client = _get_http_client()
            async with client.stream('POST', target_url, json=payload, headers=h, timeout=stream_timeout) as r:
                _clear_host_dead(target_url)
                if r.status_code != 200:
                    raw = (await r.aread()).decode(errors="replace")
                    friendly = _format_chatgpt_subscription_error(r.status_code, _chatgpt_safe_error(raw, h))
                    yield f'event: error\ndata: {json.dumps({"status": r.status_code, "text": friendly})}\n\n'
                    return
                async for event_name, raw in _sse_events(
                    r, tolerant=_completion is StreamCompletion.TEXT_COMPATIBILITY,
                ):
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                            raise _SSEFramingError("Malformed provider event") from None
                        continue
                    evt = data.get("type") or event_name
                    response_data = data.get("response") or {}
                    reported_model = (
                        response_data.get("model")
                        if isinstance(response_data, dict)
                        else None
                    )
                    reported_model = _reported_model_name(
                        reported_model or data.get("model")
                    )
                    if reported_model:
                        _responses_actual_model = reported_model
                        if not _responses_model_announced:
                            model_event = _model_actual_event(model, reported_model)
                            if model_event:
                                _responses_model_announced = True
                                yield model_event
                    if evt == "response.output_text.delta":
                        delta = data.get("delta") or ""
                        if delta:
                            _degenerate = degenerate_guard.check(delta)
                            if _degenerate:
                                yield _degenerate
                                return
                            yield f'data: {json.dumps({"delta": delta})}\n\n'
                    elif evt == "response.completed":
                        usage = (data.get("response") or {}).get("usage") or data.get("usage") or {}
                        if isinstance(usage, dict):
                            raw_input = (
                                usage.get("input_tokens")
                                if "input_tokens" in usage
                                else usage.get("prompt_tokens", input_tokens)
                            )
                            raw_output = (
                                usage.get("output_tokens")
                                if "output_tokens" in usage
                                else usage.get("completion_tokens", output_tokens)
                            )
                            normalized_usage = _normalize_usage_counts(
                                raw_input,
                                raw_output,
                            )
                            if normalized_usage and (
                                "input_tokens" in usage
                                or "prompt_tokens" in usage
                                or "output_tokens" in usage
                                or "completion_tokens" in usage
                            ):
                                _annotate_usage_model(
                                    normalized_usage,
                                    model,
                                    _responses_actual_model,
                                )
                                yield f'data: {json.dumps({"type": "usage", "data": normalized_usage})}\n\n'
                        yield "data: [DONE]\n\n"
                        return
                    elif evt in ("response.failed", "error"):
                        err = data.get("error") or (data.get("response") or {}).get("error") or {}
                        if evt == "error" and not err:
                            # Responses API ``error`` events carry code/message
                            # at the top level, unlike ``response.failed``.
                            err = {
                                key: data[key]
                                for key in ("type", "code", "message", "status", "status_code", "http_status")
                                if key in data
                            }
                        text = err.get("message") if isinstance(err, dict) else str(err or "ChatGPT Subscription request failed")
                        status = _provider_stream_error_status(err, default=400)
                        yield f'event: error\ndata: {json.dumps({"status": status, "text": _chatgpt_safe_error(text, h)})}\n\n'
                        return
                if _completion is StreamCompletion.STRICT:
                    yield _incomplete_stream_event()
                else:
                    if _completion is StreamCompletion.LEGACY_AGENT:
                        yield _UNCONFIRMED_PROVIDER_EOF
                    yield "data: [DONE]\n\n"
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            _cooled = _mark_host_dead(target_url)
            _tail = f" — host cooled for {DEAD_HOST_COOLDOWN:.0f}s" if _cooled else " — transient, will retry"
            logger.warning("ChatGPT Subscription stream connect failed: %s%s", type(e).__name__, _tail)
            yield f'event: error\ndata: {json.dumps({"error": f"Cannot reach {_host_key(target_url)}", "status": 503})}\n\n'
        except httpx.ReadTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Read timeout", "status": 504})}\n\n'
        except httpx.PoolTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Connection pool timeout", "status": 504})}\n\n'
        except httpx.WriteTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream timeout", "status": 504, "fallback_eligible": False})}\n\n'
        except httpx.ProtocolError:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream protocol error", "status": 502, "fallback_eligible": False})}\n\n'
        except httpx.NetworkError:
            yield f'event: error\ndata: {json.dumps({"error": "Network error", "status": 502, "fallback_eligible": False})}\n\n'
        except Exception as e:
            logger.error("ChatGPT Subscription stream error: %s", type(e).__name__)
            yield f'event: error\ndata: {json.dumps({"error": "ChatGPT Subscription stream failed", "status": 502, "fallback_eligible": False})}\n\n'
        return

    response_started = False
    # ── Native Ollama streaming ──
    if provider == "ollama":
        import secrets
        # Older native responses omit IDs. A positional ID alone repeats on
        # every round and collides with the canonical replay ledger.
        call_prefix = secrets.token_hex(12)
        _ollama_tool_calls: List[Dict] = []
        _harmony_router = _HarmonyStreamRouter()
        _ollama_actual_model = ""
        _ollama_model_announced = False
        try:
            client = _get_http_client()
            async with client.stream('POST', target_url, json=payload, headers=h, timeout=stream_timeout) as r:
                response_started = True
                _clear_host_dead(target_url)
                if r.status_code != 200:
                    raw = (await r.aread()).decode(errors="replace")
                    friendly = _format_upstream_error(r.status_code, raw, target_url)
                    _note_precontent_http_failure(_precontent_attempt, r)
                    yield f'event: error\ndata: {json.dumps({"status": r.status_code, "text": friendly})}\n\n'
                    return
                async for line in r.aiter_lines():
                    if not line:
                        continue
                    try:
                        j = json.loads(line)
                    except json.JSONDecodeError:
                        if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                            raise _SSEFramingError("Malformed provider event") from None
                        continue
                    if j.get("error"):
                        err = j.get("error")
                        status = _provider_stream_error_status(err, default=400)
                        text = err.get("message") if isinstance(err, dict) else str(err)
                        yield f'event: error\ndata: {json.dumps({"error": text or "Ollama request failed", "status": status})}\n\n'
                        return
                    reported_model = _reported_model_name(j.get("model"))
                    if reported_model:
                        _ollama_actual_model = reported_model
                        if not _ollama_model_announced:
                            model_event = _model_actual_event(model, reported_model)
                            if model_event:
                                _ollama_model_announced = True
                                yield model_event
                    message = j.get("message") or {}
                    thinking = message.get("thinking") or ""
                    if thinking and _normalize_thinking_mode(thinking_mode) != "off":
                        yield _stream_delta_event(thinking, thinking=True)
                    content = message.get("content") or ""
                    if content:
                        for part, is_thinking in _harmony_router.feed(content):
                            yield _stream_delta_event(part, thinking=is_thinking)
                    for tc in message.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        if not fn.get("name"):
                            # A call without a name can be neither dispatched nor
                            # answered. Skipping it would release the rest of the
                            # batch as if it were whole, or end a tool turn as an
                            # answer with no error, so the stream is incomplete.
                            yield _incomplete_stream_event()
                            return
                        # Native Ollama arguments must be an explicit object.
                        # Missing/null/falsey containers are not zero-arg calls.
                        arguments = fn.get("arguments")
                        if not isinstance(arguments, dict):
                            yield _incomplete_stream_event()
                            return
                        _ollama_tool_calls.append({
                            "id": tc.get("id") or f"call_{call_prefix}_{len(_ollama_tool_calls)}",
                            "name": _unalias_harmony_tool_name(fn.get("name") or "", model),
                            "arguments": json.dumps(arguments),
                        })
                    if j.get("done"):
                        for part, is_thinking in _harmony_router.flush():
                            yield _stream_delta_event(part, thinking=is_thinking)
                        if (j.get("done_reason", "stop") != "stop"
                                or not _native_stream_calls_valid(_ollama_tool_calls)):
                            yield _incomplete_stream_event(truncated=j.get("done_reason") == "length")
                            return
                        if _ollama_tool_calls:
                            yield f'data: {json.dumps({"type": "tool_calls", "calls": _ollama_tool_calls})}\n\n'
                        if j.get("prompt_eval_count") is not None or j.get("eval_count") is not None:
                            normalized_usage = _normalize_usage_counts(
                                j.get("prompt_eval_count", 0),
                                j.get("eval_count", 0),
                            )
                            if normalized_usage:
                                _annotate_usage_model(
                                    normalized_usage,
                                    model,
                                    _ollama_actual_model,
                                )
                                yield f'data: {json.dumps({"type": "usage", "data": normalized_usage})}\n\n'
                        yield "data: [DONE]\n\n"
                        return
                # EOF without Ollama's done frame cannot confirm completion,
                # even when pending native arguments are already complete.
                yield _incomplete_stream_event()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if _precontent_attempt is not None and not response_started:
                _precontent_attempt["retry_after"] = ""
            _cooled = _mark_host_dead(target_url)
            _tail = f" — host cooled for {DEAD_HOST_COOLDOWN:.0f}s" if _cooled else " — transient, will retry"
            logger.warning(f"Ollama stream connect to {target_url} failed: {e}{_tail}")
            yield f'event: error\ndata: {json.dumps({"error": f"Cannot reach {_host_key(target_url)}", "status": 503})}\n\n'
        except httpx.ReadTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Read timeout", "status": 504})}\n\n'
        except httpx.PoolTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Connection pool timeout", "status": 504})}\n\n'
        except httpx.WriteTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream timeout", "status": 504, "fallback_eligible": False})}\n\n'
        except httpx.ProtocolError:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream protocol error", "status": 502, "fallback_eligible": False})}\n\n'
        except httpx.NetworkError:
            yield f'event: error\ndata: {json.dumps({"error": "Network error", "status": 502, "fallback_eligible": False})}\n\n'
        except Exception as e:
            logger.error(f"Ollama stream error: {e}")
            yield f'event: error\ndata: {json.dumps({"error": _stream_failure_message(e), "status": 502, "fallback_eligible": False})}\n\n'
        return

    # ── Anthropic streaming ──
    if provider == "anthropic":
        _anth_input_tokens = 0
        _anth_output_tokens = 0
        _anth_usage_seen = False
        _anth_actual_model = ""
        _anth_model_announced = False
        # Track tool_use blocks: {index: {id, name, arguments_json}}
        _anth_tool_blocks: Dict[int, Dict] = {}
        _anth_open_blocks = set()
        _anth_block_idx = -1
        _anth_block_type = ""
        _anth_stop_reason = None
        _anth_stop_unsuccessful = False
        h = {**h, "Accept-Encoding": "identity"}
        try:
            client = _get_http_client()
            async with client.stream('POST', target_url, json=payload, headers=h, timeout=stream_timeout) as r:
                response_started = True
                _clear_host_dead(target_url)
                if r.status_code != 200:
                    raw = (await r.aread()).decode(errors="replace")
                    friendly = _format_upstream_error(r.status_code, raw, target_url)
                    _note_precontent_http_failure(_precontent_attempt, r)
                    yield f'event: error\ndata: {json.dumps({"status": r.status_code, "text": friendly})}\n\n'
                    return
                async for event_name, data in _sse_events(
                    r, tolerant=_completion is StreamCompletion.TEXT_COMPATIBILITY,
                ):
                    try:
                        j = json.loads(data)
                        evt = j.get("type") or event_name
                        if evt == "content_block_start":
                            _anth_block_idx = j.get("index", _anth_block_idx + 1)
                            _anth_open_blocks.add(_anth_block_idx)
                            cb = j.get("content_block") or {}
                            _anth_block_type = cb.get("type", "text")
                            if _anth_block_type == "tool_use":
                                _anth_tool_blocks[_anth_block_idx] = {
                                    "id": cb.get("id") or f"call_{_anth_block_idx}",
                                    "name": cb.get("name") or "",
                                    "arguments": "",
                                    "initial_input": cb.get("input"),
                                }
                        elif evt == "content_block_delta":
                            delta = j.get("delta") or {}
                            delta_type = delta.get("type", "")
                            if delta_type == "text_delta":
                                text = delta.get("text") or ""
                                if text:
                                    yield f'data: {json.dumps({"delta": text})}\n\n'
                            elif delta_type == "input_json_delta":
                                # Accumulate tool arguments JSON
                                idx = j.get("index", _anth_block_idx)
                                if idx in _anth_tool_blocks:
                                    partial = delta.get("partial_json") or ""
                                    _anth_tool_blocks[idx]["arguments"] += partial
                                    # Stream tool arg deltas for doc tools
                                    if partial and _anth_tool_blocks[idx].get("name") in ("create_document", "update_document", "edit_document"):
                                        yield f'data: {json.dumps({"type": "tool_call_delta", "index": idx, "name": _anth_tool_blocks[idx]["name"], "arg_delta": partial})}\n\n'
                        elif evt == "content_block_stop":
                            _anth_open_blocks.discard(j.get("index"))
                        elif evt == "message_start":
                            message_data = j.get("message") or {}
                            reported_model = _reported_model_name(
                                message_data.get("model")
                                if isinstance(message_data, dict)
                                else None
                            )
                            if reported_model:
                                _anth_actual_model = reported_model
                                if not _anth_model_announced:
                                    model_event = _model_actual_event(model, reported_model)
                                    if model_event:
                                        _anth_model_announced = True
                                        yield model_event
                            _u = (
                                message_data.get("usage")
                                if isinstance(message_data, dict)
                                else {}
                            ) or {}
                            if not isinstance(_u, dict):
                                _u = {}
                            if "input_tokens" in _u:
                                _anth_usage_seen = True
                            _anth_input_tokens = _u.get("input_tokens", 0)
                            # Surface prompt-cache effectiveness: cache_read > 0 means the
                            # stable system+tools prefix was served from cache this round.
                            _c_read = _u.get("cache_read_input_tokens", 0)
                            _c_write = _u.get("cache_creation_input_tokens", 0)
                            if _c_read or _c_write:
                                logger.info(
                                    "[anthropic-cache] read=%s write=%s fresh_input=%s",
                                    _c_read, _c_write, _anth_input_tokens,
                                )
                        elif evt == "message_delta":
                            # message_stop closes transport, not generation success.
                            # Keep failure sticky across contradictory later deltas.
                            if "delta" in j:
                                delta = j["delta"]
                                if not isinstance(delta, dict):
                                    _anth_stop_unsuccessful = True
                                elif "stop_reason" in delta:
                                    reason = delta["stop_reason"]
                                    if (reason not in ("end_turn", "stop_sequence", "tool_use")
                                            or (_anth_stop_reason is not None
                                                and reason != _anth_stop_reason)):
                                        _anth_stop_unsuccessful = True
                                    _anth_stop_reason = reason
                            _u = j.get("usage") or {}
                            if not isinstance(_u, dict):
                                _u = {}
                            if "output_tokens" in _u:
                                _anth_usage_seen = True
                            _anth_output_tokens = _u.get("output_tokens", 0)
                        elif evt == "message_stop":
                            valid_reasons = ("tool_use",) if _anth_tool_blocks else ("end_turn", "stop_sequence")
                            if _anth_stop_unsuccessful or _anth_stop_reason not in valid_reasons:
                                yield _incomplete_stream_event(truncated=_anth_stop_reason == "max_tokens")
                                return
                            for tb in _anth_tool_blocks.values():
                                if not tb["arguments"]:
                                    tb["arguments"] = json.dumps(tb["initial_input"])
                            if _anth_open_blocks or not (
                                    _report_unreadable_calls
                                    or _native_stream_calls_valid(list(_anth_tool_blocks.values()))):
                                yield _incomplete_stream_event()
                                return
                            # Emit accumulated tool calls in OpenAI-compatible format
                            if _anth_tool_blocks:
                                calls = []
                                for idx in sorted(_anth_tool_blocks):
                                    tb = _anth_tool_blocks[idx]
                                    calls.append({
                                        "id": tb["id"],
                                        "name": tb["name"],
                                        "arguments": tb["arguments"],
                                    })
                                yield _tool_calls_event(calls)
                            normalized_usage = _normalize_usage_counts(
                                _anth_input_tokens,
                                _anth_output_tokens,
                            )
                            if normalized_usage and _anth_usage_seen:
                                _annotate_usage_model(
                                    normalized_usage,
                                    model,
                                    _anth_actual_model,
                                )
                                yield f'data: {json.dumps({"type": "usage", "data": normalized_usage})}\n\n'
                            yield "data: [DONE]\n\n"
                            return
                        elif evt == "error":
                            err = j.get("error") or {}
                            err_msg = err.get("message", "Unknown error") if isinstance(err, dict) else str(err)
                            status = _provider_stream_error_status(err, default=400)
                            yield f'event: error\ndata: {json.dumps({"error": err_msg, "status": status})}\n\n'
                            return
                    except json.JSONDecodeError:
                        if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                            raise _SSEFramingError("Malformed provider event") from None
                        continue
                yield _incomplete_stream_event()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if _precontent_attempt is not None and not response_started:
                _precontent_attempt["retry_after"] = ""
            _cooled = _mark_host_dead(target_url)
            _tail = f" — host cooled for {DEAD_HOST_COOLDOWN:.0f}s" if _cooled else " — transient, will retry"
            logger.warning(f"Anthropic stream connect to {target_url} failed: {e}{_tail}")
            yield f'event: error\ndata: {json.dumps({"error": f"Cannot reach {_host_key(target_url)}", "status": 503})}\n\n'
        except httpx.ReadTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Read timeout", "status": 504})}\n\n'
        except httpx.PoolTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Connection pool timeout", "status": 504})}\n\n'
        except httpx.WriteTimeout:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream timeout", "status": 504, "fallback_eligible": False})}\n\n'
        except httpx.ProtocolError:
            yield f'event: error\ndata: {json.dumps({"error": "Upstream protocol error", "status": 502, "fallback_eligible": False})}\n\n'
        except httpx.NetworkError:
            yield f'event: error\ndata: {json.dumps({"error": "Network error", "status": 502, "fallback_eligible": False})}\n\n'
        except Exception as e:
            logger.error(f"Anthropic stream error: {e}")
            yield f'event: error\ndata: {json.dumps({"error": _stream_failure_message(e), "status": 502, "fallback_eligible": False})}\n\n'
        return

    # ── OpenAI-compatible streaming ──
    # Accumulate native tool_calls across streaming chunks
    _tc_acc: Dict[int, Dict] = {}  # index -> {id, name, arguments}
    _termination = OpenAIStreamTermination()
    # Some OpenAI-compatible servers attach cumulative usage to output
    # deltas. Only the last output snapshot can describe the complete round.
    pending_output_usage = None
    separate_usage_seen = False
    _tc_last_idx = [-1]  # most-recently-touched slot, for providers that omit `index`
    _thinking_disabled = _normalize_thinking_mode(thinking_mode) == "off"
    _harmony_router = _HarmonyStreamRouter()
    _inline_thinking = _InlineThinkingStream()
    _actual_model = ""
    _actual_model_announced = False
    _response_id_announced = ""

    def _emit_tool_calls():
        """Build the tool_calls event string if any were accumulated."""
        if not _tc_acc:
            return None
        return _tool_calls_event([_tc_acc[i] for i in sorted(_tc_acc)])

    def _format_routed_content(parts: List[Tuple[str, bool]]) -> List[str]:
        events = []
        for part, is_thinking in parts:
            routed = [(part, True)] if is_thinking else _inline_thinking.feed(part)
            events.extend(_stream_delta_event(value, thinking=private)
                          for value, private in routed if not private or not _thinking_disabled)
        return events

    try:
        client = _d13_client if _d13_submission is not None else _get_http_client()
        h = await apply_kimi_code_headers_async(client, h, target_url)
        h = httpx.Headers(h)
        h["Accept-Encoding"] = "identity"
        if _d13_submission is not None:
            request_body = {"content": _d13_submission.body, "follow_redirects": False}
            _d13_submission.require_current(final=True)
        else:
            request_body = {"json": payload}
        async with _provider_stream_context(
            client, 'POST', target_url, headers=h, timeout=stream_timeout, **request_body,
        ) as r:
            response_started = True
            _clear_host_dead(target_url)
            if r.status_code != 200:
                raw = (await r.aread()).decode(errors="replace")
                if (r.status_code == 400 and provider == "openrouter" and _d13_submission is None
                        and _precontent_attempt is not None
                        and _openrouter_refused_disabled_reasoning(raw, payload, model, target_url)):
                    _precontent_attempt["mandatory_reasoning"] = True
                elif (r.status_code in (400, 500) and _d13_submission is None
                        and _precontent_attempt is not None
                        and is_local_endpoint(target_url)
                        and (
                            _local_thinking_effort_conflict(raw, payload, model, target_url)
                            or _local_rejected_cached_effort_none(
                                raw,
                                payload,
                                model,
                                target_url,
                                injected_from_cache=bool(
                                    _stream_payload_meta.get("local_cached_effort_none")
                                ),
                            )
                        )):
                    _precontent_attempt["local_thinking_conflict"] = True
                friendly = _format_upstream_error(r.status_code, raw, target_url)
                _note_precontent_http_failure(_precontent_attempt, r)
                yield f'event: error\ndata: {json.dumps({"status": r.status_code, "text": friendly})}\n\n'
                return

            from src.generation_budget import estimate_tool_schema_tokens
            from src.model_context import estimate_tokens

            first_token_budget = _first_token_timeout(
                target_url, timeout,
                estimate_tokens(messages) + estimate_tool_schema_tokens(payload.get("tools")),
            )
            prompt_processed = -1
            stream_received_event = False
            first_token_deadline = (
                time.monotonic() + first_token_budget
                if first_token_budget > 0
                else None
            )
            reader = _SSEStreamReader(r, tolerant=_completion is StreamCompletion.TEXT_COMPATIBILITY)
            done_seen = False
            primary = None
            while True:
                try:
                    event_name, data = await reader.next_event(
                        None if stream_received_event else first_token_deadline,
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise httpx.ReadTimeout("upstream emitted no first stream event") from exc
                data = data.strip()
                if event_name not in ("", "message", "error"):
                    if reader.tolerant:
                        continue  # display-only compatibility ignores foreign event types
                    raise _SSEFramingError("Malformed provider event")
                if data == "[DONE]" and event_name != "error":
                    if _termination.unsuccessful or not _termination.releases(
                            _tc_acc.values(), done=True, report_unreadable=_report_unreadable_calls):
                        yield _incomplete_stream_event(truncated=_termination.truncated)
                        return
                    done_seen = True
                    async for kind, payload_out in _openai_trailers(
                        reader, require_eof=_completion is not StreamCompletion.TEXT_COMPATIBILITY,
                        actual_model=_actual_model, requested_model=model,
                    ):
                        if kind != "usage":
                            yield "event: error\ndata: " + json.dumps(payload_out) + "\n\n"
                            return
                        separate_usage_seen = True
                        yield "data: " + json.dumps({"type": "usage", "data": payload_out}) + "\n\n"
                    break
                if event_name == "error":
                    kind, primary = _openai_trailer_payload(
                        event_name, data, actual_model=_actual_model, requested_model=model,
                    )
                    if kind != "error":
                        raise _SSEFramingError("Malformed provider event")
                    break
                try:
                    if data:
                        if _completion is not StreamCompletion.TEXT_COMPATIBILITY and not data.startswith("{"):
                            raise _SSEFramingError("Malformed provider event")
                        if data.startswith("{"):
                            j = json.loads(data)
                            if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                                _validate_openai_main_payload(j)
                            if j.get("error"):
                                err = j["error"]
                                status = _provider_stream_error_status(err, default=400)
                                message = err.get("message") if isinstance(err, dict) else str(err)
                                primary = {"error": message or "Upstream request failed", "status": status}
                                break
                            # Empty choice frames are commonly used as
                            # heartbeats by local gateways. Count only a
                            # real response/error/usage frame as the
                            # provider's first event.
                            choices = j.get("choices") or []
                            def _choice_has_meaningful_output(choice):
                                if not isinstance(choice, dict):
                                    return False
                                if choice.get("finish_reason") is not None:
                                    return True

                                def _meaningful(value):
                                    # Gate on usable content, not merely a
                                    # present field. Some local gateways
                                    # emit whitespace heartbeats as
                                    # ``content``; treating those as the
                                    # first event disables the watchdog
                                    # and can leave the request waiting
                                    # for the full stream timeout.
                                    if isinstance(value, str):
                                        return bool(value.strip())
                                    if isinstance(value, (list, tuple, dict)):
                                        return bool(value)
                                    return value is not None

                                for field in ("delta", "message"):
                                    value = choice.get(field) or {}
                                    if not isinstance(value, dict):
                                        continue
                                    if any(_meaningful(value.get(key)) for key in (
                                        "content",
                                        "tool_calls",
                                        "reasoning_content",
                                        "reasoning",
                                        "thinking",
                                    )):
                                        return True
                                # A role-only message is a normal stream
                                # preamble, not usable output. Treating it
                                # as meaningful disables the local
                                # first-event watchdog and can leave a
                                # request waiting for the full read timeout.
                                return False

                            # Match the first choice consumed below. A transport
                            # sentinel cannot override unsuccessful generation.
                            _termination.observe(choices)
                            has_meaningful_choice = any(
                                _choice_has_meaningful_output(choice)
                                for choice in choices
                            )
                            if os.getenv("ODYSSEUS_DEBUG_LLM_SHAPE", "").strip().lower() in {"1", "true", "yes", "on"}:
                                first_choice = choices[0] if choices and isinstance(choices[0], dict) else {}
                                first_delta = first_choice.get("delta") or {}
                                first_message = first_choice.get("message") or {}
                                logger.info(
                                    "[llm-first-token-frame] choices=%s meaningful=%s usage=%s error=%s choice_keys=%s delta_keys=%s message_keys=%s content_chars=%s tool_calls=%s finish=%s",
                                    len(choices), has_meaningful_choice, bool(j.get("usage")), bool(j.get("error")),
                                    sorted(first_choice), sorted(first_delta) if isinstance(first_delta, dict) else [],
                                    sorted(first_message) if isinstance(first_message, dict) else [],
                                    len(str(first_delta.get("content") or "")) if isinstance(first_delta, dict) else 0,
                                    len(first_delta.get("tool_calls") or []) if isinstance(first_delta, dict) else 0,
                                    first_choice.get("finish_reason"),
                                )
                            if has_meaningful_choice:
                                stream_received_event = True
                            progress = None if stream_received_event else _prompt_progress(j)
                            if progress is not None and progress["processed"] > prompt_processed:
                                prompt_processed = progress["processed"]
                                if first_token_deadline is not None:
                                    first_token_deadline = time.monotonic() + first_token_budget
                                yield f'data: {json.dumps({"type": "prompt_progress", **progress})}\n\n'
                            response_id = j.get("id")
                            if (
                                isinstance(response_id, str)
                                and response_id.strip()
                                and response_id.strip() != _response_id_announced
                            ):
                                _response_id_announced = response_id.strip()
                                yield f'data: {json.dumps({"type": "model_response_ref", "response_id": _response_id_announced, "model": str(j.get("model") or model)})}\n\n'
                            chunk_model = j.get("model")
                            if isinstance(chunk_model, str) and chunk_model.strip():
                                _actual_model = chunk_model.strip()
                                if (
                                    not _actual_model_announced
                                    and not _same_model_identity(_actual_model, model)
                                ):
                                    _actual_model_announced = True
                                    yield f'data: {json.dumps({"type": "model_actual", "requested_model": model, "model": _actual_model})}\n\n'
                            # Usage chunk (from stream_options)
                            _choices = j.get("choices") or []
                            _delta0 = _choices[0].get("delta") if (_choices and _choices[0] is not None) else None
                            _delta_has_output = isinstance(_delta0, dict) and (
                                _delta0.get("content")
                                or _delta0.get("reasoning_content")
                                or _delta0.get("reasoning")
                                or _delta0.get("thinking")
                                or _delta0.get("tool_calls")
                            )
                            u = j.get("usage")
                            _has_genuine_usage = (
                                isinstance(u, dict)
                                and (
                                    "prompt_tokens" in u
                                    or "completion_tokens" in u
                                )
                            )
                            if _delta_has_output:
                                pending_output_usage = None
                            _usage_data = _normalize_usage_counts(
                                u.get("prompt_tokens", 0), u.get("completion_tokens", 0),
                            ) if _has_genuine_usage else None
                            if _usage_data is not None:
                                # OpenRouter reports the actual USD cost of the
                                # turn in usage.cost — pass it through so the
                                # backend can persist real spend (estimator is
                                # the fallback, never the primary).
                                try:
                                    _cost = float(u.get("cost") or 0.0)
                                except (TypeError, ValueError, OverflowError):
                                    _cost = 0.0
                                # json.loads accepts Infinity and out-of-range
                                # literals; an infinite cost would reach clients
                                # as the non-standard token Infinity.
                                if math.isfinite(_cost) and _cost > 0:
                                    _usage_data["cost_usd"] = _cost
                                # llama.cpp puts a `timings` block alongside `usage` with the
                                # TRUE generation speed (predicted_per_second) — pure decode,
                                # excluding prefill/network. Pass it through so the UI shows the
                                # real gen t/s instead of recomputing tokens/wall-clock (which
                                # includes prefill and reads ~20-40% low). Prefill speed too.
                                _tm = j.get("timings")
                                if isinstance(_tm, dict):
                                    if _tm.get("predicted_per_second"):
                                        _usage_data["gen_tps"] = round(_tm["predicted_per_second"], 2)
                                    if _tm.get("prompt_per_second"):
                                        _usage_data["prefill_tps"] = round(_tm["prompt_per_second"], 2)
                                if _actual_model:
                                    _usage_data["model"] = _actual_model
                                    if not _same_model_identity(_actual_model, model):
                                        _usage_data["requested_model"] = model
                                if _delta_has_output:
                                    pending_output_usage = _usage_data
                                else:
                                    separate_usage_seen = True
                                    yield f'data: {json.dumps({"type": "usage", "data": _usage_data})}\n\n'
                            if "choices" in j:
                                _c0 = (j["choices"] or [None])[0]
                                if _c0 is None:
                                    continue
                                delta = _c0.get("delta") or {}
                                if isinstance(delta, dict):
                                    # Text content
                                    # Reasoning tokens (VLLM --reasoning-parser, e.g. Qwen3/DeepSeek-R1, Nemotron). vLLM 0.20.2 / NIM emit the field as `reasoning`; older builds use `reasoning_content`. Some OpenAI-compatible Ollama builds use `thinking`.
                                    reasoning = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking") or ""
                                    content = delta.get("content") or ""
                                    # Mistral structured content: content is a list of typed blocks
                                    # ({"type": "thinking", ...}, {"type": "text", ...}). Split into
                                    # reasoning + text so thinking streams into the thinking panel.
                                    if isinstance(content, list):
                                        text_part, thinking_part = _normalize_mistral_content(content)
                                        if thinking_part:
                                            reasoning = (reasoning + thinking_part) if reasoning else thinking_part
                                        content = text_part
                                    # DeepSeek may return reasoning_content even when the
                                    # caller requests thinking=off, and its API requires that
                                    # exact field on subsequent tool rounds. Preserve it in the
                                    # reasoning channel for protocol continuity; consumers keep
                                    # reasoning out of the visible final answer.
                                    if reasoning and (
                                        _normalize_thinking_mode(thinking_mode) != "off"
                                        or "deepseek" in str(model or "").lower()
                                    ):
                                        _degenerate = degenerate_guard.check(reasoning)
                                        if _degenerate:
                                            yield _degenerate
                                            return
                                        yield _stream_delta_event(reasoning, thinking=True)
                                    content = _strip_visible_chat_template_artifacts(content)
                                    if content:
                                        _degenerate = degenerate_guard.check(content)
                                        if _degenerate:
                                            yield _degenerate
                                            return
                                        for event in _format_routed_content(_harmony_router.feed(content)):
                                            yield event
                                    # Native tool calls — accumulate across chunks
                                    for tc in delta.get("tool_calls") or []:
                                        if tc is None:
                                            continue
                                        func = tc.get("function") or {}
                                        raw_idx = tc.get("index")
                                        if raw_idx is None:
                                            # Gemini's OpenAI-compat layer omits `index` on
                                            # parallel tool calls (every delta arrives as
                                            # index=None) and sends each call complete in one
                                            # delta. Without this, all parallel calls collide
                                            # into slot 0 — later calls overwrite the first's
                                            # name and CORRUPT its arguments by concatenation,
                                            # so only one malformed call survives and the
                                            # follow-up round 400s. A function name marks the
                                            # start of a new call → allocate a fresh slot;
                                            # an arg-only continuation attaches to the last.
                                            if func.get("name") or _tc_last_idx[0] < 0:
                                                # Next free slot ABOVE any existing key (not
                                                # len()), so a provider mixing integer indices
                                                # with index=None can never collide.
                                                idx = max(_tc_acc, default=-1) + 1
                                            else:
                                                idx = _tc_last_idx[0]
                                        else:
                                            idx = raw_idx
                                        _tc_last_idx[0] = idx
                                        if idx not in _tc_acc:
                                            _tc_acc[idx] = {"id": "", "name": "", "arguments": ""}
                                        if tc.get("id"):
                                            _tc_acc[idx]["id"] = tc["id"]
                                        # Gemini 3 returns an opaque thought_signature in
                                        # extra_content on the function-call delta. It MUST be
                                        # echoed back on the assistant tool_call next round or the
                                        # follow-up request 400s ("Function call is missing a
                                        # thought_signature"). Preserve it verbatim; other
                                        # providers never send it, so this is a no-op for them.
                                        if tc.get("extra_content"):
                                            _tc_acc[idx]["extra_content"] = tc["extra_content"]
                                        if func.get("name"):
                                            # Map harmony aliases back to real
                                            # tool names before anything
                                            # downstream sees them.
                                            _tc_acc[idx]["name"] = _unalias_harmony_tool_name(func["name"], model)
                                        if "arguments" in func:
                                            # Guard against a null arguments delta: `func` can be
                                            # {"arguments": None} (JSON null), and a raw `+= None`
                                            # raises TypeError that the broad except swallows,
                                            # silently dropping the rest of the chunk. Matches the
                                            # Anthropic accumulator (`partial = ... or ""`) above.
                                            _tc_acc[idx]["arguments"] += func["arguments"] or ""
                                            # Stream tool arg deltas for doc tools
                                            if func["arguments"] and _tc_acc[idx].get("name") in ("create_document", "update_document", "edit_document"):
                                                yield f'data: {json.dumps({"type": "tool_call_delta", "index": idx, "name": _tc_acc[idx]["name"], "arg_delta": func["arguments"]})}\n\n'
                            elif "text" in j:
                                if j["text"]:
                                    for event in _format_routed_content(_harmony_router.feed(j["text"])):
                                        yield event
                        else:
                            if data.strip():
                                stream_received_event = True
                                for event in _format_routed_content(_harmony_router.feed(data)):
                                    yield event
                except Exception:
                    if _completion is not StreamCompletion.TEXT_COMPATIBILITY:
                        raise _SSEPayloadError("Malformed provider event") from None
                    logger.exception("Error parsing stream data")
                    continue

            if primary is not None:
                if _completion is StreamCompletion.STRICT:
                    # A failed generation needs no EOF to fail. Observe only
                    # immediate diagnostics while retaining its first status.
                    async for kind, diagnostic in _openai_trailers(
                        reader, require_eof=False, actual_model=_actual_model, requested_model=model,
                    ):
                        if kind == "framing":
                            primary["secondary_framing_error"] = diagnostic["error"]
                yield "event: error\ndata: " + json.dumps(primary) + "\n\n"
                return

            if not done_seen:
                if (_termination.unsuccessful
                        or (_completion is StreamCompletion.STRICT and not _termination.confirmed)
                        or not stream_received_event
                        or not _termination.releases(
                            _tc_acc.values(), done=False, report_unreadable=_report_unreadable_calls)):
                    yield _incomplete_stream_event(truncated=_termination.truncated)
                    return
                if _completion is StreamCompletion.LEGACY_AGENT and not _termination.confirmed:
                    yield _UNCONFIRMED_PROVIDER_EOF
        for event in _format_routed_content(_harmony_router.flush()):
            yield event
        for value, private in _inline_thinking.feed("", final=True):
            if not private or not _thinking_disabled:
                yield _stream_delta_event(value, thinking=private)
        if pending_output_usage is not None and not separate_usage_seen:
            yield f'data: {json.dumps({"type": "usage", "data": pending_output_usage})}\n\n'
        tc_event = _emit_tool_calls()
        if tc_event:
            yield tc_event
        yield "data: [DONE]\n\n"

    except ProviderTransportCleanupError:
        if _completion is StreamCompletion.STRICT:
            raise
        yield _trailer_error_chunk("Provider transport cleanup failed")
    except _SSEFramingError as exc:
        if _d13_submission is not None and isinstance(exc, _SSEPayloadError):
            # Preserve held recovery handling for main-payload parse failures.
            raise
        yield _trailer_error_chunk(str(exc))
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        if _d13_submission is not None:
            raise
        if _precontent_attempt is not None and not response_started:
            _precontent_attempt["retry_after"] = ""
        _cooled = _mark_host_dead(target_url)
        _tail = f" — host cooled for {DEAD_HOST_COOLDOWN:.0f}s" if _cooled else " — transient, will retry"
        logger.warning(f"Stream connect to {target_url} failed: {e}{_tail}")
        yield f'event: error\ndata: {json.dumps({"error": f"Cannot reach {_host_key(target_url)}", "status": 503})}\n\n'
    except httpx.ReadTimeout as exc:
        if _d13_submission is not None:
            raise
        # Some self-hosted OpenAI-compatible servers accept a multimodal
        # follow-up but never emit its first SSE event.  Retry once without
        # llama.cpp/LM Studio cache affinity: the conversation is still sent
        # in full, while a stale KV slot cannot poison the retry.  Limit this
        # to a silent first-event timeout; never replay a stream after output
        # has already reached the caller.
        if (
            _retry_silent_local
            and _completion is not StreamCompletion.STRICT
            and not locals().get("stream_received_event", True)
            and locals().get("first_token_budget", 0) > 0
            and _is_managed_stream_endpoint(target_url)
        ):
            logger.warning(
                "Local stream emitted no first event; retrying once without cache affinity: %s",
                _host_key(target_url),
            )
            async with aclosing(_stream_llm_inner(
                url,
                model,
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                headers=headers,
                timeout=timeout,
                prompt_type=prompt_type,
                tools=tools,
                session_id=None,
                tool_choice_none=tool_choice_none,
                thinking_mode=thinking_mode,
                _retry_silent_local=False,
                _completion=_completion,
            )) as retry_stream:
                async for retry_chunk in retry_stream:
                    yield retry_chunk
            return
        logger.warning("LLM stream read timeout: %s", exc)
        yield f'event: error\ndata: {json.dumps({"error": "Read timeout", "status": 504})}\n\n'
    except httpx.PoolTimeout:
        if _d13_submission is not None:
            raise
        yield f'event: error\ndata: {json.dumps({"error": "Connection pool timeout", "status": 504})}\n\n'
    except httpx.WriteTimeout:
        if _d13_submission is not None:
            raise
        yield f'event: error\ndata: {json.dumps({"error": "Upstream timeout", "status": 504, "fallback_eligible": False})}\n\n'
    except httpx.ProtocolError:
        if _d13_submission is not None:
            raise
        yield f'event: error\ndata: {json.dumps({"error": "Upstream protocol error", "status": 502, "fallback_eligible": False})}\n\n'
    except httpx.NetworkError:
        if _d13_submission is not None:
            raise
        yield f'event: error\ndata: {json.dumps({"error": "Network error", "status": 502, "fallback_eligible": False})}\n\n'
    except Exception as e:
        if _d13_submission is not None:
            raise
        logger.error(f"Stream error: {e}")
        yield f'event: error\ndata: {json.dumps({"error": _stream_failure_message(e), "status": 502, "fallback_eligible": False})}\n\n'


def _stream_failure_message(error: BaseException) -> str:
    """Client-facing text for an unexpected streaming failure.

    The raw exception can carry request URLs, local paths or provider internals;
    callers log it server-side and stream only this generic message, like the
    named transport failures above it.
    """
    return f"Model stream failed ({type(error).__name__})"


def _summarize_stream_error(err_chunk: Optional[str]) -> str:
    """Pull a short human reason out of an `event: error` SSE chunk for the
    fallback notice. Returns a generic message if it can't be parsed."""
    if not err_chunk:
        return "primary model failed"
    try:
        for line in err_chunk.split("\n"):
            if line.startswith("data: "):
                j = json.loads(line[6:])
                txt = j.get("text") or j.get("error") or ""
                status = j.get("status")
                msg = (f"HTTP {status}: " if status else "") + str(txt)
                return msg[:200].strip() or "primary model failed"
    except Exception:
        pass
    return "primary model failed"


def _stream_error_status(err_chunk: Optional[str]) -> Optional[int]:
    """Return the integer status from an SSE error chunk when present."""

    if not err_chunk:
        return None
    try:
        for line in err_chunk.split("\n"):
            if not line.startswith("data: "):
                continue
            status = json.loads(line[6:]).get("status")
            return _normalize_http_status(status)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return None


def _stream_error_fallback_override(err_chunk: Optional[str]) -> Optional[bool]:
    """Return an adapter's explicit eligibility decision when present."""

    if not err_chunk:
        return None
    try:
        for line in err_chunk.split("\n"):
            if not line.startswith("data: "):
                continue
            value = json.loads(line[6:]).get("fallback_eligible")
            return value if isinstance(value, bool) else None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return None


def _stream_error_text(err_chunk: Optional[str]) -> str:
    """Collect provider error fields used by context-window recovery."""

    if not err_chunk:
        return ""
    parts = []
    try:
        for line in err_chunk.splitlines():
            if not line.startswith("data: "):
                continue
            payload = json.loads(line[6:])
            if not isinstance(payload, dict):
                continue
            for key in ("text", "error", "raw", "message", "detail"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
                elif isinstance(value, dict):
                    parts.append(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError, json.JSONDecodeError):
        return err_chunk
    return "\n".join(parts) or err_chunk


def _is_degenerate_stream_error(err_chunk: Optional[str]) -> bool:
    text = _stream_error_text(err_chunk).lower()
    return "stopped generation:" in text and "started repeating tokens" in text


def _debug_llm_request_shape(payload: Dict, *, provider: str, target_url: str) -> None:
    """Log a redacted request fingerprint when explicitly enabled.

    This is intentionally structural: prompt text, image data, headers, and
    credentials are never logged.
    """
    if os.getenv("ODYSSEUS_DEBUG_LLM_SHAPE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    messages = payload.get("messages") or []
    shapes = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        images = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image_url"]
        image_chars = 0
        for block in images:
            url = ((block.get("image_url") or {}).get("url") or "")
            if isinstance(url, str) and "," in url:
                image_chars += len(url.split(",", 1)[1])
        shapes.append({
            "role": message.get("role"),
            "content_type": type(content).__name__,
            "text_chars": len(content) if isinstance(content, str) else sum(
                len(str(b.get("text") or "")) for b in blocks if isinstance(b, dict)
            ),
            "blocks": [b.get("type") for b in blocks if isinstance(b, dict)],
            "image_count": len(images),
            "image_base64_chars": image_chars,
            "tool_calls": len(message.get("tool_calls") or []),
        })
    logger.info(
        "[llm-shape] provider=%s target=%s messages=%s tools=%s top_keys=%s shapes=%s",
        provider, _host_key(target_url), len(messages), len(payload.get("tools") or []),
        sorted(str(key) for key in payload if key not in {"messages", "tools"}), shapes,
    )


_NATIVE_TOOLS_REJECTED = re.compile(
    r"enable-auto-tool-choice|tool[-_]call[-_]parser|requires --jinja|"
    r"(?:tools?|tool[ _]choice|(?:tool|function)[ _]calling) (?:is|are) not (?:supported|enabled)|"
    r"does not support (?:tools?|tool use|(?:tool|function) calling)\b|"
    r"no endpoints found that support tool use|"
    r"function tools with reasoning_effort are not supported")


def native_tools_rejected(err_chunk: Optional[str]) -> bool:
    """Whether a provider refused the request because of its function schemas."""
    text = _stream_error_text(err_chunk).lower().replace("`", "")
    return bool(_NATIVE_TOOLS_REJECTED.search(text))


async def _stream_candidate_with_context_recovery(
    url: str,
    model: str,
    messages: List[Dict],
    headers: Optional[Dict],
    kwargs: Dict,
    retry_degenerate_stream_once: bool = False,
    retry_transient_precontent: bool = False,
    requested_max_tokens: Optional[int] = None,
):
    """Retry recoverable pre-content request-shape rejections once per kind."""

    from src.generation_budget import (
        context_safety_margin,
        estimate_multimodal_image_tokens,
        estimate_shortfall,
        estimate_tool_schema_tokens,
        plan_context_recovery,
    )

    candidate_messages = messages
    candidate_kwargs = dict(kwargs)
    context_recovery_attempts = 0
    recovery_context_limit: Optional[int] = None
    degenerate_recovery_attempted = False
    availability_recovery_attempted = False
    reasoning_recovery_attempted = False
    # The part of the provider's token count that our estimate sees.
    shortfall = 1.0

    def trimmed(source: List[Dict], limit: int, max_images: Optional[int], share: float) -> List[Dict]:
        """Fit a rejected history into *share* of the window the provider reported."""
        from src.context_compactor import prune_multimodal_images, trim_for_context

        if max_images is not None:
            source = prune_multimodal_images(source, max_images=max_images)
        # The trim sees text only. The provider adds tool definitions and image
        # patches later, so their cost comes off the room for messages first.
        window = int(share * max(
            1,
            limit
            - estimate_tool_schema_tokens(candidate_kwargs.get("tools"))
            - estimate_multimodal_image_tokens(source),
        ))
        reserve = int(candidate_kwargs.get("max_tokens") or 1) + context_safety_margin(limit)
        room = window - reserve
        if room > 0:
            # The trim counts in our estimate, the limit in the provider's tokens.
            window = reserve + int(room * shortfall)
        return trim_for_context(source, max(1, window), reserve_tokens=reserve)

    while True:
        emitted = False
        pending = []
        retry = False
        hold_attempt = retry_degenerate_stream_once and not degenerate_recovery_attempted
        held_output = []
        candidate_stream = stream_llm(
            url,
            model,
            candidate_messages,
            headers=headers,
            **candidate_kwargs,
        )
        try:
            async for chunk in candidate_stream:
                if (
                    hold_attempt
                    and chunk.startswith("event: error")
                    and _is_degenerate_stream_error(chunk)
                ):
                    degenerate_recovery_attempted = True
                    retry = True
                    held_output.clear()
                    pending.clear()
                    candidate_messages = [
                        *candidate_messages,
                        {
                            "role": "system",
                            "content": (
                                "The previous generation entered a repetition loop. "
                                "Retry the requested action concisely, avoid repeated "
                                "phrases, and emit a tool call as soon as one is needed."
                            ),
                        },
                    ]
                    logger.warning(
                        "[degenerate-recovery] retrying model=%s after repeated output",
                        model,
                    )
                    break
                event_data = {}
                is_done = chunk.startswith("data: [DONE]")
                if chunk.startswith("data: ") and not is_done:
                    try:
                        event_data = json.loads(chunk[6:])
                    except (TypeError, ValueError, json.JSONDecodeError):
                        pass
                if event_data.get("type") == "prompt_progress":
                    yield chunk
                    continue
                substantive = (
                    isinstance(event_data.get("delta"), str)
                    and bool(event_data["delta"].strip())
                ) or (
                    event_data.get("type") == "tool_calls"
                    and bool(event_data.get("calls"))
                )

                if (
                    chunk.startswith("event: error")
                    and not emitted
                    and not reasoning_recovery_attempted
                    and "reasoning_effort" in _stream_error_text(chunk).lower()
                ):
                    reasoning_recovery_attempted = True
                    candidate_kwargs = {
                        key: value
                        for key, value in candidate_kwargs.items()
                        if key != "reasoning_effort"
                    }
                    logger.warning(
                        "[reasoning-recovery] provider rejected reasoning_effort for "
                        "model=%s; retrying without reasoning_effort",
                        model,
                    )
                    retry = True
                    break

                if (
                    chunk.startswith("event: error")
                    and not emitted
                    and recovery_context_limit is not None
                    and context_recovery_attempts < 2
                    and _stream_error_status(chunk) in {502, 503, 504}
                ):
                    # Some OpenAI-compatible servers close the retry stream
                    # while rebuilding a context-rejected request, surfacing a
                    # transport error rather than a second structured 400.
                    # We have already proved this request overflowed, so one
                    # final, bounded recovery is safer than treating that
                    # protocol wrapper as an unrelated endpoint failure. Drop
                    # inline pixels (tool text/provenance remains) and trim
                    # text more deeply; never loop this path indefinitely.
                    context_recovery_attempts += 1
                    candidate_messages = trimmed(
                        candidate_messages, recovery_context_limit, max_images=0, share=0.5)
                    logger.warning(
                        "[context-recovery] retrying model=%s after post-overflow transport "
                        "error with no inline images attempt=%s",
                        model,
                        context_recovery_attempts,
                    )
                    retry = True
                    break

                if (
                    chunk.startswith("event: error")
                    and not emitted
                    and retry_transient_precontent
                    and not availability_recovery_attempted
                    and _stream_error_status(chunk) in {502, 503, 504, 529}
                    and _stream_error_fallback_override(chunk) is not False
                ):
                    availability_recovery_attempted = True
                    logger.warning(
                        "[availability-recovery] retrying model=%s after pre-content HTTP %s",
                        model,
                        _stream_error_status(chunk),
                    )
                    await asyncio.sleep(LLMConfig.RETRY_DELAY)
                    retry = True
                    break

                if (
                    chunk.startswith("event: error")
                    and not emitted
                    and context_recovery_attempts < 2
                ):
                    failed_max = candidate_kwargs.get("max_tokens", LLMConfig.DEFAULT_MAX_TOKENS)
                    plan = plan_context_recovery(
                        _stream_error_text(chunk),
                        failed_max,
                        candidate_messages,
                        candidate_kwargs.get("tools"),
                        requested_max_tokens=requested_max_tokens,
                    )
                    if plan is not None:
                        context_recovery_attempts += 1
                        recovery_context_limit = plan.context_limit
                        candidate_kwargs["max_tokens"] = plan.max_tokens
                        if plan.context_limit:
                            shortfall = estimate_shortfall(
                                plan.observed_input_tokens,
                                candidate_messages,
                                candidate_kwargs.get("tools"),
                            )
                            # Provider tokenizers can exceed our estimate
                            # substantially for media/tool-heavy prompts, so a
                            # second overflow gets one bounded visual prune and
                            # a deeper text trim.
                            again = context_recovery_attempts > 1
                            candidate_messages = trimmed(
                                candidate_messages, plan.context_limit,
                                max_images=4 if again else None, share=0.7 if again else 1.0)
                        logger.warning(
                            "[context-recovery] retrying model=%s max_tokens=%s -> %s "
                            "context=%s observed_input=%s attempt=%s",
                            model,
                            failed_max,
                            plan.max_tokens,
                            plan.context_limit,
                            plan.observed_input_tokens,
                            context_recovery_attempts,
                        )
                        retry = True
                        break

                if substantive and not emitted:
                    if hold_attempt:
                        held_output.extend(pending)
                    else:
                        for buffered in pending:
                            yield buffered
                    pending.clear()
                    emitted = True

                if substantive or emitted or chunk.startswith("event: error"):
                    if hold_attempt:
                        held_output.append(chunk)
                    else:
                        yield chunk
                else:
                    pending.append(chunk)
        finally:
            close_candidate = getattr(candidate_stream, "aclose", None)
            if callable(close_candidate):
                try:
                    await close_candidate()
                except Exception as close_error:
                    logger.warning(
                        "[context-recovery] failed to close model=%s stream: %s",
                        model,
                        type(close_error).__name__,
                    )

        if retry:
            continue
        if hold_attempt:
            held_output.extend(pending)
            for buffered in held_output:
                yield buffered
        else:
            for buffered in pending:
                yield buffered
        return


def _request_factory_error_chunk(error: Exception, status: Optional[int]) -> str:
    """Convert route-request preparation failures into a safe SSE error."""

    wire_status = status if status is not None else 500
    payload = {
        "error": f"Model request preparation failed (HTTP {wire_status})",
        "status": wire_status,
    }
    override = getattr(error, "fallback_eligible", None)
    if isinstance(override, bool):
        payload["fallback_eligible"] = override
    elif status is None:
        # An unclassified internal/configuration failure must never become an
        # availability fallback merely because its safe wire status is 500.
        payload["fallback_eligible"] = False
    return f'event: error\ndata: {json.dumps(payload)}\n\n'


# Symbolic-only rate-limit statuses providers emit without a numeric code.
# RESOURCE_EXHAUSTED is the gRPC/Google symbol for 429; the other two appear
# in OpenAI-compatible proxies. Any other symbolic status still fails closed.
_SYMBOLIC_RATE_LIMIT_STATUSES = frozenset({
    "RATE_LIMITED",
    "RATE_LIMIT_EXCEEDED",
    "RESOURCE_EXHAUSTED",
})


def _provider_stream_error_status(error, *, default: int = 400) -> int:
    """Classify structured provider stream errors without making them eligible by default.

    Some streaming APIs report an HTTP 200 handshake and put the real failure
    in a later event. Unknown application errors are request failures, not
    availability evidence; only explicit transient/server markers become 5xx
    or rate-limit statuses.
    """

    if isinstance(error, dict):
        # A structured numeric status is authoritative. Text heuristics are
        # only a fallback for providers that omit it.
        saw_explicit_status = False
        symbolic_rate_limited = False
        for key in ("status", "status_code", "http_status", "code"):
            if key not in error:
                continue
            value = error.get(key)
            if value is None:
                continue
            # Google-style errors use a symbolic ``status`` together with a
            # numeric HTTP ``code``.  A symbolic ``code`` remains part of the
            # marker heuristics below; it is not itself an explicit status.
            if key != "code":
                saw_explicit_status = True
            if (
                key == "status"
                and isinstance(value, str)
                and value.strip().upper() in _SYMBOLIC_RATE_LIMIT_STATUSES
            ):
                # Only availability evidence when no numeric status follows:
                # a payload pairing a symbolic status with e.g. code=401 must
                # surface the numeric truth, not advance fallback.
                symbolic_rate_limited = True
                continue
            status = _normalize_http_status(value)
            if status is not None:
                return status
        if symbolic_rate_limited:
            return 429
        if saw_explicit_status:
            return default
        marker = " ".join(str(error.get(key) or "") for key in ("type", "code", "message")).lower()
    else:
        marker = str(error or "").lower()

    if "insufficient_quota" in marker or "billing" in marker:
        return 402
    if any(token in marker for token in ("authentication", "unauthorized", "invalid api key", "invalid_api_key")):
        return 401
    if any(token in marker for token in ("permission", "forbidden")):
        return 403
    if any(token in marker for token in ("not_found", "not found", "unknown model")):
        return 404
    if any(token in marker for token in ("invalid_request", "invalid request", "unsupported", "malformed", "bad request")):
        return 400
    if any(token in marker for token in ("rate_limit", "rate limit", "too many requests")):
        return 429
    if any(token in marker for token in ("overloaded", "over capacity")):
        return 529
    if any(token in marker for token in ("timeout", "timed out")):
        return 504
    if any(token in marker for token in ("api_error", "server_error", "server error", "internal error", "temporarily unavailable")):
        return 500

    return default


async def stream_llm_with_fallback(candidates, messages, **kwargs):
    """Wrap stream_llm with an ordered fallback chain.

    `candidates` is a list of (url, model, headers). Each is tried in order,
    but only retried on an eligible *pre-content* failure. Callers can restrict
    errors with ``fallback_statuses`` and disable empty-completion switching
    with ``fallback_on_empty=False``. Omitting both preserves the generic
    fallback behavior for non-foreground call sites.
    Metadata is held until substantive output commits the candidate.
    Once a candidate has emitted real output we never switch (that would
    duplicate streamed tokens); a later error from that candidate passes
    through unchanged. The dead-host cooldown in stream_llm makes repeat
    attempts at an offline primary effectively instant.

    Yields the same SSE chunk protocol as stream_llm.
    """
    fallback_statuses = kwargs.pop("fallback_statuses", None)
    fallback_on_empty = bool(kwargs.pop("fallback_on_empty", True))
    candidate_request_factory = kwargs.pop("candidate_request_factory", None)
    candidate_route_descriptors = kwargs.pop("candidate_route_descriptors", None)
    retry_degenerate_stream_once = bool(
        kwargs.pop("retry_degenerate_stream_once", False)
    )
    strict_settlement = kwargs.get("_completion") is StreamCompletion.STRICT
    eligible_statuses = None if fallback_statuses is None else frozenset(fallback_statuses)

    raw_candidates = list(candidates or [])
    if not raw_candidates or not _candidate_is_configured(raw_candidates[0]):
        yield f'event: error\ndata: {json.dumps({"error": "Selected model endpoint is not configured", "status": 400, "fallback_eligible": False})}\n\n'
        return
    cands, route_descriptors = _dedupe_model_candidates_with_descriptors(
        raw_candidates,
        candidate_route_descriptors,
    )

    primary_model = cands[0][1]
    primary_route = route_descriptors[0]
    last_error = None
    failures = []
    for i, (url, model, headers) in enumerate(cands):
        is_last = (i == len(cands) - 1)
        emitted = False
        retried = False
        pending_metadata = []
        candidate_messages = messages
        candidate_kwargs = kwargs
        if candidate_request_factory is not None:
            try:
                # The factory fits the messages to the window. Look it up here,
                # where waiting for the model server does not stop other requests.
                await asyncio.to_thread(get_context_length, url, model)
                request = candidate_request_factory(i, url, model, headers) or {}
                if hasattr(request, "__await__"):
                    request = await request
                candidate_messages = request.get("messages", messages)
                candidate_kwargs = {**kwargs, **(request.get("kwargs") or {})}
            except Exception as error:
                status = _nonstream_error_status(error)
                eligibility_override = getattr(error, "fallback_eligible", None)
                eligible = (
                    True
                    if eligible_statuses is None
                    else (
                        eligibility_override
                        if isinstance(eligibility_override, bool)
                        else status in eligible_statuses
                    )
                )
                error_chunk = _request_factory_error_chunk(error, status)
                if not is_last and eligible:
                    last_error = error_chunk
                    failures.append({
                        "candidate_index": i,
                        "model": model,
                        "status": status,
                        "reason": _summarize_stream_error(error_chunk),
                    })
                    tag = "primary" if i == 0 else "candidate"
                    logger.warning(
                        "[fallback] %s %s request preparation failed with "
                        "eligible status %s; trying next",
                        tag,
                        model,
                        status,
                    )
                    continue
                yield error_chunk
                return
        try:
            requested_max_tokens = int(
                candidate_kwargs.get("max_tokens", LLMConfig.DEFAULT_MAX_TOKENS) or 0
            )
        except (TypeError, ValueError):
            requested_max_tokens = 0
        default_budget = await asyncio.to_thread(_default_output_budget, url, model, requested_max_tokens)
        if default_budget != requested_max_tokens:
            requested_max_tokens = default_budget
            candidate_kwargs = {**candidate_kwargs, "max_tokens": default_budget}
        if requested_max_tokens > 0:
            try:
                from src.generation_budget import fit_output_token_budget

                bounded_max_tokens = fit_output_token_budget(
                    requested_max_tokens,
                    await asyncio.to_thread(get_context_length, url, model),
                    candidate_messages,
                    candidate_kwargs.get("tools"),
                )
            except Exception:
                bounded_max_tokens = requested_max_tokens
            if 0 < bounded_max_tokens < requested_max_tokens:
                candidate_kwargs = {
                    **candidate_kwargs,
                    "max_tokens": bounded_max_tokens,
                }

        candidate_stream = stream_llm(
            url, model, candidate_messages, headers=headers, **candidate_kwargs,
        ) if strict_settlement else _stream_candidate_with_context_recovery(
            url,
            model,
            candidate_messages,
            headers=headers,
            kwargs=candidate_kwargs,
            requested_max_tokens=requested_max_tokens,
            retry_degenerate_stream_once=retry_degenerate_stream_once,
            retry_transient_precontent=len(cands) == 1,
        )
        try:
            async for chunk in candidate_stream:
                if chunk.startswith("event: error"):
                    status = _stream_error_status(chunk)
                    eligibility_override = _stream_error_fallback_override(chunk)
                    eligible = (
                        True
                        if eligible_statuses is None
                        else (
                            eligibility_override
                            if eligibility_override is not None
                            else status in eligible_statuses
                        )
                    )
                    if not emitted and not is_last and eligible:
                        # Pre-content failure with fallbacks left — swallow and
                        # move to the next candidate.
                        last_error = chunk
                        failures.append({
                            "candidate_index": i,
                            "model": model,
                            "status": status,
                            "reason": _summarize_stream_error(chunk),
                        })
                        retried = True
                        if i == 0:
                            logger.warning(f"[fallback] primary {model} failed before output; trying fallback")
                        else:
                            logger.warning(f"[fallback] candidate {model} failed; trying next")
                        break
                    if not emitted:
                        # A last-candidate error is already the clearest terminal
                        # result; do not append an empty-completion error as well.
                        yield chunk
                        return
                    yield chunk
                    continue

                event_data = {}
                is_done = chunk.startswith("data: [DONE]")
                if chunk.startswith("data: ") and not is_done:
                    try:
                        event_data = json.loads(chunk[6:])
                    except Exception:
                        pass
                malformed = not isinstance(event_data, dict)
                if malformed:
                    event_data = {}

                delta = event_data.get("delta")
                event_type = event_data.get("type")
                substantive = (
                    isinstance(delta, str) and bool(delta.strip())
                ) or (
                    event_type == "tool_calls"
                    and bool(event_data.get("calls"))
                )
                if event_type == "prompt_progress":
                    # Only useful while it happens, and says nothing about whether
                    # this candidate will answer.
                    yield chunk
                    continue
                if strict_settlement:
                    if event_type == "usage":
                        # A candidate can report billable work before failing
                        # without providing semantic output.
                        yield chunk
                        continue
                    if is_done or malformed or (
                        chunk.startswith("data: ") and event_type not in ("model_actual", "model_response_ref")
                    ):
                        # Preserve the first semantic frame, including empty
                        # deltas, fragments and malformed provider payloads.
                        # A later error must be handled by the same round.
                        substantive = True

                if substantive and not emitted:
                    # First real output from a NON-primary candidate: tell the client
                    # the selected model failed and another answered. Without this the
                    # fallback is invisible — a misconfigured provider looks like it
                    # works because the reply is shown under the originally selected
                    # model's name (e.g. a Bedrock/Claude endpoint that 400s every
                    # request but appears fine because another model silently answered).
                    if i > 0:
                        primary_reason = (
                            failures[0]["reason"]
                            if failures
                            else _summarize_stream_error(last_error)
                        )
                        yield ('data: ' + json.dumps({
                            "type": "fallback",
                            "selected_model": primary_model,
                            "answered_by": model,
                            "selected_endpoint_id": primary_route.get("endpoint_id"),
                            "selected_endpoint_label": primary_route.get("endpoint_label"),
                            "selected_endpoint_cost_tracked": primary_route.get("endpoint_cost_tracked"),
                            "answered_by_endpoint_id": route_descriptors[i].get("endpoint_id"),
                            "answered_by_endpoint_label": route_descriptors[i].get("endpoint_label"),
                            "answered_by_endpoint_cost_tracked": route_descriptors[i].get("endpoint_cost_tracked"),
                            "candidate_index": i,
                            "reason": primary_reason,
                            "failures": [
                                {
                                    "candidate_index": failure["candidate_index"],
                                    "model": failure["model"],
                                    "status": failure["status"],
                                }
                                for failure in failures
                            ],
                        }) + '\n\n')
                    # Metadata must not commit a candidate. Once real output arrives,
                    # flush it after any fallback notice and before the output itself.
                    for metadata_chunk in pending_metadata:
                        yield metadata_chunk
                    pending_metadata.clear()
                    emitted = True

                if substantive or emitted:
                    yield chunk
                elif not is_done:
                    pending_metadata.append(chunk)
        finally:
            close_candidate = getattr(candidate_stream, "aclose", None)
            if callable(close_candidate):
                try:
                    await close_candidate()
                except Exception as close_error:
                    if strict_settlement:
                        raise
                    logger.warning(
                        "[fallback] failed to close candidate %s stream: %s",
                        model,
                        type(close_error).__name__,
                    )

        if emitted:
            return
        if retried:
            continue
        if not is_last and fallback_on_empty:
            last_error = f'event: error\ndata: {json.dumps({"error": f"Model {model} returned no substantive output", "status": 502})}\n\n'
            failures.append({
                "candidate_index": i,
                "model": model,
                "status": 502,
                "reason": _summarize_stream_error(last_error),
            })
            tag = "primary" if i == 0 else "candidate"
            logger.warning(f"[fallback] {tag} {model} returned no substantive output; trying next")
            continue
        if not is_last:
            yield f'event: error\ndata: {json.dumps({"error": f"Model {model} returned no substantive output", "status": 502})}\n\n'
            return
        yield f'event: error\ndata: {json.dumps({"error": "All model candidates returned no substantive output", "status": 502})}\n\n'
        return
