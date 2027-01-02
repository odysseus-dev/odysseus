"""B5-L-S serving qualification through a real Uvicorn process.

Each test starts ``tests.hv2_b5_l_s_server`` (the production app, lifespan and
F-02 native lifecycle with a test-installed native ingress) on a loopback port
and drives it over HTTP/SSE. Set ``HV2_EVIDENCE_DIR`` to record measurements.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import signal
import socket
import statistics
import subprocess
import sys
import time

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="native ownership requires POSIX")

ROOT = Path(__file__).resolve().parents[1]
WAIT = 20
EVIDENCE = os.environ.get("HV2_EVIDENCE_DIR")


def record(name, data):
    if EVIDENCE:
        target = Path(EVIDENCE) / f"{name}-py{sys.version_info.major}{sys.version_info.minor}.json"
        target.write_text(json.dumps(data, indent=1, sort_keys=True))


def server_env(path):
    return {
        **os.environ,
        "ODYSSEUS_DATA_DIR": str(path),
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "DATABASE_URL": f"sqlite:///{path / 'app.db'}",
        "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "true",
        "ODYSSEUS_INPROCESS_TASKS": "0",
        "ODYSSEUS_INPROCESS_POLLERS": "0",
        "ODYSSEUS_TOOL_INDEX_PREWARM": "0",
        "ODYSSEUS_STARTUP_WARMUPS": "0",
        "ODYSSEUS_MODEL_KEEPALIVE": "0",
        "AUTH_ENABLED": "false",
    }


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Served:
    def __init__(self, path, port, process):
        self.path, self.port, self.process = path, port, process
        self.base = f"http://127.0.0.1:{port}"
        self.client = httpx.AsyncClient(base_url=self.base, timeout=WAIT)

    async def state(self):
        return (await self.client.get("/hv2-test/state")).json()

    async def until(self, predicate, timeout=WAIT):
        async with asyncio.timeout(timeout):
            while not predicate(state := await self.state()):
                await asyncio.sleep(0.02)
        return state

    async def post(self, url, body=None):
        response = await self.client.post(url, json=body or {})
        response.raise_for_status()
        return response.json()

    def stop(self, sig=signal.SIGTERM, timeout=60):
        if self.process.poll() is None:
            self.process.send_signal(sig)
        try:
            self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(10)
            raise
        exit_file = self.path / "exit.json"
        return json.loads(exit_file.read_text()) if exit_file.exists() else None


@asynccontextmanager
async def served(path):
    (path / "effects").mkdir(exist_ok=True)
    (path / "exit.json").unlink(missing_ok=True)
    port = free_port()
    log = open(path / f"server-{port}.log", "w")
    process = subprocess.Popen(
        [sys.executable, "-B", "-m", "tests.hv2_b5_l_s_server", str(path), str(port)],
        cwd=ROOT, env=server_env(path), stdout=log, stderr=subprocess.STDOUT,
    )
    server = Served(path, port, process)
    try:
        async with asyncio.timeout(60):
            while True:
                if process.poll() is not None:
                    raise AssertionError((path / f"server-{port}.log").read_text()[-4000:])
                try:
                    if (await server.client.get("/api/health")).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)
        yield server
    finally:
        await server.client.aclose()
        if process.poll() is None:
            server.stop()
        log.close()


async def sse(base, url, body=None, *, events=None, limit=None, pause=None):
    """Collect SSE events with receive times. Leaving early closes the connection."""
    events = [] if events is None else events
    async with httpx.AsyncClient(base_url=base, timeout=WAIT) as client:
        async with client.stream("POST", url, json=body or {}) as response:
            buffer = ""
            async for text in response.aiter_text():
                buffer += text
                while "\n\n" in buffer:
                    raw, buffer = buffer.split("\n\n", 1)
                    events.append((time.monotonic(), raw + "\n\n"))
                    if pause is not None:
                        await pause(len(events))
                    if limit is not None and len(events) >= limit:
                        return events
    return events


def payloads(events):
    result = []
    for _, raw in events:
        if raw.startswith("data: {"):
            result.append(json.loads(raw[6:]))
    return result


def errors(events):
    return [json.loads(raw.split("data: ", 1)[1]) for _, raw in events if raw.startswith("event: error")]


def finals(events):
    return [raw for _, raw in events if raw.startswith("event: hv2-final")]


def doc_ids(events):
    return [item["doc_id"] for item in payloads(events) if item.get("type") == "tool_output" and "doc_id" in item]


def owner_threads(events):
    return [item["thread"] for item in payloads(events) if item.get("type") == "hv2_owner"]


async def probe(client, paths, duration, interval=0.05):
    latencies = {path: [] for path in paths}
    end = time.monotonic() + duration
    while time.monotonic() < end:
        for path in paths:
            began = time.monotonic()
            response = await client.get(path)
            assert response.status_code == 200, path
            latencies[path].append(time.monotonic() - began)
        await asyncio.sleep(interval)
    return latencies


def summary(values):
    ordered = sorted(values)
    return {"n": len(ordered), "min": ordered[0], "median": statistics.median(ordered),
            "p95": ordered[max(0, int(len(ordered) * 0.95) - 1)], "max": ordered[-1]}


SESSIONS = {"sessions": [
    {"id": "s1", "owner": "alice", "project": "alpha", "project_owner": "admin"},
    {"id": "s2", "owner": "bob", "project": "beta"},
]}


def native_body(owner="alice", session="s1", project="alpha", **extra):
    return {"owner": owner, "session": session, "project": project, **extra}


# -- A: independent concurrency ---------------------------------------------


async def test_a_independent_native_turns_overlap_off_the_asgi_loop(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        baseline = await server.state()
        assert baseline["pool"]["workers"] == 2 and baseline["pool"]["idle"] == 2
        callers = [name for name in baseline["threads"] if name.startswith("hv2-native-caller-")]
        assert len(callers) == 2
        began = time.monotonic()
        first = asyncio.create_task(sse(server.base, "/hv2-test/native/a1", native_body(gate="before")))
        second = asyncio.create_task(sse(server.base, "/hv2-test/native/a2",
                                         native_body("bob", "s2", "beta", gate="before")))
        both = await server.until(lambda s: all(s["gates"].get(k, {}).get("entered") for k in ("a1", "a2")))
        overlap_reached = time.monotonic() - began
        # Both native writers are inside the writer boundary at the same time.
        assert both["leases"] == 2 and both["pool"]["active"] == 2
        assert both["gates"]["a1"]["thread"] != both["gates"]["a2"]["thread"]
        assert {both["gates"][k]["thread"] for k in ("a1", "a2")} <= set(callers)
        latencies = await probe(server.client, ["/api/health", "/api/version"], 1.0)
        await server.post("/hv2-test/release/a1")
        await server.post("/hv2-test/release/a2")
        first_events, second_events = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
        end = await server.until(lambda s: s["pool"]["active"] == 0)
    for events in (first_events, second_events):
        assert len(doc_ids(events)) == 1 and len(finals(events)) == 1 and not errors(events)
    assert owner_threads(first_events) != owner_threads(second_events)
    assert end["counts"] == [2, 2, 2] and end["leases"] == 0 and end["owners"] == 0
    assert all(op == [True, True, True] for op in end["operations"])
    for path, values in latencies.items():
        assert max(values) < 0.5, (path, values)
    record("A-independent", {"overlap_reached_s": overlap_reached,
                             "latency": {path: summary(values) for path, values in latencies.items()},
                             "pool": end["pool"], "owner_threads": [owner_threads(first_events),
                                                                    owner_threads(second_events)]})


# -- B: resource contention -------------------------------------------------


async def test_b_same_resource_serializes_without_lock_leakage(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        source = (await server.post("/hv2-test/message", {"session": "s1", "project": "alpha"}))["source_id"]
        first = asyncio.create_task(sse(server.base, "/hv2-test/native/b1",
                                        native_body(source_id=source, gate="before")))
        await server.until(lambda s: s["gates"].get("b1", {}).get("entered"))
        second = asyncio.create_task(sse(server.base, "/hv2-test/native/b2", native_body(source_id=source)))
        contended = await server.until(lambda s: s["pending"] == 1)
        assert contended["leases"] == 1 and contended["pool"]["active"] == 2
        assert contended["counts"] == [0, 0, 0]
        await asyncio.sleep(0.3)
        assert (await server.state())["leases"] == 1  # still serialized
        await server.post("/hv2-test/release/b1")
        first_events, second_events = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
        end = await server.until(lambda s: s["pool"]["active"] == 0)
    assert len(doc_ids(first_events)) == 1 and finals(first_events)
    assert doc_ids(second_events) == []
    assert end["counts"] == [1, 1, 1] and end["leases"] == 0 and end["pending"] == 0
    assert sum(op[0] for op in end["operations"]) == 1  # one durable grant only
    record("B-contention", {"pool": end["pool"], "operations": end["operations"]})


# -- C: ASGI responsiveness -------------------------------------------------


async def test_c_asgi_loop_stays_responsive_during_worker_blocking(tmp_path):
    paths = ["/api/health", "/api/version", "/hv2-test/state"]
    async with served(tmp_path) as server:
        idle = await probe(server.client, paths, 0.5)
        blocked = asyncio.create_task(sse(server.base, "/hv2-test/stream/c1?n=1&sync_block_ms=1500"))
        await server.until(lambda s: s["pool"]["active"] == 1)
        during = await probe(server.client, paths, 1.0)
        events = await asyncio.wait_for(blocked, WAIT)
        # Control: the same blocking call on the ASGI loop itself.
        control_block = asyncio.create_task(server.client.post("/hv2-test/block-asgi?ms=1500"))
        await asyncio.sleep(0.1)
        control = await probe(server.client, ["/api/health"], 0.5)
        await control_block
    assert payloads(events)[-1] == {"seq": 0, "t": payloads(events)[-1]["t"]}
    for path in paths:
        assert max(during[path]) < 0.25, (path, during[path])
    assert max(control["/api/health"]) > 1.0  # the probe detects a blocked ASGI loop
    record("C-responsiveness", {"idle": {p: summary(v) for p, v in idle.items()},
                                "worker_blocking": {p: summary(v) for p, v in during.items()},
                                "asgi_blocking_control": summary(control["/api/health"])})


# -- D: admission limits ----------------------------------------------------


async def test_d_admission_is_bounded_and_cancellation_releases_waiting_capacity(tmp_path):
    holding = "/hv2-test/stream/{}?n=2000&delay_ms=20"
    async with served(tmp_path) as server:
        holders = [asyncio.create_task(sse(server.base, holding.format(f"d{i}"))) for i in range(2)]
        await server.until(lambda s: s["pool"]["active"] == 2)
        waiters = [asyncio.create_task(sse(server.base, holding.format(f"w{i}"))) for i in range(2)]
        await server.until(lambda s: s["pool"]["waiting"] == 2)
        began = time.monotonic()
        refused = await sse(server.base, holding.format("over"))
        refusal_s = time.monotonic() - began
        assert errors(refused) == [{"error": "Native execution capacity is full.", "status": 503,
                                    "fallback_eligible": False}]
        assert refusal_s < 0.5
        waiters[0].cancel()  # client disconnects while waiting for admission
        await asyncio.gather(waiters[0], return_exceptions=True)
        after_cancel = await server.until(lambda s: s["pool"]["waiting"] == 1)
        for task in holders:
            task.cancel()
        await asyncio.gather(*holders, return_exceptions=True)
        admitted = await server.until(lambda s: s["pool"]["waiting"] == 0 and s["pool"]["active"] == 1)
        waiters[1].cancel()
        await asyncio.gather(waiters[1], return_exceptions=True)
        end = await server.until(lambda s: s["pool"]["active"] == 0)
    assert after_cancel["pool"]["active"] == 2
    assert admitted["pool"]["admitted"] == 3
    pool = end["pool"]
    assert pool["rejected"] == 1 and pool["peak_waiting"] == 2 and pool["idle"] == 2
    assert pool["cancelled"] == 3 and pool["alive_workers"] == 2
    record("D-admission", {"refusal_latency_s": refusal_s, "pool": pool})


# -- E: SSE ordering and backpressure ---------------------------------------


async def test_e_sse_order_latency_and_bounded_buffering(tmp_path):
    async with served(tmp_path) as server:
        fast = await sse(server.base, "/hv2-test/stream/e1?n=5000")
        before = await server.state()

        async def slow(count):
            if count % 100 == 0:
                await asyncio.sleep(0.05)

        slow_events = await sse(server.base, "/hv2-test/stream/e2?n=3000", pause=slow)
        after = await server.until(lambda s: s["pool"]["active"] == 0)
    for events, count in ((fast, 5000), (slow_events, 3000)):
        items = [item for item in payloads(events) if "seq" in item]
        assert [item["seq"] for item in items] == list(range(count))
        assert events[-1][1] == "data: [DONE]\n\n" and not errors(events)
    latency = [received - item["t"] for (received, _), item in zip(fast[1:], payloads(fast)[1:]) if "seq" in item]
    assert after["pool"]["peak_buffered"] <= 64 and after["pool"]["completed"] == 2
    record("E-sse", {"delivery_latency_s": summary(latency), "events": 5000,
                     "fast_duration_s": fast[-1][0] - fast[0][0],
                     "slow_duration_s": slow_events[-1][0] - slow_events[0][0],
                     "peak_buffered": after["pool"]["peak_buffered"],
                     "rss_kib": {"after_fast": before["rss_kib"], "after_slow": after["rss_kib"]}})


# -- F: disconnect and cancellation -----------------------------------------


async def test_f_disconnects_cancel_streaming_contention_and_persistence_safely(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        # Streaming: leave after three events.
        began = time.monotonic()
        partial = await sse(server.base, "/hv2-test/stream/f1?n=2000&delay_ms=10", limit=3)
        streamed = await server.until(lambda s: s["pool"]["cancelled"] == 1 and s["pool"]["active"] == 0)
        streaming_cancel_s = time.monotonic() - began
        assert len(partial) == 3

        # Resource contention: the queued contender withdraws without a grant.
        source = (await server.post("/hv2-test/message", {"session": "s1", "project": "alpha"}))["source_id"]
        holder = asyncio.create_task(sse(server.base, "/hv2-test/native/f2",
                                         native_body(source_id=source, gate="before")))
        await server.until(lambda s: s["gates"].get("f2", {}).get("entered"))
        queued = asyncio.create_task(sse(server.base, "/hv2-test/native/f3", native_body(source_id=source)))
        await server.until(lambda s: s["pending"] == 1)
        queued.cancel()
        await asyncio.gather(queued, return_exceptions=True)
        withdrawn = await server.until(lambda s: s["pending"] == 0 and s["pool"]["active"] == 1)
        await server.post("/hv2-test/release/f2")
        holder_events = await asyncio.wait_for(holder, WAIT)
        assert len(doc_ids(holder_events)) == 1 and finals(holder_events)

        # Durable persistence: disconnect while the writer is inside its
        # synchronous section. The worker stays busy until the write returns.
        persisting = asyncio.create_task(sse(server.base, "/hv2-test/native/f4",
                                             native_body("bob", "s2", "beta", gate="before")))
        await server.until(lambda s: s["gates"].get("f4", {}).get("entered"))
        persisting.cancel()
        await asyncio.gather(persisting, return_exceptions=True)
        await asyncio.sleep(0.3)
        busy = await server.state()
        assert busy["pool"]["active"] == 1 and busy["leases"] == 1
        await server.post("/hv2-test/release/f4")
        end = await server.until(lambda s: s["pool"]["active"] == 0 and s["leases"] == 0)
    assert withdrawn["counts"] == [0, 0, 0]
    # f2 and f4 wrote; f3 never received a durable grant.
    assert end["counts"] == [2, 2, 2]
    assert sum(op[0] for op in end["operations"]) == 2
    assert all(op[2] for op in end["operations"] if op[0])  # every granted write has evidence
    pool = end["pool"]
    assert pool["cancelled"] == 3 and pool["completed"] == 1 and pool["idle"] == 2
    record("F-disconnect", {"streaming_disconnect_to_release_s": streaming_cancel_s,
                            "pool": pool, "operations": end["operations"], "streamed_pool": streamed["pool"]})


# -- G: shutdown and restart ------------------------------------------------


async def test_g_idle_shutdown_joins_workers_and_releases_the_domain(tmp_path):
    async with served(tmp_path) as server:
        assert len([n for n in (await server.state())["threads"] if n.startswith("hv2-native-caller-")]) == 2
        began = time.monotonic()
        report = server.stop()
        elapsed = time.monotonic() - began
    assert server.process.returncode == 0
    assert report["runtime_unresolved"] == 0 and not report["native_retained"]
    assert report["caller_threads"] == [] and report["alive_workers"] == 0
    async with served(tmp_path) as again:  # the POSIX domain lock was released
        assert (await again.state())["pool"]["workers"] == 2
    record("G-idle-shutdown", {"shutdown_s": elapsed, "report": report})


async def test_g_shutdown_with_active_and_queued_turns_drains_without_false_success(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        # Caller-owned lists keep every received event even if shutdown cuts the stream.
        received = {key: [] for key in ("g1", "g2", "g3")}
        active = [asyncio.create_task(sse(server.base, f"/hv2-test/native/{key}", body, events=received[key]))
                  for key, body in (("g1", native_body(gate="before", hold=1.5)),
                                    ("g2", native_body("bob", "s2", "beta", gate="before", hold=1.5)))]
        await server.until(lambda s: all(s["gates"].get(k, {}).get("entered") for k in ("g1", "g2")))
        queued = asyncio.create_task(sse(server.base, "/hv2-test/stream/g3?n=5", events=received["g3"]))
        await server.until(lambda s: s["pool"]["waiting"] == 1)
        began = time.monotonic()
        report = await asyncio.to_thread(server.stop)
        drain_s = time.monotonic() - began
        outcomes = await asyncio.gather(*active, queued, return_exceptions=True)
    assert server.process.returncode == 0
    assert report["runtime_unresolved"] == 0 and not report["native_retained"]
    assert report["caller_threads"] == []
    for key in ("g1", "g2"):
        # The turn ran on a caller-loop worker, and never reported durable success.
        assert owner_threads(received[key]), key
        assert not finals(received[key]), "cancelled turns must not report durable success"
    # The queued turn was never admitted: no turn events, at most one controlled error.
    assert not [item for item in payloads(received["g3"]) if "seq" in item or item.get("type") == "hv2_owner"]
    assert len(errors(received["g3"])) <= 1
    async with served(tmp_path) as again:
        state = await again.state()
    # Both writers were already inside synchronous code: their commits and
    # evidence are durable, but neither turn finalized a successful result.
    assert state["counts"] == [2, 2, 2]
    assert all(op == [True, True, True] for op in state["operations"])
    record("G-active-shutdown", {"shutdown_s": drain_s, "report": report,
                                 "stream_outcomes": [type(item).__name__ for item in outcomes],
                                 "terminal_events": {key: [raw for _, raw in events][-1:]
                                                     for key, events in received.items()}})


async def test_g_uncertain_operation_is_retained_and_recovered_without_replay(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        source = (await server.post("/hv2-test/message", {"session": "s1", "project": "alpha"}))["source_id"]
        stuck = asyncio.create_task(sse(server.base, "/hv2-test/native/u1",
                                        native_body(source_id=source, gate="before", hold=120)))
        await server.until(lambda s: s["gates"].get("u1", {}).get("entered"))
        began = time.monotonic()
        report = await asyncio.to_thread(server.stop)
        exit_s = time.monotonic() - began
        await asyncio.gather(stuck, return_exceptions=True)
    assert server.process.returncode == 0
    # The writer never returned: drain reports it and F-02 retains the binding.
    assert report["runtime_unresolved"] >= 1 and report["native_retained"]
    assert report["alive_workers"] == 1
    async with served(tmp_path) as again:
        recovered = await again.state()
        assert recovered["counts"] == [0, 0, 0]
        assert recovered["operations"] == [[True, True, False]]  # granted, entered, no evidence
        overlap = await sse(again.base, "/hv2-test/native/u2", native_body(source_id=source))
        disjoint = await sse(again.base, "/hv2-test/native/u3", native_body("bob", "s2", "beta"))
        end = await again.until(lambda s: s["pool"]["active"] == 0)
    assert doc_ids(overlap) == [] and not finals(overlap)  # never replayed
    assert len(doc_ids(disjoint)) == 1 and finals(disjoint)
    assert end["counts"] == [1, 1, 1]
    assert end["operations"][0] == [True, True, False]
    record("G-uncertain-shutdown", {"exit_s": exit_s, "report": report, "recovered": recovered["operations"],
                                    "after": end["operations"]})


# -- H: authorization revocation --------------------------------------------


async def test_h_revocation_refuses_turn_queued_behind_contention(tmp_path):
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        source = (await server.post("/hv2-test/message", {"session": "s1", "project": "alpha"}))["source_id"]
        first = asyncio.create_task(sse(server.base, "/hv2-test/native/h1",
                                        native_body(source_id=source, gate="both")))
        await server.until(lambda s: s["gates"].get("h1", {}).get("entered"))
        second = asyncio.create_task(sse(server.base, "/hv2-test/native/h2", native_body(source_id=source)))
        await server.until(lambda s: s["pending"] == 1)
        await server.post("/hv2-test/release/h1")
        await server.until(lambda s: s["gates"]["h1"]["committed"])
        # Revoke after the holder's commit, while the contender still waits for the lease.
        await server.post("/hv2-test/revoke", {"project": "alpha", "member": "alice"})
        assert (await server.state())["pending"] == 1
        await server.post("/hv2-test/release/h1?phase=after")
        first_events, second_events = await asyncio.wait_for(asyncio.gather(first, second), WAIT)
        end = await server.until(lambda s: s["pool"]["active"] == 0 and s["leases"] == 0)
    assert len(doc_ids(first_events)) == 1
    assert doc_ids(second_events) == [] and not finals(second_events)
    assert end["counts"] == [1, 1, 1]
    assert sum(op[0] for op in end["operations"]) == 1


async def test_h_revocation_while_waiting_for_a_worker_is_seen_at_execution(tmp_path):
    holding = "/hv2-test/stream/{}?n=2000&delay_ms=20"
    async with served(tmp_path) as server:
        await server.post("/hv2-test/setup", SESSIONS)
        holders = [asyncio.create_task(sse(server.base, holding.format(f"hw{i}"))) for i in range(2)]
        await server.until(lambda s: s["pool"]["active"] == 2)
        queued = asyncio.create_task(sse(server.base, "/hv2-test/native/h3", native_body()))
        await server.until(lambda s: s["pool"]["waiting"] == 1)
        # alice is a member (not owner) of alpha. Revoke while the turn waits for a worker.
        await server.post("/hv2-test/revoke", {"project": "alpha", "member": "alice"})
        for task in holders:
            task.cancel()
        await asyncio.gather(*holders, return_exceptions=True)
        events = await asyncio.wait_for(queued, WAIT)
        end = await server.until(lambda s: s["pool"]["active"] == 0)
    assert doc_ids(events) == [] and not finals(events)
    assert end["counts"] == [0, 0, 0]
    assert not any(op[0] for op in end.get("operations", []))
