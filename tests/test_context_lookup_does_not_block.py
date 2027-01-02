"""A model server that does not answer must not stop everybody else."""
import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from src import context_compactor, llm_core, model_context
from tests.helpers.outbound_fakes import route_safe_requests_to_patched_httpx

URL = "http://127.0.0.1:9/v1"
MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.fixture(autouse=True)
def silent_server(monkeypatch):
    """Every question about the context window waits, then times out."""
    route_safe_requests_to_patched_httpx(monkeypatch)
    asked = []

    def get(url, timeout):
        asked.append(url)
        time.sleep(0.4)
        raise httpx.ReadTimeout("no answer")

    monkeypatch.setattr(model_context.httpx, "get", get)
    monkeypatch.setattr(model_context, "_recent_context_cache", {})
    return asked


async def longest_pause(work) -> float:
    """Run ``work`` and return the longest time in which nothing else could run."""
    longest, finished = 0.0, False

    async def others():
        nonlocal longest
        while not finished:
            before = time.perf_counter()
            await asyncio.sleep(0.005)
            longest = max(longest, time.perf_counter() - before)

    other = asyncio.create_task(others())
    await asyncio.sleep(0.02)
    try:
        await work
    finally:
        finished = True
        await other
    return longest


async def compact():
    session = SimpleNamespace(id="s", history=[], preserve_raw_history=False)
    await context_compactor.maybe_compact(session, URL, "sleepy", list(MESSAGES), {}, owner="tester")


async def background_call():
    with pytest.raises(Exception):
        await llm_core.llm_call_async(URL, "sleepy", MESSAGES, max_tokens=50, timeout=1, max_retries=1)


async def agent_request():
    def fit(index, url, model, headers):
        return {"messages": MESSAGES[: model_context.budget_context_for_model(url, model) or 1]}

    async for _ in llm_core.stream_llm_with_fallback([(URL, "sleepy", {})], MESSAGES, candidate_request_factory=fit):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("work", [compact, background_call, agent_request])
async def test_other_requests_continue(work, silent_server):
    assert await longest_pause(work()) < 0.3
    assert len(silent_server) == 1, "a server that did not answer is not asked again at once"
