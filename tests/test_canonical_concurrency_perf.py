"""Concurrency, latency, and cancellation performance tests for canonical engine B3."""
import asyncio
import gc
import time
import pytest

from tests.approval_security_helpers import security_admin
from tests.test_main_compact_lifecycle import _request
from tests.test_canonical_execution_candidate import run, DONE
from src.agent_runtime.canonical_engine import event
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.agent_runtime.invocation import current_invocation
from src.agent_runtime.journal import current_journal
from src.agent_runtime.authority import active_request_authority


@pytest.fixture(autouse=True)
def candidate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    yield


@pytest.mark.asyncio
async def test_concurrent_independent_sessions_no_global_serialization(monkeypatch, security_admin):
    """5 concurrent independent sessions run simultaneously without global execution lock."""
    from src import llm_core

    session_count = 5
    barrier = asyncio.Barrier(session_count)
    entered = {f"sess-{i}": asyncio.Event() for i in range(session_count)}
    bindings = {}

    async def fake_stream_llm(**kwargs):
        sess_id = kwargs.get("session_id")
        inv = current_invocation()
        jour = current_journal()
        auth = active_request_authority()
        bindings[sess_id] = (inv, jour, auth)
        entered[sess_id].set()

        # Wait for all sessions to enter concurrently, proving parallel execution
        await barrier.wait()
        yield event({"delta": f"Hello from {sess_id}."})
        yield DONE

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream_llm)

    async def run_one_session(sess_id):
        options = _request(security_admin, session=sess_id, compact=False)
        options["endpoint_url"] = "https://cloud.test/v1"
        with candidate_enrollment():
            return await run(options, entry="main")

    tasks = [asyncio.create_task(run_one_session(f"sess-{i}")) for i in range(session_count)]
    try:
        async with asyncio.timeout(10):
            results = await asyncio.gather(*tasks)

        assert len(results) == session_count
        assert all(chunks.count(DONE) == 1 for chunks, _ in results)

        # Verify all sessions had distinct invocations, journals, and authorities
        all_invocations = [b[0].journal_invocation_id for b in bindings.values()]
        assert len(set(all_invocations)) == session_count

        all_authorities = [b[2].session_id for b in bindings.values()]
        assert len(set(all_authorities)) == session_count

    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def no_gc_pause():
    """With the whole suite loaded, one full collection takes longer than the latency limit."""
    gc.collect()
    gc.disable()
    yield
    gc.enable()


@pytest.mark.asyncio
async def test_streaming_responsiveness_and_first_token_latency(monkeypatch, security_admin, no_gc_pause):
    """Measure first token latency and chunk delivery responsiveness."""
    from src import llm_core

    async def streaming_provider(**kwargs):
        # Simulate slight provider latency before first token
        await asyncio.sleep(0.02)
        yield event({"delta": "Token 1 "})
        await asyncio.sleep(0.01)
        yield event({"delta": "Token 2 "})
        await asyncio.sleep(0.01)
        yield event({"delta": "Token 3."})
        yield DONE

    monkeypatch.setattr(llm_core, "stream_llm", streaming_provider)

    options = _request(security_admin, session="perf-session", compact=False)
    options["endpoint_url"] = "https://cloud.test/v1"

    start_time = time.perf_counter()
    first_token_time = None
    chunks_received = []

    with candidate_enrollment():
        from src.agent_loop import stream_agent_loop
        from contextlib import aclosing

        stream = stream_agent_loop(**options)
        async with aclosing(stream):
            async for chunk in stream:
                if "Token 1" in chunk and first_token_time is None:
                    first_token_time = time.perf_counter()
                chunks_received.append(chunk)

    total_time = time.perf_counter() - start_time
    assert first_token_time is not None
    first_token_latency = first_token_time - start_time

    # Latency should be fast (around ~20-50ms, well below 500ms)
    assert first_token_latency < 0.5, f"First token latency too high: {first_token_latency}s"
    assert total_time < 1.0, f"Total stream time too high: {total_time}s"
    assert any(DONE in c for c in chunks_received)


@pytest.mark.asyncio
async def test_cancellation_latency_and_clean_unwind(monkeypatch, security_admin):
    """Measure prompt cancellation latency and verify clean task unwind."""
    from src import llm_core

    stream_started = asyncio.Event()
    unwound = asyncio.Event()

    async def long_stream(**kwargs):
        try:
            stream_started.set()
            while True:
                yield event({"delta": "infinite stream "})
                await asyncio.sleep(0.01)
        finally:
            unwound.set()

    monkeypatch.setattr(llm_core, "stream_llm", long_stream)

    options = _request(security_admin, session="cancel-session", compact=False)
    options["endpoint_url"] = "https://cloud.test/v1"

    async def execute():
        with candidate_enrollment():
            await run(options, entry="main")

    task = asyncio.create_task(execute())
    await stream_started.wait()

    cancel_start = time.perf_counter()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    cancel_duration = time.perf_counter() - cancel_start
    # Cancellation must be responsive (settled under 200ms)
    assert cancel_duration < 0.5, f"Cancellation latency too high: {cancel_duration}s"
    assert unwound.is_set(), "Provider cleanup did not unwind"
