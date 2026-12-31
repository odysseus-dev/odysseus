import asyncio

import pytest

from src.research_handler import ResearchHandler


def _handler():
    handler = ResearchHandler.__new__(ResearchHandler)
    handler._legacy_engine = None
    handler._active_tasks = {}
    handler._shutdown = False
    return handler


def _start(handler, session_id="shutdown-test", on_complete=None):
    return handler.start_research(
        session_id, "query", "endpoint", "model", hard_timeout=None,
        on_complete=on_complete,
    )


@pytest.mark.asyncio
async def test_late_return_after_cancel_does_not_overwrite_cancelled_or_complete(monkeypatch):
    handler = _handler()
    entered = asyncio.Event()
    release = asyncio.Event()
    completed = []

    async def suppress_cancel(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return "late result"

    monkeypatch.setattr(handler, "call_research_service", suppress_cancel)
    monkeypatch.setattr(handler, "_save_result", lambda *args: None)
    _start(handler, on_complete=lambda *args: completed.append(args))
    await entered.wait()

    assert handler.cancel_research("shutdown-test") is True
    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert handler.get_status("shutdown-test")["status"] == "cancelled"
    assert handler.get_result("shutdown-test") is None
    assert completed == []


@pytest.mark.asyncio
async def test_cancel_before_body_and_repeated_cancel_keep_cancelled_status(monkeypatch):
    handler = _handler()
    called = []

    async def service(*args, **kwargs):
        called.append(True)
        return "result"

    monkeypatch.setattr(handler, "call_research_service", service)
    _start(handler, session_id="before-body")
    assert handler.cancel_research("before-body") is True
    assert handler.cancel_research("before-body") is False
    await asyncio.sleep(0)
    assert called == []
    assert handler.get_status("before-body")["status"] == "cancelled"


@pytest.mark.asyncio
async def test_start_after_shutdown_is_rejected():
    handler = _handler()
    handler._shutdown = True
    with pytest.raises(RuntimeError, match="shut down"):
        _start(handler, session_id="after-shutdown")


@pytest.mark.asyncio
async def test_shutdown_waits_with_bound_and_returns_pending_count(monkeypatch):
    handler = _handler()
    gate = asyncio.Event()

    async def wait_forever(*args, **kwargs):
        try:
            await gate.wait()
        except asyncio.CancelledError:
            await gate.wait()
        return "done"

    monkeypatch.setattr(handler, "call_research_service", wait_forever)
    _start(handler, session_id="pending")
    await asyncio.sleep(0)
    pending = await handler.shutdown(timeout=0)
    assert pending == 1
    assert handler.get_status("pending")["status"] == "cancelled"
    gate.set()
    await asyncio.gather(handler._active_tasks['pending']['task'], return_exceptions=True)


async def test_shutdown_retains_replaced_research_cleanup(monkeypatch):
    handler = _handler()
    entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def service(*args, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            await asyncio.Event().wait()
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()

    monkeypatch.setattr(handler, 'call_research_service', service)
    _start(handler, session_id='replacement')
    first = handler._active_tasks['replacement']['task']
    await entered.wait()
    _start(handler, session_id='replacement')
    second = handler._active_tasks['replacement']['task']
    await closing.wait()
    try:
        assert await handler.shutdown(timeout=0.01) == 1
        assert not first.done()
        assert await handler.shutdown(timeout=0) == 1
        assert first.cancelling() == 1
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert await handler.shutdown(timeout=1) == 0
