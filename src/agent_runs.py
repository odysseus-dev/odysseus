"""Detached agent-run manager.

Keeps an agent/chat stream running server-side after the SSE client disconnects
(tab close, navigate away, refresh). The streaming generator is drained by a
background asyncio task into a per-session replay buffer; SSE clients SUBSCRIBE
to that buffer (replay everything so far, then live). Closing the SSE only drops
the subscriber — the drain task keeps going.

The wrapped generator already persists the assistant message to the session on
completion, so reopening the session shows the finished result even if nobody
was connected when it finished. Reconnecting mid-run replays the buffer + streams
live (pick up where it is).

Durability scope: in-memory, survives as long as the server process runs (tab
close / navigation / refresh). It does NOT survive a server restart.
"""
import asyncio
import json
import logging
import uuid
from typing import AsyncGenerator, Dict, Optional

logger = logging.getLogger(__name__)


class _Run:
    __slots__ = ("buffer", "subscribers", "status", "task", "evict_task", "run_id",
                 "finish_requested", "finish_event", "drain_started",
                 "subscribers_woken", "session_id", "owner", "session_identity", "cancel_requested",
                 "journal_run_id", "parent_run_id", "buffer_bytes", "replay_budget")

    def __init__(self, session_id: str, owner=None, session_identity=None) -> None:
        self.buffer: list = []          # ordered SSE event strings (replay log)
        self.subscribers: set = set()   # one asyncio.Queue per connected client
        self.status: str = "running"    # running | done | error | stopped
        self.task: Optional[asyncio.Task] = None
        self.evict_task: Optional[asyncio.Task] = None
        # Stable across every subscription/replay of this exact detached run.
        # The browser uses it to make local cost accounting replay-idempotent.
        self.run_id: str = uuid.uuid4().hex
        self.finish_requested: bool = False
        self.finish_event = asyncio.Event()
        self.drain_started = False
        self.subscribers_woken = False
        self.session_id = session_id
        self.owner = owner
        self.session_identity = session_identity
        self.cancel_requested = False
        self.journal_run_id: Optional[str] = None
        self.parent_run_id: Optional[str] = None
        self.buffer_bytes: int = 0
        self.replay_budget: int = _replay_budget_bytes()


_RUNS: Dict[str, _Run] = {}
foreground_http_streams: dict[str, dict] = {}

# How long a FINISHED run (and its full replay buffer) is retained after the
# last subscriber disconnects, so a reconnect within the window can still
# replay the result. After this, the run is evicted to bound memory — without
# it, every session that ever streamed kept its entire event log forever.
_EVICT_GRACE_S = 180

_REPLAY_DIAGNOSTIC = (
    "event: error\n"
    "data: " + json.dumps({
        "error": "Agent run stopped before completion: its replay buffer reached the "
                 "agent_replay_max_bytes limit.",
        "status": 500,
        "error_category": "replay_buffer_exhausted",
    }) + "\n\n"
)


class _ReplayBudgetExceeded(Exception):
    """The run's in-memory replay log would exceed its configured byte budget."""


def _event_bytes(ev: str) -> int:
    # Count the event's UTF-8 payload plus its string/list slot overhead so many
    # tiny events cannot retain far more memory than the byte budget states.
    return len(ev.encode("utf-8")) + 48


_TERMINAL_BYTES = _event_bytes(_REPLAY_DIAGNOSTIC) + _event_bytes("data: [DONE]\n\n")


def _fits_replay_budget(run: _Run, ev: str) -> bool:
    return run.buffer_bytes + _event_bytes(ev) <= run.replay_budget - _TERMINAL_BYTES


def _replay_budget_bytes() -> int:
    """Resolve the per-run replay budget, tolerating hand-edited settings."""
    from src.constants import AGENT_REPLAY_HARD_MAX_BYTES, AGENT_REPLAY_MIN_BYTES
    from src.settings import DEFAULT_SETTINGS, get_setting

    default = DEFAULT_SETTINGS["agent_replay_max_bytes"]
    try:
        raw = get_setting("agent_replay_max_bytes", default)
    except Exception:
        return default
    if isinstance(raw, str):
        try:
            raw = int(raw)
        except ValueError:
            return default
    if type(raw) is not int or raw <= 0:
        return default
    return max(AGENT_REPLAY_MIN_BYTES, min(raw, AGENT_REPLAY_HARD_MAX_BYTES))


def _observe_event(run: _Run, ev: str) -> None:
    """Extract journal and lineage identity metadata from stream events."""
    if not isinstance(ev, str) or not ev.startswith("data: "):
        return
    try:
        data = json.loads(ev[6:].strip())
    except (ValueError, TypeError):
        return
    if not isinstance(data, dict):
        return
    typ = data.get("type")
    if typ in {"metrics", "agent_terminal"}:
        payload = data.get("data") or {}
        jid = payload.get("run_id")
        if jid:
            run.journal_run_id = jid
        pid = payload.get("parent_run_id")
        if pid is not None:
            run.parent_run_id = pid
    elif typ == "teacher_takeover":
        pid = data.get("parent_run_id")
        if pid:
            run.parent_run_id = pid
            if run.journal_run_id is None:
                run.journal_run_id = pid


def _publish(run: _Run, ev: str) -> None:
    """Append one SSE event and fan it out to every live subscriber."""
    if run.cancel_requested and run.status != "error":
        return
    run.buffer.append(ev)
    run.buffer_bytes += _event_bytes(ev)
    seq = len(run.buffer) - 1
    for q in list(run.subscribers):
        try:
            # Queues notify readers; the replay log owns the complete stream.
            # One pending notification is enough even for a stalled client.
            if not q.full():
                q.put_nowait((seq, ev))
        except Exception:
            pass


def _wake_run_subscribers(run: _Run) -> None:
    """Close subscribers even when the drain task never reached its body."""
    if run.subscribers_woken:
        return
    run.subscribers_woken = True
    for q in list(run.subscribers):
        try:
            q.put_nowait((None, None))
        except Exception:
            pass


def _cancel_run(run: _Run, *, wake_immediately: bool = False) -> None:
    """Request cancellation once, retaining the drain's cleanup ownership."""
    if run.status != "running":
        return
    if not run.cancel_requested:
        run.cancel_requested = True
        if run.drain_started and not run.task.cancelling():
            run.task.cancel()
    # Cancelling a task before its first instruction bypasses its entire
    # try/finally, including generator closure and the predecessor save barrier.
    # Let _drain enter and handle this stopped state itself instead.
    if wake_immediately or not run.drain_started:
        run.status = "stopped"
        _wake_run_subscribers(run)


def _schedule_evict(session_id: str, expected_run: Optional[_Run] = None) -> None:
    """(Re)arm a grace-period eviction for a terminal run with no subscribers.
    Identity-checked so a run that gets replaced/reused is never evicted by a
    stale timer."""
    from src import shutdown
    if shutdown.is_shutting_down():
        return
    run = _RUNS.get(session_id)
    if run is None:
        return
    if expected_run is not None and run is not expected_run:
        return
    if run.evict_task and not run.evict_task.done():
        run.evict_task.cancel()

    async def _evict(run_ref: _Run) -> None:
        try:
            await asyncio.sleep(_EVICT_GRACE_S)
        except asyncio.CancelledError:
            return
        cur = _RUNS.get(session_id)
        # A stopped drain may still own partial persistence or a predecessor
        # save barrier. Keep it registered until that work finishes; _drain's
        # finally block rearms eviction after cleanup.
        if (cur is run_ref and cur.status != "running" and not cur.subscribers
                and (cur.task is None or cur.task.done())):
            _RUNS.pop(session_id, None)

    run.evict_task = asyncio.create_task(_evict(run))


def has_foreground_streams() -> bool:
    """Check both active HTTP streams and their detached producer runs."""
    return bool(foreground_http_streams) or any(run.status == "running" for run in _RUNS.values())


def is_active(session_id: str) -> bool:
    r = _RUNS.get(session_id)
    return bool(r and r.status == "running")


def get_status(session_id: str) -> Optional[str]:
    r = _RUNS.get(session_id)
    return r.status if r else None


def get_run_id(session_id: str) -> Optional[str]:
    """Return the opaque identity of the current detached run, if present."""
    r = _RUNS.get(session_id)
    return r.run_id if r else None


def get_journal_run_id(session_id: str) -> Optional[str]:
    """Return the ActionJournal execution run_id of the current detached run, if present."""
    r = _RUNS.get(session_id)
    return r.journal_run_id if r else None


def get_parent_run_id(session_id: str) -> Optional[str]:
    """Return the parent execution run_id of the current detached run, if present."""
    r = _RUNS.get(session_id)
    return r.parent_run_id if r else None


def get_active_run(session_id: str) -> Optional[_Run]:
    """Return the exact active run currently registered for a session."""
    r = _RUNS.get(session_id)
    return r if r and r.status == "running" else None


def get_run(session_id: str) -> Optional[_Run]:
    """Return the registered run, including one still unwinding or retained."""
    return _RUNS.get(session_id)


async def _close_generator(agen: AsyncGenerator[str, None]) -> None:
    try:
        await agen.aclose()
    except (asyncio.CancelledError, Exception):
        # Close failure must not skip subscriber release or a predecessor save
        # barrier. Keep the existing best-effort cancellation-close policy.
        pass


async def _drain(session_id: str, run: _Run, agen: AsyncGenerator[str, None],
                 prev_task: Optional[asyncio.Task] = None) -> None:
    """Pull every event from the wrapped generator into the run buffer, fanning
    each out to live subscribers. Runs to completion regardless of subscribers."""
    run.drain_started = True

    # If this run replaced an in-flight one (rapid double-send), wait for that
    # one to fully finish first. Its CancelledError handler calls aclose(), which
    # persists its partial response — letting it complete before we start writing
    # keeps the two runs' session saves sequential instead of interleaved.
    try:
        if run.status == "stopped":
            raise asyncio.CancelledError
        if prev_task is not None and not prev_task.done():
            await asyncio.wait({prev_task})
        terminal_event: Optional[str] = None
        stream_failed = False
        async for ev in agen:
            if run.cancel_requested:
                raise asyncio.CancelledError
            # A client treats [DONE] as permission to submit the next turn.
            # Do not expose it until the wrapped generator has fully unwound;
            # chat persistence and active-run cleanup can occur after the
            # generator yields its terminal SSE event.
            if str(ev).strip() == "data: [DONE]":
                terminal_event = ev
                continue
            if not _fits_replay_budget(run, ev):
                raise _ReplayBudgetExceeded
            if ev.startswith("event: error\n"):
                stream_failed = True
            _observe_event(run, ev)
            _publish(run, ev)
        from src import shutdown
        # The route can observe the signal before the shutdown task runs, and
        # close its forwarder by EOF. That is interruption, not completion.
        if shutdown.is_shutting_down():
            run.cancel_requested = True
        if run.cancel_requested:
            run.status = "stopped"
        elif run.status == "running":
            run.status = "error" if stream_failed else "done"
        if terminal_event is not None and not run.cancel_requested:
            if not _fits_replay_budget(run, terminal_event):
                raise _ReplayBudgetExceeded
            _publish(run, terminal_event)
    except asyncio.CancelledError:
        run.status = "stopped"
        # Let the wrapped generator's own CancelledError handler run (it saves
        # the partial response to the session).
        await _close_generator(agen)
        # A rapid third replacement can cancel this task while it is still
        # waiting for its predecessor. Close this run's subscribers promptly,
        # but keep the task alive until the predecessor finishes so the next
        # run still observes the transitive session-save ordering barrier.
        _wake_run_subscribers(run)
        if prev_task is not None and not prev_task.done():
            try:
                await asyncio.shield(prev_task)
            except (asyncio.CancelledError, Exception):
                pass
    except _ReplayBudgetExceeded:
        # The replay log reached its budget. Preserve every retained event,
        # close the generator so it saves its partial response, and record a
        # replayable diagnostic instead of silently truncating or claiming success.
        logger.warning(
            "[agent-run] %s stopped: replay buffer reached %d bytes", session_id, run.replay_budget
        )
        run.status = "error"
        await _close_generator(agen)
        _publish(run, _REPLAY_DIAGNOSTIC)
        _publish(run, "data: [DONE]\n\n")
    except Exception as e:
        logger.error("[agent-run] %s failed: %s", session_id, e, exc_info=True)
        run.status = "error"
        # A manager-side failure can leave the generator suspended at yield.
        # Close it before exposing terminal completion, just as on cancellation.
        await _close_generator(agen)
        _publish(
            run,
            "event: error\n"
            f"data: {json.dumps({'error': 'Agent run failed before completion.', 'status': 500})}\n\n",
        )
        _publish(run, "data: [DONE]\n\n")
    finally:
        # Wake every subscriber with the end sentinel so their SSE closes.
        _wake_run_subscribers(run)
        # Run is terminal — arm the grace timer so it (and its buffer) is
        # eventually freed even if nobody ever reconnects. subscribe() cancels
        # this on connect and re-arms on disconnect.
        _schedule_evict(session_id, run)


def start(session_id: str, agen: AsyncGenerator[str, None], *,
          owner: Optional[str] = None, session_identity=None) -> _Run:
    """Start a detached run draining `agen` for a session. If a run is already in
    flight for this session (e.g. a rapid double-send), it's cancelled first."""
    prev = _RUNS.get(session_id)
    prev_task: Optional[asyncio.Task] = None
    if prev:
        if prev.task and not prev.task.done():
            # Replacement closes the old response promptly, while its drain
            # remains the ordering barrier until partial persistence finishes.
            _cancel_run(prev, wake_immediately=True)
            prev_task = prev.task   # new run awaits this before it starts writing
        if prev.evict_task and not prev.evict_task.done():
            prev.evict_task.cancel()
    run = _Run(session_id, owner, session_identity)
    _RUNS[session_id] = run
    run.task = asyncio.create_task(_drain(session_id, run, agen, prev_task))
    from src import shutdown
    if shutdown.is_shutting_down():
        _cancel_run(run)
    return run


async def stop_all_and_wait(timeout: float = 10) -> int:
    """Stop owned drains, retaining cleanup barriers when the wait expires.

    Cancellation closes by EOF, as Stop already does. A timed-out drain stays
    registered and stopped while its existing cleanup finishes; a second call
    must not interrupt persistence or ToolTask cleanup with another cancel.
    Returns the number of drains still unwinding.
    """
    from src import shutdown
    shutdown.request_shutdown()
    runs = list(_RUNS.values())
    tasks = set()
    for run in runs:
        if run.task is not None and not run.task.done():
            _cancel_run(run)
            tasks.add(run.task)
        if run.evict_task is not None and not run.evict_task.done():
            run.evict_task.cancel()
    pending = set()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=max(0, timeout))
    for run in runs:
        if run.cancel_requested:
            if run.status != "error":
                run.status = "stopped"
            _wake_run_subscribers(run)
        if run.evict_task is not None and not run.evict_task.done():
            run.evict_task.cancel()
    return len(pending)


async def subscribe(
    session_id: str,
    expected_run: Optional[_Run] = None,
) -> AsyncGenerator[str, None]:
    """Replay the run's buffer from the start, then stream live until it ends.
    Safe to call repeatedly (reconnect) and from multiple clients at once.

    ``expected_run`` binds a lazy StreamingResponse body to the same run whose
    identity was put in its response headers. Without that binding, a rapid
    replacement between response construction and body iteration could replay
    the replacement run under the prior run's identity.
    """
    run = expected_run or _RUNS.get(session_id)
    if run is None or run.session_id != session_id:
        return
    q: asyncio.Queue = asyncio.Queue(maxsize=1)
    run.subscribers.add(q)            # register BEFORE replaying so nothing is missed
    # A live subscriber is connected — don't let a pending grace timer evict
    # the run out from under it mid-replay.
    if run.evict_task and not run.evict_task.done():
        run.evict_task.cancel()
    try:
        next_seq = 0
        while next_seq < len(run.buffer):
            yield run.buffer[next_seq]
            next_seq += 1
        if run.subscribers_woken:
            return
        heartbeat_idx = 0
        while True:
            try:
                seq, ev = await asyncio.wait_for(q.get(), timeout=10.0)
            except asyncio.TimeoutError:
                # Keep slow local models/proxies alive while they prefill before
                # the first token. SSE comments are ignored by the UI but reset
                # browser/proxy idle timers, which prevents "empty response"
                # disconnects on llama.cpp first-token latencies of 30s+.
                if not run.subscribers_woken:
                    heartbeat_idx += 1
                    yield f": heartbeat {heartbeat_idx}\n\n"
                    continue
                seq, ev = (None, None)
            if seq is None:            # end sentinel
                while next_seq < len(run.buffer):   # flush any tail the sentinel raced
                    yield run.buffer[next_seq]
                    next_seq += 1
                break
            # Notifications may coalesce while a client is slow. Always read
            # the complete unseen tail from the retained log, without copying.
            while next_seq < len(run.buffer):
                yield run.buffer[next_seq]
                next_seq += 1
            # A full notification queue can coalesce the terminal wake too.
            if run.subscribers_woken:
                break
    finally:
        run.subscribers.discard(q)
        # Last subscriber gone on a finished run — (re)arm eviction so the
        # buffer doesn't linger indefinitely.
        if not run.subscribers and run.status != "running":
            _schedule_evict(session_id, run)


def stop(session_id: str, expected_run_id: Optional[str] = None) -> bool:
    """Cancel the matching in-flight run (which saves its partial output).

    A stale browser may issue Stop after another tab has replaced the session's
    run. Once the caller knows its opaque run identity, fail closed rather than
    cancelling that newer run.
    """
    run = _RUNS.get(session_id)
    if not expected_run_id or run is None or run.run_id != expected_run_id:
        return False
    if run and run.task and not run.task.done():
        _cancel_run(run)
        return True
    return False


def request_finish(session_id: str, expected_run_id: Optional[str] = None) -> bool:
    """Ask the exact active run to finish after its completed editor work."""
    run = _RUNS.get(session_id)
    if not expected_run_id or run is None or run.run_id != expected_run_id:
        return False
    if run.status != "running" or run.cancel_requested or not run.task or run.task.done():
        return False
    run.finish_requested = True
    run.finish_event.set()
    return True


def should_finish(session_id: str) -> bool:
    run = _RUNS.get(session_id)
    return bool(run and run.status == "running" and not run.cancel_requested and run.finish_requested)


def get_finish_event(session_id: str) -> Optional[asyncio.Event]:
    run = _RUNS.get(session_id)
    return run.finish_event if run and run.status == "running" and not run.cancel_requested else None
