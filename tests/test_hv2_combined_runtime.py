"""Combined Harness V2 runtime: Wave 4 provider rounds inside B5-L-S workers.

Execution path under test (all production code except the turn host):

    real HTTP/1.1 keep-alive provider (loopback)
    -> llm_core.stream_llm (Wave 4 STRICT reader, owned provider round)
    -> canonical engine and ExecutionInvocationHolder
    -> B5-L-S caller-loop worker inside the F-02 NativeArbitrationLifecycle
    -> Gate08 dispatch, F-01 policy, CrossLoopResourceArbiter
    -> synchronous SQLite native writer and durable settlement
    -> SSE text delivered to the ASGI-side consumer

TEST-ONLY INGRESS: the turn function below plays the role of a future production
route that calls ``lifecycle.stream(turn)``. No production route does that yet,
so these tests qualify the combined runtime, not production ingress.
"""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import socket
import struct
import threading
import time

import pytest

from src import llm_core
from src.agent_runtime import document_creation
from src.agent_runtime.native_serving import ServingLimits
from src.agent_runtime.project_authority import revoke_project_member
from tests.test_hv2_b5_l_s_serving import _start_lifecycle, _user_message, collect, reached
from tests.test_hv2_integration_canonical_runtime import DOCUMENT_ARGS, consume, finalize
from tests.test_hv2_native_document_concurrency import (
    PROMPT, counts, document_turn, native_env, output_ids, project_session,
)

REAL_STREAM_LLM = llm_core.stream_llm  # captured before native_env installs its scripted double
WAIT = 10.0
FINAL = "event: hv2-final\ndata: {}\n\n"


class Provider(BaseHTTPRequestHandler):
    """OpenAI-compatible streaming provider. The first path segment selects the behaviour."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        server = self.server
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        mode = self.path.strip("/").split("/", 1)[0]
        with server.lock:
            server.requests.append((mode, self.client_address[1]))
        tool_round = not any(message["role"] == "tool" for message in request["messages"])
        if tool_round:
            delta = {"tool_calls": [{"index": 0, "id": "combined-create", "type": "function",
                                    "function": {"name": "create_document", "arguments": DOCUMENT_ARGS}}]}
            finish = "tool_calls"
        else:
            delta, finish = {"content": "Created via the combined runtime."}, "stop"
        main = "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"
        if mode == "invalid":  # no finish reason, no DONE, clean EOF
            main = "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}) + "\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def chunk(text):
            data = text.encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        try:
            if mode == "hold":
                chunk('data: {"choices": [{"index": 0, "delta": {"content": "thinking"}}]}\n\n')
                server.held.set()
                server.release.wait(WAIT)
                return
            chunk(main)
            if mode != "invalid":
                chunk("data: [DONE]\n\n")
            if mode == "slow":
                time.sleep(llm_core._OPENAI_TRAILER_DRAIN_TIMEOUT_S + 0.2)
            elif mode == "bad":
                chunk("data: {not json}\n\n")
            elif mode == "reset":
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.connection.close()
                self.close_connection = True
                return
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except OSError:
            self.close_connection = True


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(llm_core, "_http_client", None)
    monkeypatch.setattr(llm_core, "_http_client_owner", (None, None))
    monkeypatch.setattr(llm_core, "_loop_http_clients", {})
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.lock = threading.Lock()
        server.requests = []
        server.held, server.release = threading.Event(), threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


@pytest.fixture
def runtime(native_env, provider, monkeypatch):
    monkeypatch.setattr(llm_core, "stream_llm", REAL_STREAM_LLM)
    environment, _ = native_env
    return environment


def held_turn(native_env, provider, key, mode="ok", *, observed=None, **document):
    """TEST-ONLY INGRESS: what a production route would pass to lifecycle.stream."""
    manager = native_env[0][0]

    async def turn(binding):
        holder, _ = document_turn(native_env, key, _native_arbitration=binding, **document)
        if observed is not None:
            observed[key] = (asyncio.get_running_loop(), threading.current_thread().name)
        endpoint = f"http://127.0.0.1:{provider.server_port}/{mode}/v1"
        for chunk in await consume(holder, endpoint_url=endpoint, messages=PROMPT):
            yield chunk
        if holder.completion_decision.can_complete:
            # The result key is the chat message id, so it must be unique per turn.
            await finalize(holder, manager, key=f"result-{key}", content="Created via the combined runtime.")
            yield FINAL

    return turn


def phases(store):
    with store.inspect_snapshot() as raw:
        return [row[0] for row in raw.execute("SELECT kind FROM b2_events ORDER BY seq")]


def row_counts(store):
    with store.inspect_snapshot() as raw:
        return counts(raw)


def ports_by_mode(provider):
    out = {}
    for mode, port in provider.requests:
        out.setdefault(mode, []).append(port)
    return out


def worker_owned_clients(loops):
    """Provider clients owned by these loops: the primary slot or the per-loop registry."""
    owned = [client for loop, client in llm_core._loop_http_clients.items() if loop in loops]
    primary, owner = llm_core._http_client_owner
    if owner in loops and llm_core._http_client is primary and primary is not None:
        owned.append(primary)
    return owned


def assert_no_cross_loop_errors(caplog):
    assert "different event loop" not in caplog.text


@pytest.fixture
def writer_gate(monkeypatch):
    """Hold native writers so overlap and serialization are observable, then let them commit."""
    real_commit = document_creation.commit_document_creation
    gate = {"inside": [], "entered": threading.Event(), "release": threading.Event(), "lock": threading.Lock(),
            "peak": 0}

    def at_writer(prepared):
        with gate["lock"]:
            gate["inside"].append(threading.current_thread().name)
            gate["peak"] = max(gate["peak"], len(gate["inside"]))
        gate["entered"].set()
        try:
            assert gate["release"].wait(WAIT)
            return real_commit(prepared)
        finally:
            with gate["lock"]:
                gate["inside"].remove(threading.current_thread().name)

    monkeypatch.setattr(document_creation, "commit_document_creation", at_writer)
    try:
        yield gate
    finally:
        gate["release"].set()


async def test_independent_turns_run_concurrently_on_two_workers_with_keepalive_provider(
        native_env, runtime, provider, writer_gate, caplog):
    _, _, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "alpha")
    project_session(runtime, "s2", "bob", "beta")
    lifecycle = await _start_lifecycle(store)
    observed = {}
    try:
        with caplog.at_level(logging.ERROR):
            first = asyncio.create_task(collect(lifecycle.stream(
                held_turn(native_env, provider, "one", observed=observed))))
            second = asyncio.create_task(collect(lifecycle.stream(
                held_turn(native_env, provider, "two", observed=observed, owner="bob", session="s2",
                          project="beta"))))
            await reached(lambda: writer_gate["peak"] == 2, WAIT)  # both native writers inside together
            assert len(lifecycle.binding.arbiter.unresolved_leases) == 2
            writer_gate["release"].set()
            one, two = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
    finally:
        writer_gate["release"].set()
        assert await lifecycle.drain(5) == 0
    assert observed["one"][0] is not observed["two"][0] and observed["one"][1] != observed["two"][1]
    for events in (one, two):
        assert len(output_ids(events)) == 1 and events.count(FINAL) == 1, events[-3:]
        assert not any(event.startswith("event: error") for event in events)
    assert row_counts(store) == (2, 2, 2)
    assert phases(store).count("durable_finalized") == 2
    assert len(provider.requests) == 4  # two rounds per turn, no retries
    assert not lifecycle.binding.arbiter.unresolved_leases
    assert_no_cross_loop_errors(caplog)


async def test_successive_turns_alternate_workers_and_reuse_keepalive_per_owner(
        native_env, runtime, provider, caplog):
    """Reviewer reproduction at full runtime: later turns run on the other worker loop."""
    _, _, store, _, _ = runtime
    for index, (owner, project) in enumerate([("alice", "alpha"), ("bob", "beta"), ("carol", "gamma")]):
        project_session(runtime, f"s{index + 1}", owner, project)
    lifecycle = await _start_lifecycle(store)
    observed, results = {}, []
    try:
        with caplog.at_level(logging.ERROR):
            for index, (owner, project) in enumerate([("alice", "alpha"), ("bob", "beta"), ("carol", "gamma")]):
                turn = held_turn(native_env, provider, f"t{index}", observed=observed, owner=owner,
                                 session=f"s{index + 1}", project=project)
                results.append(await asyncio.wait_for(collect(lifecycle.stream(turn)), WAIT))
                await reached(lambda: lifecycle.serving.active_count == 0)
    finally:
        assert await lifecycle.drain(5) == 0
    assert observed["t0"][0] is not observed["t1"][0] and observed["t0"][0] is observed["t2"][0]
    assert all(len(output_ids(events)) == 1 and events.count(FINAL) == 1 for events in results)
    assert row_counts(store) == (3, 3, 3)
    ports = [port for _, port in provider.requests]
    assert len(ports) == 6
    # Each worker loop keeps its own keep-alive connection: t0 and t2 share one, t1 has another.
    assert ports[0] == ports[1] == ports[4] == ports[5] and ports[2] == ports[3] != ports[0]
    assert_no_cross_loop_errors(caplog)


async def test_same_source_turns_serialize_through_the_arbiter(native_env, runtime, provider, writer_gate):
    _, _, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    source_id = _user_message(native_env)
    try:
        first = asyncio.create_task(collect(lifecycle.stream(
            held_turn(native_env, provider, "first", source_id=source_id))))
        await reached(writer_gate["entered"].is_set, WAIT)
        second = asyncio.create_task(collect(lifecycle.stream(
            held_turn(native_env, provider, "second", source_id=source_id))))
        await reached(lambda: lifecycle.binding.arbiter.pending_count == 1, WAIT)
        assert writer_gate["peak"] == 1 and len(lifecycle.binding.arbiter.unresolved_leases) == 1
        writer_gate["release"].set()
        one, two = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
    finally:
        writer_gate["release"].set()
        assert await lifecycle.drain(5) == 0
    assert writer_gate["peak"] == 1
    assert one.count(FINAL) == 1 and two.count(FINAL) == 0 and not output_ids(two)
    assert row_counts(store) == (1, 1, 1)
    assert not lifecycle.binding.arbiter.unresolved_leases and lifecycle.binding.arbiter.pending_count == 0


async def test_revocation_while_queued_for_a_worker_is_enforced_at_execution(
        native_env, runtime, provider, writer_gate):
    _, database, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "gamma")
    project_session(runtime, "s2", "alice", "alpha", project_owner="bob")
    lifecycle = await _start_lifecycle(store, serving=ServingLimits(1, 1, 64, 10, 30))
    try:
        busy = asyncio.create_task(collect(lifecycle.stream(
            held_turn(native_env, provider, "busy", owner="alice", session="s1", project="gamma"))))
        await reached(writer_gate["entered"].is_set, WAIT)
        queued = asyncio.create_task(collect(lifecycle.stream(
            held_turn(native_env, provider, "queued", owner="alice", session="s2", project="alpha"))))
        await reached(lambda: lifecycle.serving.waiting_count == 1, WAIT)
        with database.engine.raw_connection() as raw:
            revoke_project_member(raw, "alpha", "alice")
            raw.commit()
        writer_gate["release"].set()
        busy_events, queued_events = await asyncio.wait_for(asyncio.gather(busy, queued), WAIT)
    finally:
        writer_gate["release"].set()
        assert await lifecycle.drain(5) == 0
    assert busy_events.count(FINAL) == 1
    assert queued_events.count(FINAL) == 0 and not output_ids(queued_events)
    assert row_counts(store) == (1, 1, 1)
    assert phases(store).count("dispatch_granted") == 1


@pytest.mark.parametrize("mode,reason", [
    ("bad", "malformed provider event after completion"),
    ("invalid", "no finish reason and no DONE before EOF"),
    ("slow", "valid closure after the settlement window"),
    ("reset", "transport reset after DONE"),
])
async def test_failed_provider_rounds_start_no_operation(native_env, runtime, provider, mode, reason, caplog):
    _, _, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    try:
        with caplog.at_level(logging.ERROR):
            events = await asyncio.wait_for(collect(lifecycle.stream(held_turn(native_env, provider, mode, mode))), WAIT)
    finally:
        assert await lifecycle.drain(5) == 0
    assert sum(event.startswith("event: error") for event in events) == 1, reason
    assert events.count(FINAL) == 0 and "data: [DONE]\n\n" not in events and not output_ids(events)
    assert row_counts(store) == (0, 0, 0)
    recorded = phases(store)
    assert "dispatch_granted" not in recorded and "result_saved" not in recorded
    assert len(provider.requests) == 1, "a failed round must not be retried"
    assert not lifecycle.binding.arbiter.unresolved_leases
    assert_no_cross_loop_errors(caplog)


async def test_client_disconnect_during_provider_stream_cancels_without_effects(native_env, runtime, provider):
    _, _, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    reader = asyncio.create_task(collect(lifecycle.stream(held_turn(native_env, provider, "cancel", "hold"))))
    try:
        await reached(provider.held.is_set, WAIT)
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
        await reached(lambda: lifecycle.serving.active_count == 0, WAIT)
        snapshot = lifecycle.serving.snapshot()
    finally:
        provider.release.set()
        assert await lifecycle.drain(5) == 0
    assert snapshot["cancelled"] == 1 and snapshot["failed"] == 0
    assert row_counts(store) == (0, 0, 0)
    recorded = phases(store)
    assert "cancel_requested" in recorded and "interruption_recorded" in recorded
    assert "dispatch_granted" not in recorded
    assert len(provider.requests) == 1


async def test_shutdown_with_outstanding_provider_work_drains_and_closes_worker_clients(
        native_env, runtime, provider):
    _, _, store, _, _ = runtime
    project_session(runtime, "s1", "alice", "alpha")
    lifecycle = await _start_lifecycle(store)
    worker_loops = [worker.loop for worker in lifecycle.serving._workers]
    served = asyncio.create_task(collect(lifecycle.stream(held_turn(native_env, provider, "shutdown", "hold"))))
    try:
        await reached(provider.held.is_set, WAIT)
        clients = worker_owned_clients(worker_loops)
        assert len(clients) == 1 and not clients[0].is_closed
        assert await lifecycle.drain(5) == 0  # close cancels the turn; the provider stream is aborted
        events = await asyncio.wait_for(served, WAIT)
    finally:
        provider.release.set()
    assert len(events) == 1 and '"status":503' in events[0] and "cancelled" in events[0]
    assert lifecycle.serving.alive_workers == 0
    assert clients[0].is_closed and not worker_owned_clients(worker_loops)  # closed on its own loop
    assert row_counts(store) == (0, 0, 0)
    assert "dispatch_granted" not in phases(store)
