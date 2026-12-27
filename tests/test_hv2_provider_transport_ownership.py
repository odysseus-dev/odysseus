"""Provider HTTP client ownership across caller loops (F-1 regression).

A real HTTP/1.1 keep-alive loopback provider serves real ``llm_core.stream_llm``
calls from the ASGI-equivalent test loop and from B5-L-S caller-loop workers.
Pooled connections must never cross loops, connections must be reused within
their owner loop, and each worker's client must close on that worker's loop.
"""
import asyncio
from contextlib import aclosing, asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import threading
import time

import httpx
import pytest

from src import llm_core
from src.agent_runtime.native_serving import CallerLoopPool, ServingLimits

WAIT = 5.0


async def reached(predicate, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


class Provider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        server = self.server
        with server.lock:
            server.requests.append(self.client_address[1])
            server.inflight += 1
            server.max_inflight = max(server.max_inflight, server.inflight)
        time.sleep(server.service_time)
        with server.lock:
            server.inflight -= 1
        if self.path.startswith("/hold/"):
            server.held.set()
            server.release.wait(5)
        delta = {"tool_calls": [{"index": 0, "id": "call-1", "type": "function",
                                 "function": {"name": "probe_tool", "arguments": "{\"a\": 1}"}}]}
        frames = [
            {"choices": [{"index": 0, "delta": {"content": "hello"}}]},
            {"choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}]},
        ]
        body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        if not server.keep_alive:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        try:
            part = body.encode()
            self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture
def provider(monkeypatch):
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.keep_alive = True
        server.lock = threading.Lock()
        server.requests = []
        server.held, server.release = threading.Event(), threading.Event()
        server.inflight = server.max_inflight = 0
        server.service_time = 0.0
        monkeypatch.setattr(llm_core, "_http_client", None)
        monkeypatch.setattr(llm_core, "_http_client_owner", (None, None))
        monkeypatch.setattr(llm_core, "_loop_http_clients", {})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


async def call(provider, path="v1", mode=None):
    kwargs = {"timeout": 5}
    if mode is not None:
        kwargs["_completion"] = mode
    stream = llm_core.stream_llm(f"http://127.0.0.1:{provider.server_port}/{path}", "fixture",
                                 [{"role": "user", "content": "probe"}], **kwargs)
    async with aclosing(stream) as chunks:
        return [chunk async for chunk in chunks]


def completed(chunks):
    return (chunks.count("data: [DONE]\n\n") == 1
            and any('"type": "tool_calls"' in chunk for chunk in chunks)
            and not any(chunk.startswith("event: error") for chunk in chunks))


@pytest.fixture
async def pool():
    pool = CallerLoopPool(ServingLimits(2, 2, 64, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
    pool.start()
    try:
        yield pool
    finally:
        pool.close()
        await reached(lambda: pool.alive_workers == 0)


async def on_worker(pool, index, coroutine):
    """Run a coroutine on one specific caller-loop worker."""
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coroutine, pool._workers[index].loop))


async def owner_client():
    return llm_core._get_http_client()


@pytest.mark.parametrize("keep_alive", [True, False], ids=["keepalive", "close"])
async def test_successive_served_turns_on_different_workers(provider, pool, keep_alive, caplog):
    """Independent reviewer reproduction (F-1): second worker loop after the first."""
    provider.keep_alive = keep_alive
    loops = []

    async def turn():
        loops.append(asyncio.get_running_loop())
        for chunk in await call(provider):
            yield chunk

    with caplog.at_level(logging.ERROR, logger="src.llm_core"):
        first = [chunk async for chunk in pool.stream(turn)]
        await reached(lambda: pool.active_count == 0)
        second = [chunk async for chunk in pool.stream(turn)]
    assert loops[0] is not loops[1]
    assert completed(first) and completed(second)
    assert len(provider.requests) == 2
    assert "different event loop" not in caplog.text


async def test_repeated_and_alternating_requests_reuse_connections_per_owner(provider, pool):
    sequence = [0, 0, 0, 1, 1, 1, 0, 1, 0, 1]
    results = [await on_worker(pool, index, call(provider, mode=llm_core.StreamCompletion.STRICT))
               for index in sequence]
    assert all(completed(chunks) for chunks in results)
    assert len(provider.requests) == len(sequence), "a request was retried or duplicated"
    ports = {index: {provider.requests[n] for n, owner in enumerate(sequence) if owner == index} for index in (0, 1)}
    # Keep-alive reuse within each owner loop, never across loops.
    assert len(ports[0]) == 1 and len(ports[1]) == 1
    assert ports[0].isdisjoint(ports[1])
    clients = [await on_worker(pool, index, owner_client()) for index in (0, 1)]
    assert clients[0] is not clients[1]


async def test_concurrent_requests_on_both_workers_and_host_loop(provider, pool, caplog):
    async def burst():
        return await asyncio.gather(*(call(provider) for _ in range(3)))

    with caplog.at_level(logging.ERROR, logger="src.llm_core"):
        host, first, second = await asyncio.gather(burst(), on_worker(pool, 0, burst()), on_worker(pool, 1, burst()))
    assert all(completed(chunks) for chunks in (*host, *first, *second))
    assert len(provider.requests) == 9
    assert "different event loop" not in caplog.text
    host_client = llm_core._get_http_client()
    worker_clients = [await on_worker(pool, index, owner_client()) for index in (0, 1)]
    assert len({id(host_client), *map(id, worker_clients)}) == 3


async def test_host_loop_then_worker_then_host_loop(provider, pool):
    """Legacy ASGI-loop provider use stays on the primary client; workers get their own."""
    host_first = await call(provider)
    worker = await on_worker(pool, 0, call(provider))
    host_again = await call(provider)
    assert completed(host_first) and completed(worker) and completed(host_again)
    assert provider.requests[0] == provider.requests[2] != provider.requests[1]
    assert llm_core._http_client is llm_core._get_http_client()


async def test_cancelled_worker_request_is_not_retried_and_worker_recovers(provider, pool):
    future = asyncio.run_coroutine_threadsafe(call(provider, path="hold/v1"), pool._workers[0].loop)
    await reached(provider.held.is_set)
    future.cancel()
    await reached(future.done)
    provider.release.set()
    after = await on_worker(pool, 0, call(provider))
    assert completed(after)
    assert len(provider.requests) == 2, "cancellation must not trigger a provider retry"


async def test_cancelled_local_generation_releases_cross_loop_admission(provider, pool):
    """A cancelled provider stream releases its real local-origin slot to another loop."""
    future = asyncio.run_coroutine_threadsafe(call(provider, path="hold/v1"), pool._workers[0].loop)
    await reached(provider.held.is_set)
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wrap_future(future)

    # Keep the first HTTP handler blocked: the next generation can finish only
    # if cancellation released the process-wide admission gate.
    after = await on_worker(pool, 1, call(provider))
    assert completed(after)
    assert len(provider.requests) == 2


async def test_worker_clients_close_on_their_own_loops_at_shutdown(provider):
    pool = CallerLoopPool(ServingLimits(2, 0, 8, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
    pool.start()
    host_client = llm_core._get_http_client()
    for index in (0, 1):
        assert completed(await on_worker(pool, index, call(provider)))
    clients = [await on_worker(pool, index, owner_client()) for index in (0, 1)]
    worker_loops = [worker.loop for worker in pool._workers]
    assert all(loop in llm_core._loop_http_clients for loop in worker_loops)
    pool.close()
    await reached(lambda: pool.alive_workers == 0)
    assert all(client.is_closed for client in clients)
    assert not any(loop in llm_core._loop_http_clients for loop in worker_loops)
    assert llm_core._get_http_client() is host_client and not host_client.is_closed
    await host_client.aclose()


async def test_idle_worker_settles_child_and_executor_before_client_finalizer():
    child_started = threading.Event()
    child_cleaned = threading.Event()
    descendant_cleaned = threading.Event()
    executor_started = threading.Event()
    executor_release = threading.Event()
    executor_finished = threading.Event()
    finalized = threading.Event()

    async def child():
        child_started.set()
        try:
            await asyncio.Future()
        finally:
            async def descendant():
                try:
                    await asyncio.Future()
                finally:
                    descendant_cleaned.set()

            asyncio.create_task(descendant())
            await asyncio.sleep(0.02)
            child_cleaned.set()

    def blocking_job():
        executor_started.set()
        executor_release.wait(5)
        executor_finished.set()

    async def install():
        asyncio.create_task(child())
        asyncio.create_task(asyncio.to_thread(blocking_job))
        await asyncio.sleep(0.01)

    async def finalize():
        assert child_cleaned.is_set()
        assert descendant_cleaned.is_set()
        assert executor_finished.is_set()
        finalized.set()

    pool = CallerLoopPool(ServingLimits(1, 0, 8, 5, 5), loop_finalizers=(finalize,))
    pool.start()
    await on_worker(pool, 0, install())
    assert child_started.is_set() and executor_started.is_set()
    try:
        pool.close()
        assert pool.alive_workers == 1
        assert not finalized.is_set()
    finally:
        executor_release.set()
    await reached(lambda: pool.alive_workers == 0)
    assert child_cleaned.is_set() and descendant_cleaned.is_set() and executor_finished.is_set() and finalized.is_set()


async def test_closed_loop_entries_are_pruned(provider):
    """A loop that ends without closing its client cannot keep a registry entry."""
    def foreign():
        async def use():
            assert completed(await call(provider))
            return asyncio.get_running_loop()
        return asyncio.run(use())

    llm_core._get_http_client()  # host loop owns the primary
    dead = await asyncio.to_thread(foreign)
    assert dead.is_closed()
    llm_core._get_http_client()
    assert dead not in llm_core._loop_http_clients


async def test_injected_primary_client_is_adopted_by_the_calling_loop(monkeypatch):
    sentinel = type("Client", (), {"is_closed": False})()
    monkeypatch.setattr(llm_core, "_http_client", sentinel)
    monkeypatch.setattr(llm_core, "_http_client_owner", (None, None))
    monkeypatch.setattr(llm_core, "_loop_http_clients", {})
    assert llm_core._get_http_client() is sentinel
    assert llm_core._http_client_owner == (sentinel, asyncio.get_running_loop())


async def test_local_model_gate_serializes_one_origin_across_loops(provider, pool, monkeypatch, caplog):
    """The process-wide local-model gate keeps one in-flight generation per local origin on every loop."""
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITERS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    provider.service_time = 0.02

    async def burst():
        return await asyncio.gather(*(call(provider) for _ in range(2)))

    with caplog.at_level(logging.ERROR, logger="src.llm_core"):
        results = await asyncio.gather(burst(), on_worker(pool, 0, burst()), on_worker(pool, 1, burst()))
    assert all(completed(chunks) for group in results for chunks in group)
    assert provider.max_inflight == 1, "local origin generation must stay serialized across loops"
    assert len(provider.requests) == 6
    assert not llm_core._LOCAL_MODEL_LOCKS and not llm_core._LOCAL_MODEL_WAITERS
    assert "different event loop" not in caplog.text


async def test_cross_loop_lock_fifo_handoff_and_cancellation(pool):
    lock = llm_core._CrossLoopLock()
    order = []
    await lock.acquire()

    async def contender(name, hold=0.0):
        await lock.acquire()
        order.append(name)
        await asyncio.sleep(hold)
        lock.release()

    first = asyncio.run_coroutine_threadsafe(contender("w0"), pool._workers[0].loop)
    await reached(lambda: len(lock._waiters) == 1)
    cancelled = asyncio.run_coroutine_threadsafe(contender("w1-cancelled"), pool._workers[1].loop)
    await reached(lambda: len(lock._waiters) == 2)
    local = asyncio.create_task(contender("host"))
    await reached(lambda: len(lock._waiters) == 3)
    cancelled.cancel()  # cancelled while queued: must not take or leak ownership
    await reached(lambda: len(lock._waiters) == 2)
    lock.release()
    await asyncio.wrap_future(first)
    await local
    assert order == ["w0", "host"]
    assert not lock.locked() and not lock._waiters


async def test_cross_loop_lock_cancellation_racing_the_grant(pool):
    """A waiter cancelled after release() picked it passes ownership on exactly once."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()
    worker_loop = pool._workers[0].loop
    gate, parked = threading.Event(), threading.Event()

    def block():
        parked.set()
        gate.wait(5)

    waiter = asyncio.run_coroutine_threadsafe(lock.acquire(), worker_loop)
    await reached(lambda: len(lock._waiters) == 1)
    worker_loop.call_soon_threadsafe(block)  # hold the worker loop so the grant is queued behind it
    await reached(parked.is_set)
    lock.release()  # grant is scheduled on the blocked worker loop
    waiter.cancel()  # cancellation is queued too
    follower = asyncio.create_task(lock.acquire())
    gate.set()
    await asyncio.wait_for(follower, 5)
    await reached(waiter.done)
    assert lock.locked()  # held by the follower only
    lock.release()
    assert not lock.locked() and not lock._waiters


@pytest.mark.parametrize("ending", ["stopped", "closed"])
async def test_cross_loop_lock_skips_a_waiter_whose_loop_stopped(ending):
    """A waiter queued on a loop that stops (or closes) must not strand the lock."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()
    loop = asyncio.new_event_loop()
    queued = threading.Event()

    def run():
        asyncio.set_event_loop(loop)

        async def contend():
            task = asyncio.ensure_future(lock.acquire())
            while not lock._waiters:
                await asyncio.sleep(0.001)
            queued.set()
            await asyncio.sleep(3600)  # parked until the loop is stopped
            return task

        loop.create_task(contend())
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert queued.wait(WAIT)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(WAIT)
    if ending == "closed":
        loop.close()
    follower = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()  # the stopped waiter is skipped; ownership passes to the follower
    await asyncio.wait_for(follower, WAIT)
    assert lock.locked() and not lock._waiters
    lock.release()
    assert not lock.locked()
    if not loop.is_closed():
        loop.close()


# ---- R-1 regressions: provider HTTP client ownership and promotion ----


async def test_live_client_promoted_when_primary_owner_closes_via_aclose(provider):
    """R-1 regression: closing the primary owner's client promotes a surviving loop's
    live secondary client instead of orphaning it unclosed and unreachable.
    """
    pool = CallerLoopPool(ServingLimits(1, 0, 8, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
    pool.start()
    try:
        assert completed(await on_worker(pool, 0, call(provider)))
        worker_client = llm_core._http_client
        assert llm_core._http_client_owner == (worker_client, pool._workers[0].loop)

        assert completed(await call(provider))
        host_port_before = provider.requests[-1]
        host_loop = asyncio.get_running_loop()
        host_client_before = llm_core._loop_http_clients[host_loop]
        assert host_client_before is not worker_client and not host_client_before.is_closed

        pool.close()
        await reached(lambda: pool.alive_workers == 0)
        assert worker_client.is_closed and llm_core._http_client is None

        # Next call on the surviving host loop promotes host_client_before and reuses its TCP socket.
        assert completed(await call(provider))
        assert provider.requests[-1] == host_port_before
        assert llm_core._get_http_client() is host_client_before
        assert llm_core._http_client is host_client_before
        assert llm_core._http_client_owner == (host_client_before, host_loop)
        assert host_loop not in llm_core._loop_http_clients

        await llm_core.aclose_loop_http_client()
        assert host_client_before.is_closed
        assert llm_core._http_client is None
    finally:
        pool.close()
        await reached(lambda: pool.alive_workers == 0)


async def test_live_client_promoted_when_primary_loop_dies(provider):
    """R-1 regression: when a primary loop exits without cleanup, a surviving loop's
    live secondary client is promoted to primary instead of being discarded unclosed.
    """
    ready, release = threading.Event(), threading.Event()

    def short_lived_primary():
        async def run():
            assert completed(await call(provider))
            ready.set()
            await asyncio.to_thread(release.wait, WAIT)
        asyncio.run(run())

    thread = threading.Thread(target=short_lived_primary, daemon=True)
    thread.start()
    assert ready.wait(WAIT)
    assert completed(await call(provider))
    host_port = provider.requests[-1]
    host_loop = asyncio.get_running_loop()
    host_client_before = llm_core._loop_http_clients[host_loop]
    assert not host_client_before.is_closed

    release.set()
    thread.join(WAIT)

    assert completed(await call(provider))
    assert provider.requests[-1] == host_port
    assert llm_core._get_http_client() is host_client_before
    assert llm_core._http_client is host_client_before
    assert host_loop not in llm_core._loop_http_clients
    await llm_core.aclose_loop_http_client()
    assert host_client_before.is_closed


async def test_repeated_primary_promotion_preserves_pools_and_closes_cleanly(provider):
    """Repeated worker-to-worker-to-host promotions keep warm pools and leave zero unreachable clients."""
    pool_a = CallerLoopPool(ServingLimits(1, 0, 8, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
    pool_b = CallerLoopPool(ServingLimits(1, 0, 8, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
    pool_a.start()
    pool_b.start()
    try:
        assert completed(await on_worker(pool_a, 0, call(provider)))
        client_a = llm_core._http_client
        assert completed(await on_worker(pool_b, 0, call(provider)))
        client_b = llm_core._loop_http_clients[pool_b._workers[0].loop]
        port_b = provider.requests[-1]
        assert completed(await call(provider))
        client_host = llm_core._loop_http_clients[asyncio.get_running_loop()]
        port_host = provider.requests[-1]

        pool_a.close()
        await reached(lambda: pool_a.alive_workers == 0)
        assert client_a.is_closed

        # Worker B promoted to primary, preserving its TCP socket.
        assert completed(await on_worker(pool_b, 0, call(provider)))
        assert provider.requests[-1] == port_b
        assert llm_core._http_client is client_b

        pool_b.close()
        await reached(lambda: pool_b.alive_workers == 0)
        assert client_b.is_closed

        # Host loop promoted to primary, preserving its TCP socket.
        assert completed(await call(provider))
        assert provider.requests[-1] == port_host
        assert llm_core._http_client is client_host
        await llm_core.aclose_loop_http_client()
        assert client_host.is_closed and llm_core._http_client is None and llm_core._loop_http_clients == {}
    finally:
        pool_a.close()
        pool_b.close()
        await reached(lambda: pool_a.alive_workers == 0 and pool_b.alive_workers == 0)


async def test_concurrent_client_lookup_and_closed_client_replacement(provider, pool):
    """Concurrent lookups return one client per loop, and closed clients are replaced, never reused."""
    async def lookup_many():
        return [llm_core._get_http_client() for _ in range(10)]

    host_list, w0_list, w1_list = await asyncio.gather(
        lookup_many(),
        on_worker(pool, 0, lookup_many()),
        on_worker(pool, 1, lookup_many()),
    )
    assert len({id(c) for c in host_list}) == 1
    assert len({id(c) for c in w0_list}) == 1
    assert len({id(c) for c in w1_list}) == 1
    assert len({id(host_list[0]), id(w0_list[0]), id(w1_list[0])}) == 3

    # Manually close secondary client on worker 0 and primary on host; neither is reused.
    old_w0 = w0_list[0]
    await on_worker(pool, 0, old_w0.aclose())
    assert old_w0.is_closed
    new_w0 = await on_worker(pool, 0, owner_client())
    assert new_w0 is not old_w0 and not new_w0.is_closed

    old_host = host_list[0]
    await old_host.aclose()
    assert old_host.is_closed
    new_host = llm_core._get_http_client()
    assert new_host is not old_host and not new_host.is_closed
    await llm_core.aclose_loop_http_client()


async def test_failed_client_creation_and_repeated_pool_cycles(provider, monkeypatch):
    """Failed client creation leaves registry clean; repeated pool lifecycles do not accumulate clients."""
    calls = {"n": 0}
    real_new = llm_core._new_http_client

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("TLS init failed")
        return real_new()

    monkeypatch.setattr(llm_core, "_new_http_client", flaky)
    with pytest.raises(RuntimeError, match="TLS init failed"):
        llm_core._get_http_client()
    assert llm_core._http_client is None and llm_core._http_client_owner == (None, None)

    host_client = llm_core._get_http_client()
    assert isinstance(host_client, httpx.AsyncClient) and not host_client.is_closed
    closed_clients = []
    for _ in range(3):
        p = CallerLoopPool(ServingLimits(2, 2, 16, 5, 5), loop_finalizers=(llm_core.aclose_loop_http_client,))
        p.start()
        try:
            res = await asyncio.gather(
                call(provider),
                on_worker(p, 0, call(provider)),
                on_worker(p, 1, call(provider)),
            )
            assert all(completed(r) for r in res)
            closed_clients.extend(llm_core._loop_http_clients[w.loop] for w in p._workers)
        finally:
            p.close()
            await reached(lambda: p.alive_workers == 0)
        assert llm_core._loop_http_clients == {}
    assert all(c.is_closed for c in closed_clients)
    await llm_core.aclose_loop_http_client()
    assert host_client.is_closed


async def test_cancellation_during_aclose_unregisters_client(monkeypatch):
    monkeypatch.setattr(llm_core, "_http_client", None)
    monkeypatch.setattr(llm_core, "_http_client_owner", (None, None))
    monkeypatch.setattr(llm_core, "_loop_http_clients", {})
    started, gate = asyncio.Event(), asyncio.Event()

    class SlowCloseClient:
        is_closed = False

        async def aclose(self):
            started.set()
            await gate.wait()
            self.is_closed = True

    client = SlowCloseClient()
    llm_core._http_client = client
    assert llm_core._get_http_client() is client
    task = asyncio.create_task(llm_core.aclose_loop_http_client())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert llm_core._http_client is None and llm_core._http_client_owner == (None, None)


# ---- R-2 regressions: _CrossLoopLock ownership without premature transfer ----


@pytest.mark.parametrize("follower_queued_early", [False, True], ids=["late-follower", "queued-follower"])
async def test_cross_loop_lock_does_not_strand_when_loop_stops_concurrently_with_release(follower_queued_early):
    """R-2a regression: loop.stop() called inside a running callback on loop2 while release() runs."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()

    loop2 = asyncio.new_event_loop()
    queued, stopping_parked, resume_cb = threading.Event(), threading.Event(), threading.Event()
    kept_tasks = []

    def run_loop2():
        asyncio.set_event_loop(loop2)

        async def waiter():
            await lock.acquire()
            lock.release()

        kept_tasks.append(loop2.create_task(waiter()))

        def watch():
            if lock._waiters:
                queued.set()
            else:
                loop2.call_later(0.002, watch)

        loop2.call_soon(watch)
        loop2.run_forever()

    thread = threading.Thread(target=run_loop2, daemon=True)
    thread.start()
    assert queued.wait(WAIT)

    follower = None
    if follower_queued_early:
        follower = asyncio.create_task(lock.acquire())
        await reached(lambda: len(lock._waiters) == 2)

    def stop_and_hold():
        loop2.stop()
        stopping_parked.set()
        resume_cb.wait(WAIT)

    loop2.call_soon_threadsafe(stop_and_hold)
    assert stopping_parked.wait(WAIT)
    assert loop2.is_running() and not loop2.is_closed()

    lock.release()
    resume_cb.set()
    thread.join(WAIT)
    loop2.close()

    if follower is None:
        follower = asyncio.create_task(lock.acquire())
    await asyncio.wait_for(follower, WAIT)
    assert lock.locked() and not lock._waiters
    lock.release()
    assert not lock.locked()


@pytest.mark.parametrize("follower_queued_early", [False, True], ids=["late-follower", "queued-follower"])
async def test_cross_loop_lock_does_not_strand_when_loop_stops_after_wakeup_before_resumption(follower_queued_early):
    """R-2b regression: wakeup resolves waiter future, then loop2.stop() exits before task resumes."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()

    loop2 = asyncio.new_event_loop()
    queued, parked, resume = threading.Event(), threading.Event(), threading.Event()
    kept_tasks = []

    def run_loop2():
        asyncio.set_event_loop(loop2)

        async def waiter():
            await lock.acquire()
            lock.release()

        kept_tasks.append(loop2.create_task(waiter()))

        def watch():
            if lock._waiters:
                queued.set()
            else:
                loop2.call_later(0.002, watch)

        loop2.call_soon(watch)
        loop2.run_forever()

    thread = threading.Thread(target=run_loop2, daemon=True)
    thread.start()
    assert queued.wait(WAIT)

    follower = None
    if follower_queued_early:
        follower = asyncio.create_task(lock.acquire())
        await reached(lambda: len(lock._waiters) == 2)

    def hold_tick():
        parked.set()
        resume.wait(WAIT)

    loop2.call_soon_threadsafe(hold_tick)
    assert parked.wait(WAIT)
    waiter_fut = lock._waiters[0].future
    lock.release()
    loop2.call_soon_threadsafe(loop2.stop)
    resume.set()
    thread.join(WAIT)
    assert waiter_fut.done() and not waiter_fut.cancelled()
    loop2.close()

    if follower is None:
        follower = asyncio.create_task(lock.acquire())
    await asyncio.wait_for(follower, WAIT)
    assert lock.locked() and not lock._waiters
    lock.release()
    assert not lock.locked()


async def test_cross_loop_lock_coro_close_generatorexit_before_and_after_release():
    """R-2c regression: closing an acquire() coroutine via GeneratorExit never strands the lock."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()

    # Case 1: GeneratorExit while queued before release.
    coro_before = lock.acquire()
    coro_before.send(None)
    assert len(lock._waiters) == 1
    coro_before.close()
    assert len(lock._waiters) == 0

    # Case 2: GeneratorExit after release() scheduled wakeup, before wakeup executes.
    coro_after = lock.acquire()
    fut = coro_after.send(None)
    assert len(lock._waiters) == 1
    lock.release()
    coro_after.close()
    assert fut.cancelled()
    await asyncio.sleep(0)

    follower = asyncio.create_task(lock.acquire())
    await asyncio.wait_for(follower, WAIT)
    assert lock.locked() and not lock._waiters
    lock.release()
    assert not lock.locked()


async def test_cross_loop_lock_cancellation_phases():
    """Verify cancellation before notification, after notification before acquisition, and after acquisition."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()

    # 1. Cancelled before notification.
    w1 = asyncio.create_task(lock.acquire())
    await reached(lambda: len(lock._waiters) == 1)
    w1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await w1
    assert not lock._waiters and lock.locked()

    # 2. Cancelled after release() scheduled notification, before waiter resumes to acquire.
    w2 = asyncio.create_task(lock.acquire())
    w3 = asyncio.create_task(lock.acquire())
    await reached(lambda: len(lock._waiters) == 2)
    lock.release()
    asyncio.get_running_loop().call_soon(w2.cancel)
    with pytest.raises(asyncio.CancelledError):
        await w2
    await asyncio.wait_for(w3, WAIT)
    assert lock.locked() and not lock._waiters

    # 3. Cancelled after actual acquisition (caller finally releases cleanly).
    acquired = asyncio.Event()

    async def hold_until_cancelled():
        await lock.acquire()
        try:
            acquired.set()
            await asyncio.sleep(WAIT)
        finally:
            lock.release()

    lock.release()
    w4 = asyncio.create_task(hold_until_cancelled())
    await acquired.wait()
    assert lock.locked()
    w4.cancel()
    with pytest.raises(asyncio.CancelledError):
        await w4
    assert not lock.locked() and not lock._waiters


async def test_cross_loop_lock_stopped_waiter_skipped_and_acquires_when_loop_later_resumes():
    """A stopped waiter does not block a live follower, and acquires cleanly if its loop later resumes."""
    lock = llm_core._CrossLoopLock()
    await lock.acquire()

    loop2 = asyncio.new_event_loop()
    queued, acquired_on_resume = threading.Event(), threading.Event()
    phase_one_done = threading.Event()
    allow_resume = threading.Event()

    def run_loop2():
        asyncio.set_event_loop(loop2)

        async def waiter():
            await lock.acquire()
            try:
                acquired_on_resume.set()
            finally:
                lock.release()
                loop2.stop()

        loop2.create_task(waiter())

        def watch():
            if lock._waiters:
                queued.set()
            else:
                loop2.call_later(0.002, watch)

        loop2.call_soon(watch)
        loop2.run_forever()
        phase_one_done.set()
        assert allow_resume.wait(WAIT)
        # Resume the same loop later without having closed it.
        loop2.run_forever()
        loop2.close()

    thread = threading.Thread(target=run_loop2, daemon=True)
    thread.start()
    assert queued.wait(WAIT)

    # Stop loop2 while waiter is queued.
    loop2.call_soon_threadsafe(loop2.stop)
    assert phase_one_done.wait(WAIT)

    # Live follower acquires and releases without being blocked by stopped loop2.
    follower = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0)
    lock.release()
    await asyncio.wait_for(follower, WAIT)
    assert lock.locked() and not lock._waiters
    lock.release()
    assert not lock.locked()

    # Now resume loop2: its waiter wakes up, acquires, releases, and stops cleanly.
    allow_resume.set()
    assert acquired_on_resume.wait(WAIT)
    thread.join(WAIT)
    assert not lock.locked() and not lock._waiters


async def test_cross_loop_lock_does_not_revoke_active_owner_when_owner_loop_stops():
    """An active ownership lease is never revoked solely because its owning loop stopped."""
    lock = llm_core._CrossLoopLock()
    loop2 = asyncio.new_event_loop()
    owned, stopped = threading.Event(), threading.Event()

    def run_loop2():
        asyncio.set_event_loop(loop2)

        async def take():
            await lock.acquire()
            owned.set()
            loop2.stop()

        loop2.create_task(take())
        loop2.run_forever()
        stopped.set()

    thread = threading.Thread(target=run_loop2, daemon=True)
    thread.start()
    assert owned.wait(WAIT) and stopped.wait(WAIT)
    thread.join(WAIT)

    # Active owner's loop is stopped, yet ownership MUST remain held until explicit release().
    assert lock.locked()
    contender = asyncio.create_task(lock.acquire())
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(contender), timeout=0.05)
    assert lock.locked()

    lock.release()
    await asyncio.wait_for(contender, WAIT)
    lock.release()
    assert not lock.locked()
    loop2.close()


async def test_cross_loop_lock_no_overlapping_ownership_and_repeated_fifo(pool):
    """Repeated cross-loop acquisitions preserve mutual exclusion and strict FIFO order."""
    lock = llm_core._CrossLoopLock()
    state_lock = threading.Lock()
    active = {"now": 0, "peak": 0}
    order = []

    async def worker_round(label):
        await lock.acquire()
        try:
            with state_lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
                order.append(label)
            await asyncio.sleep(0.005)
        finally:
            with state_lock:
                active["now"] -= 1
            lock.release()

    for cycle in range(3):
        await lock.acquire()
        f0 = asyncio.run_coroutine_threadsafe(worker_round(f"c{cycle}-w0"), pool._workers[0].loop)
        await reached(lambda: len(lock._waiters) == 1)
        f1 = asyncio.run_coroutine_threadsafe(worker_round(f"c{cycle}-w1"), pool._workers[1].loop)
        await reached(lambda: len(lock._waiters) == 2)
        f2 = asyncio.create_task(worker_round(f"c{cycle}-host"))
        await reached(lambda: len(lock._waiters) == 3)
        lock.release()
        await asyncio.gather(asyncio.wrap_future(f0), asyncio.wrap_future(f1), f2)
        assert order[-3:] == [f"c{cycle}-w0", f"c{cycle}-w1", f"c{cycle}-host"]

    assert active["peak"] == 1 and active["now"] == 0
    assert not lock.locked() and not lock._waiters


async def test_l1_provider_stream_settles_before_local_slot_release(provider, monkeypatch):
    """L1 guarantee: provider stream __aexit__ strictly precedes gate_lock.release()."""
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITERS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_BACKGROUND_QUEUE", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITER_RECORDS", {})

    events = []
    real_ctx = llm_core._provider_stream_context
    real_release = llm_core._CrossLoopLock.release

    @asynccontextmanager
    async def tracked_ctx(*args, **kwargs):
        events.append("stream_enter")
        try:
            async with real_ctx(*args, **kwargs) as response:
                yield response
        finally:
            events.append("stream_exit")

    def tracked_release(self):
        events.append("lock_release")
        return real_release(self)

    monkeypatch.setattr(llm_core, "_provider_stream_context", tracked_ctx)
    monkeypatch.setattr(llm_core._CrossLoopLock, "release", tracked_release)

    endpoint = f"http://127.0.0.1:{provider.server_port}/v1"
    async with aclosing(llm_core.stream_llm(endpoint, "m", [{"role": "user", "content": "x"}], timeout=5)) as stream:
        assert completed([chunk async for chunk in stream])
    assert events == ["stream_enter", "stream_exit", "lock_release"]

    events.clear()
    async with aclosing(llm_core.stream_llm(endpoint, "m", [{"role": "user", "content": "x"}], timeout=5)) as stream:
        async for _ in stream:
            break
    assert events == ["stream_enter", "stream_exit", "lock_release"]
    await llm_core.aclose_loop_http_client()
    assert not llm_core._LOCAL_MODEL_LOCKS and not llm_core._LOCAL_MODEL_WAITERS and not llm_core._LOCAL_MODEL_CURRENT


# ---- R-3 regressions: background queue abandonment & scoped preemption ----


@pytest.mark.parametrize("abandoned_count", [1, 2], ids=["one-abandoned", "two-abandoned"])
@pytest.mark.parametrize("live_queued_before_stop", [False, True], ids=["live-after-stop", "live-before-stop"])
async def test_background_queue_evicts_stopped_and_multiple_abandoned_waiters(
    monkeypatch, abandoned_count, live_queued_before_stop
):
    """R-3 regression: stopped/closed background waiters never strand live background work or leak counts."""
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITERS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_BACKGROUND_QUEUE", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITER_RECORDS", {})
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)

    url = f"http://127.0.0.1:{19440 + abandoned_count * 2 + int(live_queued_before_stop)}/v1/chat/completions"
    gate_key = llm_core._local_model_gate_key(url)

    b1_entered, b1_release = asyncio.Event(), asyncio.Event()

    async def run_b1():
        async with llm_core._local_model_slot(url, "m", workload="background"):
            b1_entered.set()
            await b1_release.wait()

    t1 = asyncio.create_task(run_b1())
    await b1_entered.wait()

    abandoned = []
    for idx in range(abandoned_count):
        loop_x = asyncio.new_event_loop()
        queued_x = threading.Event()

        def run_abandoned(lp=loop_x, q=queued_x, expected=idx + 1):
            asyncio.set_event_loop(lp)

            async def run_bg():
                async with llm_core._local_model_slot(url, "m", workload="background"):
                    pass

            lp.create_task(run_bg())

            def watch():
                if len(llm_core._LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key, ())) >= expected:
                    q.set()
                else:
                    lp.call_later(0.002, watch)

            lp.call_soon(watch)
            lp.run_forever()

        th = threading.Thread(target=run_abandoned, daemon=True)
        th.start()
        assert queued_x.wait(WAIT)
        abandoned.append((loop_x, th))

    live_entered = asyncio.Event()

    async def run_live():
        async with llm_core._local_model_slot(url, "m", workload="background"):
            live_entered.set()

    t_live = None
    if live_queued_before_stop:
        t_live = asyncio.create_task(run_live())
        await reached(lambda: len(llm_core._LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key, ())) == abandoned_count + 1)

    for loop_x, th in abandoned:
        loop_x.call_soon_threadsafe(loop_x.stop)
        th.join(WAIT)
        loop_x.close()

    if t_live is None:
        t_live = asyncio.create_task(run_live())
        await reached(lambda: len(llm_core._LOCAL_MODEL_BACKGROUND_QUEUE.get(gate_key, ())) == 1)

    b1_release.set()
    await t1
    await asyncio.wait_for(live_entered.wait(), WAIT)
    await t_live

    assert gate_key not in llm_core._LOCAL_MODEL_BACKGROUND_QUEUE
    assert gate_key not in llm_core._LOCAL_MODEL_WAITERS
    assert gate_key not in llm_core._LOCAL_MODEL_WAITER_RECORDS
    assert gate_key not in llm_core._LOCAL_MODEL_LOCKS
    assert gate_key not in llm_core._LOCAL_MODEL_CURRENT


async def test_foreground_preemption_cancels_active_background_and_ignores_stale_callback(monkeypatch, pool):
    """R-3 regression: cross-thread foreground preemption cancels the active background scope,
    and a stale cancellation callback cannot cancel a subsequent unrelated turn or post-slot work.
    """
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITERS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_BACKGROUND_QUEUE", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITER_RECORDS", {})
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)

    url = "http://127.0.0.1:19450/v1/chat/completions"
    gate_key = llm_core._local_model_gate_key(url)

    # Part 1: Live cross-thread foreground preemption cancels active background turn on worker 0.
    bg_entered, bg_cancelled = threading.Event(), threading.Event()

    async def bg_turn():
        try:
            async with llm_core._local_model_slot(url, "bg", workload="background"):
                bg_entered.set()
                await asyncio.sleep(WAIT)
        except asyncio.CancelledError:
            bg_cancelled.set()
            raise

    bg_fut = asyncio.run_coroutine_threadsafe(bg_turn(), pool._workers[0].loop)
    assert bg_entered.wait(WAIT)

    fg_entered = False
    async with llm_core._local_model_slot(url, "fg", workload="foreground"):
        fg_entered = True
    assert fg_entered and bg_cancelled.wait(WAIT)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wrap_future(bg_fut)

    # Part 2: Stale preemption callback arriving after scope replacement must NOT cancel the new scope.
    bg_scope1_entered = asyncio.Event()
    bg_scope1_release = asyncio.Event()
    bg_scope2_entered = asyncio.Event()
    bg_scope2_release = asyncio.Event()
    scope2_completed = False

    async def two_scopes_same_task():
        nonlocal scope2_completed
        async with llm_core._local_model_slot(url, "bg-1", workload="background"):
            bg_scope1_entered.set()
            await bg_scope1_release.wait()
        async with llm_core._local_model_slot(url, "bg-2", workload="background"):
            bg_scope2_entered.set()
            await bg_scope2_release.wait()
            scope2_completed = True

    task = asyncio.create_task(two_scopes_same_task())
    await bg_scope1_entered.wait()
    stale_scope = llm_core._LOCAL_MODEL_CURRENT[gate_key]["scope"]

    # Let scope 1 exit cleanly and scope 2 enter on the exact same asyncio.Task.
    bg_scope1_release.set()
    await bg_scope2_entered.wait()
    assert llm_core._LOCAL_MODEL_CURRENT[gate_key]["scope"] is not stale_scope

    # Deliver the stale preemption callback for scope 1 while scope 2 is active.
    llm_core._cancel_scoped_background_task(gate_key, task, stale_scope)
    await asyncio.sleep(0)
    assert not task.cancelling() and not task.done()

    bg_scope2_release.set()
    await task
    assert scope2_completed
    assert not llm_core._LOCAL_MODEL_CURRENT and not llm_core._LOCAL_MODEL_LOCKS and not llm_core._LOCAL_MODEL_WAITERS


async def test_repeated_background_admission_cancellation_and_independent_origins(monkeypatch, pool):
    """Repeated background admission/cancellation keeps counts accurate and origins independent."""
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_LOCKS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_CURRENT", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITERS", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITING_FOREGROUND", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_BACKGROUND_QUEUE", {})
    monkeypatch.setattr(llm_core, "_LOCAL_MODEL_WAITER_RECORDS", {})
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)

    url_a = "http://127.0.0.1:19461/v1"
    url_b = "http://127.0.0.1:19462/v1"
    key_a, key_b = llm_core._local_model_gate_key(url_a), llm_core._local_model_gate_key(url_b)

    # Hold origin A while origin B admits concurrently on another worker.
    a_entered, a_release = asyncio.Event(), asyncio.Event()

    async def hold_a():
        async with llm_core._local_model_slot(url_a, "a", workload="background"):
            a_entered.set()
            await a_release.wait()

    t_a = asyncio.create_task(hold_a())
    await a_entered.wait()

    async def run_b():
        async with llm_core._local_model_slot(url_b, "b", workload="background"):
            return "ok-b"

    assert await on_worker(pool, 0, run_b()) == "ok-b"

    # Repeatedly enqueue and cancel background waiters on origin A.
    for _ in range(3):
        async def queued_bg():
            async with llm_core._local_model_slot(url_a, "a-q", workload="background"):
                pass

        q = asyncio.create_task(queued_bg())
        await reached(lambda: llm_core._LOCAL_MODEL_WAITERS.get(key_a, 0) == 1)
        q.cancel()
        with pytest.raises(asyncio.CancelledError):
            await q
        assert key_a not in llm_core._LOCAL_MODEL_WAITERS
        assert key_a not in llm_core._LOCAL_MODEL_BACKGROUND_QUEUE

    a_release.set()
    await t_a
    assert not llm_core._LOCAL_MODEL_LOCKS
    assert not llm_core._LOCAL_MODEL_WAITERS
    assert not llm_core._LOCAL_MODEL_BACKGROUND_QUEUE
    assert not llm_core._LOCAL_MODEL_WAITER_RECORDS
    assert not llm_core._LOCAL_MODEL_CURRENT
    assert key_a != key_b


class _PausableLoop:
    """Let a queued task survive an event-loop stop, then resume or cancel it."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def join(self):
        self.thread.join(WAIT)
        assert not self.thread.is_alive()

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.join()

    def submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def close(self):
        async def drain():
            pending = asyncio.all_tasks() - {asyncio.current_task()}
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        if not self.thread.is_alive():
            self.start()
        self.submit(drain()).result(WAIT)
        self.stop()
        self.loop.close()


@pytest.mark.parametrize("workload", ["foreground", "background"])
@pytest.mark.parametrize("cancel_resumed", [False, True])
async def test_resumed_waiter_cannot_acquire_retired_admission_gate(monkeypatch, workload, cancel_resumed):
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    url = "http://127.0.0.1:19503/v1/chat/completions"
    key = llm_core._local_model_gate_key(url)
    remote = _PausableLoop()
    remote.start()
    entered = threading.Event()
    inside = set()

    async def resume_slot():
        async with llm_core._local_model_slot(url, "m", workload):
            assert not inside
            entered.set()

    try:
        async with llm_core._local_model_slot(url, "m", workload):
            old_gate = llm_core._LOCAL_MODEL_LOCKS[key]
            resumed = remote.submit(resume_slot())
            await reached(lambda: len(old_gate._waiters) == 1)
            remote.stop()

        assert key not in llm_core._LOCAL_MODEL_LOCKS
        async with llm_core._local_model_slot(url, "m", workload):
            inside.add("new owner")
            replacement = llm_core._LOCAL_MODEL_LOCKS[key]
            assert replacement is not old_gate
            remote.start()
            await reached(lambda: len(replacement._waiters) == 1 or resumed.done())
            assert not resumed.done()
            assert not entered.is_set()
            if cancel_resumed:
                resumed.cancel()
                await reached(lambda: key not in llm_core._LOCAL_MODEL_WAITERS)
            inside.clear()

        if not cancel_resumed:
            await asyncio.wait_for(asyncio.wrap_future(resumed), WAIT)
            assert entered.is_set()
        async with llm_core._local_model_slot(url, "m", workload):
            pass
        assert key not in llm_core._LOCAL_MODEL_LOCKS
        assert key not in llm_core._LOCAL_MODEL_WAITERS
        assert key not in llm_core._LOCAL_MODEL_WAITING_FOREGROUND
        assert key not in llm_core._LOCAL_MODEL_WAITER_RECORDS
        assert key not in llm_core._LOCAL_MODEL_BACKGROUND_QUEUE
        assert key not in llm_core._LOCAL_MODEL_CURRENT
    finally:
        remote.close()


@pytest.mark.parametrize("background", [False, True])
async def test_notified_then_stopped_loops_do_not_need_new_arrivals(monkeypatch, background):
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    workload = "background" if background else "foreground"
    url = "http://127.0.0.1:19502/v1/chat/completions"
    key = llm_core._local_model_gate_key(url)
    loops = [_PausableLoop() for _ in range(1 if background else 2)]
    parks = []

    async def use_slot():
        async with llm_core._local_model_slot(url, "m", workload):
            pass

    try:
        async with llm_core._local_model_slot(url, "m", workload):
            lock = llm_core._LOCAL_MODEL_LOCKS[key]
            for remote in loops:
                remote.start()
                remote.submit(use_slot())
            await reached(lambda: len(lock._waiters) == len(loops))
            follower = asyncio.create_task(use_slot())
            await reached(lambda: llm_core._LOCAL_MODEL_WAITERS.get(key) == len(loops) + 1)

            for remote in loops:
                parked, unpark = threading.Event(), threading.Event()
                remote.loop.call_soon_threadsafe(lambda p=parked, u=unpark: (p.set(), u.wait(WAIT)))
                assert parked.wait(WAIT)
                parks.append((remote, unpark))
        for remote, unpark in parks:
            remote.loop.call_soon_threadsafe(remote.loop.stop)
            unpark.set()
            remote.join()
        await asyncio.wait_for(follower, 1)
        assert key not in llm_core._LOCAL_MODEL_LOCKS
    finally:
        for _, unpark in parks:
            unpark.set()
        for remote in loops:
            remote.close()


def test_loopback_aliases_serialize_by_port():
    key = llm_core._local_model_gate_key
    assert (key("http://127.0.0.1:11434/v1") == key("http://localhost:11434/api/chat")
            == key("http://[::1]:11434/v1"))
    assert key("http://localhost:11435/v1") != key("http://localhost:11434/v1")
