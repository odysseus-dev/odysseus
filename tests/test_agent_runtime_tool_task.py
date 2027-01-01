"""Unit contract for ToolTask, the single owner of a tool call's task lifecycle."""
import asyncio
import contextvars
import gc

import pytest

from src.agent_runtime.tool_task import ToolTask

MARKER: contextvars.ContextVar = contextvars.ContextVar("tool_task_marker", default="unset")


async def _drain(tool):
    seen = []
    while (payload := await tool.next_progress()) is not None:
        seen.append(dict(payload))
    return seen


@pytest.mark.asyncio
async def test_progress_arrives_in_order_then_result_is_returned_unchanged():
    result_object = ("bash", {"output": "ok", "exit_code": 0})

    async def dispatch(progress):
        for n in range(3):
            await progress({"n": n})
        return result_object

    async with ToolTask(dispatch) as tool:
        assert await _drain(tool) == [{"n": 0}, {"n": 1}, {"n": 2}]
        assert await tool.result() is result_object


@pytest.mark.asyncio
async def test_next_progress_stays_terminal_after_the_sentinel():
    async def dispatch(progress):
        return "done"

    async with ToolTask(dispatch) as tool:
        assert await tool.next_progress() is None
        # A second call must not block forever on an empty queue.
        assert await asyncio.wait_for(tool.next_progress(), 1) is None
        assert await tool.result() == "done"


@pytest.mark.asyncio
async def test_dispatch_exception_ends_progress_and_propagates_from_result():
    async def dispatch(progress):
        await progress({"n": 1})
        raise RuntimeError("executor exploded")

    async with ToolTask(dispatch) as tool:
        assert await _drain(tool) == [{"n": 1}]
        with pytest.raises(RuntimeError, match="executor exploded"):
            await tool.result()


@pytest.mark.asyncio
async def test_early_exit_cancels_and_awaits_the_running_task_before_returning():
    state = {"cancelled": False, "cleaned": False}

    async def dispatch(progress):
        await progress({"n": 1})
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            await asyncio.sleep(0)  # unwinding takes real loop iterations
            state["cleaned"] = True
            raise

    async with ToolTask(dispatch) as tool:
        assert await tool.next_progress() == {"n": 1}
    assert state == {"cancelled": True, "cleaned": True}


@pytest.mark.asyncio
async def test_body_exception_still_cancels_and_is_not_suppressed():
    state = {"cancelled": False}

    async def dispatch(progress):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    with pytest.raises(ValueError, match="consumer failed"):
        async with ToolTask(dispatch):
            await asyncio.sleep(0)
            raise ValueError("consumer failed")
    assert state["cancelled"] is True


@pytest.mark.asyncio
async def test_enclosing_generator_aclose_cancels_the_task_before_aclose_returns():
    state = {"cancelled": False}

    async def dispatch(progress):
        await progress({"n": 1})
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            await asyncio.sleep(0)
            raise

    async def owner():
        async with ToolTask(dispatch) as tool:
            while (payload := await tool.next_progress()) is not None:
                yield payload

    gen = owner()
    assert await anext(gen) == {"n": 1}
    await gen.aclose()
    assert state["cancelled"] is True
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()] == []


@pytest.mark.asyncio
async def test_consumer_task_cancellation_propagates_and_cancels_the_tool_task():
    state = {"cancelled": False}
    started = asyncio.Event()

    async def dispatch(progress):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def consume():
        async with ToolTask(dispatch) as tool:
            await tool.next_progress()

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert state["cancelled"] is True


@pytest.mark.asyncio
async def test_finished_task_is_not_cancelled_on_exit():
    async def dispatch(progress):
        return "done"

    async with ToolTask(dispatch) as tool:
        await _drain(tool)
        task = tool._task
        assert await tool.result() == "done"
    assert task.done() and not task.cancelled()


@pytest.mark.asyncio
async def test_task_inherits_context_bound_before_entry_and_writes_do_not_leak():
    seen = {}

    async def dispatch(progress):
        seen["before"] = MARKER.get()
        MARKER.set("written-in-task")
        return "done"

    MARKER.set("bound-before-entry")
    async with ToolTask(dispatch) as tool:
        # Binding after the task exists must not reach it.
        MARKER.set("bound-after-entry")
        await _drain(tool)
        await tool.result()
    assert seen["before"] == "bound-before-entry"
    assert MARKER.get() == "bound-after-entry"


@pytest.mark.asyncio
async def test_instances_do_not_share_state_and_are_single_use():
    def dispatch_for(label):
        async def dispatch(progress):
            await progress({"who": label})
        return dispatch

    async with ToolTask(dispatch_for("first")) as first:
        async with ToolTask(dispatch_for("second")) as second:
            a, b = await _drain(first), await _drain(second)
    assert (a, b) == ([{"who": "first"}], [{"who": "second"}])
    with pytest.raises(RuntimeError, match="single use"):
        async with first:
            pass


@pytest.mark.asyncio
async def test_unretrieved_failure_after_cancel_leaves_no_loop_warning(caplog):
    async def dispatch(progress):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("failed while unwinding")

    async with ToolTask(dispatch):
        await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)
    assert "never retrieved" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("body_exit", ["normal", "cancelled", "failed"])
async def test_cancellation_during_cleanup_preserves_original_exit_and_joins_tool(body_exit):
    state = {"cancels_seen": 0, "unwound": False}
    started, unwinding, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failure = ValueError("consumer failed")

    async def dispatch(progress):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            state["cancels_seen"] += 1
            unwinding.set()
            await release.wait()
            state["unwound"] = True
            raise

    async def consume():
        async with ToolTask(dispatch):
            await started.wait()
            if body_exit == "cancelled":
                await asyncio.Future()
            if body_exit == "failed":
                raise failure

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    if body_exit == "cancelled":
        consumer.cancel("original cancel")
    await asyncio.wait_for(unwinding.wait(), 5)
    try:
        consumer.cancel("cancel during cleanup")
        await asyncio.sleep(0)
        assert not consumer.done()
    finally:
        release.set()
        if body_exit == "failed":
            with pytest.raises(ValueError) as raised:
                await consumer
            assert raised.value is failure
        else:
            with pytest.raises(asyncio.CancelledError) as raised:
                await consumer
            assert raised.value.args == (("original cancel",) if body_exit == "cancelled" else
                                         ("cancel during cleanup",))
            assert consumer.cancelled()
    assert state == {"cancels_seen": 1, "unwound": True}
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()] == []
