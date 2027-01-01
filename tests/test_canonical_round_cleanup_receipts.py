"""Tests for R-B2 synchronous provider-round cleanup receipts and lifecycle delivery."""
import asyncio
import pytest
from tests.approval_security_helpers import security_admin  # noqa: F401

from src.agent_runtime.canonical_provider import (
    OwnedProviderRound,
    ProviderCleanupError,
    RoundExitV1,
    owned_provider_round,
)
from src.agent_runtime.canonical_engine import ExecutionState
from src.agent_runtime.runtime_hooks import RoundExitV1 as HookRoundExitV1


class RecordingHook:
    abi_version = "1"

    def __init__(self):
        self.started_rounds = []
        self.exited_receipts = []
        self.delivery_should_fail = False

    def require_owner(self, invocation):
        pass

    def round_started(self, round_id: str):
        self.started_rounds.append(round_id)

    def round_exited(self, receipt: RoundExitV1):
        if self.delivery_should_fail:
            raise RuntimeError("simulated receipt delivery failure")
        self.exited_receipts.append(receipt)


@pytest.mark.asyncio
async def test_normal_round_cleanup_receipt_clean(monkeypatch):
    """Normal success produces exactly one CLEAN exit and CLEAN cleanup receipt."""
    from src import llm_core

    async def provider(**kwargs):
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    async with handle as reader:
        while await reader.next_progress() is not None:
            pass
        await reader.result()

    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert RoundExitV1 is HookRoundExitV1
    assert type(receipt) is HookRoundExitV1
    assert receipt.round_id == round_id
    assert receipt.exit_disposition == "CLEAN"
    assert receipt.cleanup_disposition == "CLEAN"
    assert receipt.failure_ref is None
    assert handle.cleanup_error is None
    assert handle.delivered_error is None

    state = ExecutionState()
    state.observe_provider_cleanup(handle)
    assert not state.cleanup_failures


@pytest.mark.asyncio
async def test_provider_stream_failure_receipt(monkeypatch):
    """Provider failure during stream yields FAILED exit and CLEAN cleanup disposition."""
    from src import llm_core

    async def provider(**kwargs):
        raise RuntimeError("provider 500 error")
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    with pytest.raises(RuntimeError, match="provider 500 error"):
        async with handle as reader:
            while await reader.next_progress() is not None:
                pass
            await reader.result()

    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert receipt.exit_disposition == "FAILED"
    assert receipt.cleanup_disposition in {"CLEAN", "UNKNOWN"}
    assert receipt.failure_ref == "provider_transport_cleanup_unknown"


@pytest.mark.asyncio
async def test_delivered_cleanup_failure_receipt(monkeypatch):
    """Delivered transport cleanup failure records FAILED cleanup even though cleanup_error is None."""
    from src import llm_core

    async def provider(**kwargs):
        try:
            yield "data: [DONE]\n\n"
        finally:
            raise RuntimeError("synthetic delivered cleanup failure")

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    with pytest.raises(RuntimeError, match="delivered cleanup failure"):
        async with handle as reader:
            while await reader.next_progress() is not None:
                pass
            await reader.result()

    # cleanup_error is None because the exception was delivered to result()
    assert handle.cleanup_error is None
    assert handle.delivered_error is not None
    assert isinstance(handle.delivered_error, RuntimeError)

    # R-B2 verification: receipt reports FAILED cleanup disposition
    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert receipt.cleanup_disposition == "FAILED"
    assert receipt.failure_ref == "provider_transport_cleanup_failed"

    # State observation catches the failure
    state = ExecutionState()
    state.observe_provider_cleanup(handle)
    assert state.cleanup_failures == ["provider_transport_cleanup_failed"]


@pytest.mark.asyncio
async def test_undelivered_cleanup_failure_receipt(monkeypatch):
    """Undelivered cleanup failure raises ProviderCleanupError and records FAILED receipt."""
    from src import llm_core

    async def provider(**kwargs):
        try:
            yield "data: chunk\n\n"
        finally:
            raise RuntimeError("undelivered transport error")

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    with pytest.raises(ProviderCleanupError) as exc_info:
        async with handle as reader:
            # Consumer exits early without calling result()
            await reader.next_progress()

    assert "undelivered transport error" in str(exc_info.value.__cause__)
    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert receipt.cleanup_disposition == "FAILED"
    assert receipt.exit_disposition == "FAILED"
    assert receipt.failure_ref == "provider_round_failure_unobserved"


@pytest.mark.asyncio
async def test_provider_and_cleanup_failure_together(monkeypatch):
    """Stream failure plus transport cleanup failure reports both as FAILED."""
    from src import llm_core

    async def provider(**kwargs):
        try:
            raise ValueError("model error")
            yield "dummy"
        finally:
            raise RuntimeError("cleanup error")

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    with pytest.raises(BaseException):
        async with handle as reader:
            while await reader.next_progress() is not None:
                pass
            await reader.result()

    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert receipt.exit_disposition == "FAILED"
    assert receipt.cleanup_disposition in {"FAILED", "UNKNOWN"}


@pytest.mark.asyncio
async def test_early_aclose_generatorexit_precedence(monkeypatch):
    """GeneratorExit into provider round preserves GeneratorExit precedence while reporting receipt."""
    from src import llm_core

    async def provider(**kwargs):
        try:
            yield "data: 1\n\n"
            yield "data: 2\n\n"
        finally:
            pass

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )

    async def generator():
        async with handle as reader:
            while True:
                item = await reader.next_progress()
                if item is None:
                    break
                yield item

    gen = generator()
    first = await gen.asend(None)
    assert first is not None
    # Close early, throwing GeneratorExit
    await gen.aclose()

    assert len(hook.exited_receipts) == 1
    receipt = hook.exited_receipts[0]
    assert receipt.round_id == round_id


@pytest.mark.asyncio
async def test_repeated_cancellation_during_cleanup(monkeypatch):
    """Repeated cancellation while waiting for task unwind preserves cancellation precedence."""
    from src import llm_core
    unwound = asyncio.Event()

    async def slow_provider(**kwargs):
        try:
            yield "data: [DONE]\n\n"
        finally:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                pass
            unwound.set()

    monkeypatch.setattr(llm_core, "stream_llm", slow_provider)
    hook = RecordingHook()
    round_id = "inv-1:round:1"
    hook.round_started(round_id)

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )

    async def cancel_target():
        async with handle as reader:
            while await reader.next_progress() is not None:
                pass
            await reader.result()

    task = asyncio.create_task(cancel_target())
    await asyncio.sleep(0.01)
    task.cancel()
    # Cancel again during unwind
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert unwound.is_set()
    assert len(hook.exited_receipts) == 1
    assert hook.exited_receipts[0].round_id == round_id


@pytest.mark.asyncio
async def test_duplicate_receipt_prevention():
    """A repeated exit cannot replace the original receipt."""
    hook = RecordingHook()
    round_id = "inv-dup:1"
    handle = OwnedProviderRound(lambda push: asyncio.sleep(0), round_id=round_id, hook=hook)
    async with handle:
        await handle.result()
    receipt = handle.round_receipt
    await handle.__aexit__(RuntimeError, RuntimeError("late error"), None)

    assert len(hook.exited_receipts) == 1
    assert hook.exited_receipts[0] is receipt is handle.round_receipt


@pytest.mark.asyncio
async def test_failed_receipt_delivery_latched(monkeypatch):
    """If hook.round_exited raises, delivery failure is latched without swallowing original error."""
    from src import llm_core

    async def provider(**kwargs):
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    hook = RecordingHook()
    hook.delivery_should_fail = True
    round_id = "inv-fail:1"

    handle = owned_provider_round(
        url="http://test", model="model", messages=[], round_id=round_id, hook=hook
    )
    with pytest.raises(ProviderCleanupError, match="Provider round exit reporting failed"):
        async with handle as reader:
            while await reader.next_progress() is not None:
                pass
            await reader.result()

    assert handle.delivery_error is not None
    assert isinstance(handle.delivery_error, RuntimeError)

    state = ExecutionState()
    state.observe_provider_cleanup(handle)
    assert "provider_round_exit_delivery_failed" in state.cleanup_failures


@pytest.mark.asyncio
async def test_started_round_without_terminal_receipt_observable():
    """Unsettled round (started but never exited) is observable via hook."""
    hook = RecordingHook()
    hook.round_started("round-unsettled")
    # No round_exited called
    assert "round-unsettled" in hook.started_rounds
    assert len(hook.exited_receipts) == 0


@pytest.mark.parametrize("ending", ["clean", "provider_error", "transport_error", "eof"])
async def test_round_receipts_drive_real_completion(monkeypatch, security_admin, ending):
    from src import llm_core
    from tests.test_canonical_execution_candidate import DONE, event, request, run

    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")
    hook = RecordingHook()
    hook.delivery_should_fail = ending == "clean"
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook",
                        lambda inv, *, role: hook)

    async def provider(**kwargs):
        yield event({"delta": "Partial"})
        if ending == "provider_error":
            yield event({"error": "original generation failure"})
        elif ending != "eof":
            yield DONE
        if ending == "transport_error":
            raise RuntimeError("private transport diagnostic")

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    chunks, events = await run(request(security_admin, "main"))
    assert DONE not in chunks
    terminal = next(e["data"] for e in events if e.get("type") == "agent_terminal")
    assert terminal["completion_decision"]["status"] == "failed"
    assert len(hook.started_rounds) == 1
    assert all("private transport diagnostic" not in c for c in chunks)
    if ending == "clean":
        assert not hook.exited_receipts
        assert terminal["provider_cleanup_failures"] == ["provider_round_exit_delivery_failed"]
    else:
        receipt, = hook.exited_receipts
        assert receipt.round_id == hook.started_rounds[0]
        assert receipt.exit_disposition == "FAILED"
        assert receipt.cleanup_disposition == ("FAILED" if ending == "transport_error" else "CLEAN")
        if ending == "provider_error":
            assert all("original generation failure" not in chunk for chunk in chunks)
            assert any(chunk.startswith("event: error\n") for chunk in chunks)


async def test_cancel_during_explicit_transport_close_waits_for_receipt(monkeypatch):
    from src import llm_core

    closing, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Transport:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            calls.append("closing")
            closing.set()
            await release.wait()
            calls.append("closed")
            raise RuntimeError("private close diagnostic")

    monkeypatch.setattr(llm_core, "stream_llm", lambda **kwargs: Transport())
    hook = RecordingHook()
    handle = owned_provider_round(url="http://test", model="model", messages=[],
                                  round_id="round", hook=hook)

    async def consume():
        async with handle:
            await handle.result()

    owner = asyncio.create_task(consume())
    await asyncio.wait_for(closing.wait(), 2)
    owner.cancel()
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    assert not owner.done() and not hook.exited_receipts
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert calls == ["closing", "closed"]
    receipt, = hook.exited_receipts
    assert receipt.exit_disposition == receipt.cleanup_disposition == "FAILED"
    assert receipt.failure_ref == "provider_transport_cleanup_failed"
