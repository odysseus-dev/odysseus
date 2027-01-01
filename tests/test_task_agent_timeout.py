"""A stalled scheduled turn must release the serial model slot (#4826)."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from core import database
from src.agent_runtime.authority import seal_task_authority
from src.task_scheduler import TaskScheduler
from tests.helpers.database import disposable_database


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    def setting(key, default=None):
        return 1 if key == "task_agent_timeout_seconds" else default

    monkeypatch.setattr("src.settings.get_setting", setting)
    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", AsyncMock())
    monkeypatch.setattr("src.interactive_gate.has_foreground_activity", lambda: False)
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **kwargs: [])
    monkeypatch.setattr("src.task_scheduler._resolve_task_timezone", lambda *args: "UTC")
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        url = "http://127.0.0.1:49151/v1"
        with factory() as db:
            db.add(database.ModelEndpoint(id="ep", name="test", owner="alice", base_url=url))
            for name in ("first", "second", "chain"):
                db.add(database.ScheduledTask(
                    id=name, owner="alice", name=name, prompt=name, task_type="llm",
                    model=name, endpoint_url=url, schedule="daily", scheduled_time="08:00",
                    output_target="notification", then_task_id="chain" if name == "first" else None,
                    request_authority_json=seal_task_authority(name, "llm", None, owner="alice"),
                ))
            db.commit()
        scheduler = TaskScheduler(None)
        monkeypatch.setattr(scheduler, "_deliver_task_result", AsyncMock())
        monkeypatch.setattr(scheduler, "_log_to_assistant", Mock())
        monkeypatch.setattr(scheduler, "_run_chained", AsyncMock())
        yield scheduler


async def test_timeout_preserves_partial_and_drains_queue(scheduler, monkeypatch):
    entered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()
    order = []

    async def stream(*, model, **kwargs):
        order.append((model, asyncio.current_task()))
        if model == "first":
            try:
                yield 'data: {"delta":"Partial answer"}\n\n'
                yield 'data: {"delta":"private reasoning","thinking":true}\n\n'
                entered.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                order.append(("closed", asyncio.current_task()))
        yield 'data: {"delta":"Finished"}\n\n'
        yield 'data: {"type":"completion_decision","data":{"status":"verified"}}\n\n'

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    try:
        assert await scheduler.run_task_now("first")
        first = scheduler._task_handles["first"]
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert await scheduler.run_task_now("second")
        second = scheduler._task_handles["second"]
        await asyncio.wait_for(closing.wait(), timeout=4)
        assert scheduler._run_semaphore.locked()
        assert order == [("first", first)]
        with database.SessionLocal() as db:
            assert db.query(database.TaskRun).filter_by(task_id="second").one().status == "queued"
        release.set()
        _, pending = await asyncio.wait([first, second], timeout=4)
        assert not pending, "stalled stream retained the model slot"
    finally:
        release.set()
        await scheduler.stop()

    assert order == [("first", first), ("closed", first), ("second", second)]
    with database.SessionLocal() as db:
        rows = {row.task_id: row for row in db.query(database.TaskRun)}
        failed, completed = rows["first"], rows["second"]
        assert failed.status == "error" and "timed out" in failed.error
        assert "task_agent_timeout_seconds" in failed.error
        assert failed.result == "Partial answer"
        assert failed.finished_at and failed.task.last_run and failed.task.next_run
        assert completed.status == "success" and completed.result == "Finished"
        assert completed.finished_at and completed.task.last_run
        assert scheduler.pop_notifications("alice")[0]["body"] == failed.error
    scheduler._deliver_task_result.assert_awaited_once()
    assert scheduler._deliver_task_result.await_args.args[1] == "Finished"
    scheduler._log_to_assistant.assert_called_once()
    scheduler._run_chained.assert_not_called()
    assert not scheduler._task_handles and not scheduler._executing


@pytest.mark.parametrize("emit_draft", [True, False])
async def test_stalled_provider_draft_remains_partial(scheduler, monkeypatch, emit_draft):
    """Stub only the provider; keep the canonical turn and completion gate real."""
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def provider(**kwargs):
        try:
            if emit_draft:
                yield 'data: {"delta":"Partial provider draft"}\n\n'
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr("src.llm_core.stream_llm", provider)
    try:
        assert await scheduler.run_task_now("first")
        handle = scheduler._task_handles["first"]
        await asyncio.wait_for(entered.wait(), timeout=3)
        await asyncio.wait_for(handle, timeout=4)
    finally:
        await scheduler.stop()

    assert closed.is_set()
    with database.SessionLocal() as db:
        row = db.query(database.TaskRun).filter_by(task_id="first").one()
        assert row.status == "error"
        assert "task_agent_timeout_seconds" in row.error
        # The upstream completion gate now releases draft text live, but it
        # does not authorize successful completion without a terminal decision.
        assert row.result == ("Partial provider draft" if emit_draft else row.error)
        assert scheduler.pop_notifications("alice")[0]["body"] == row.error
    scheduler._deliver_task_result.assert_not_awaited()
    scheduler._run_chained.assert_not_called()


async def test_provider_timeout_is_not_the_scheduler_deadline(scheduler, monkeypatch):
    async def stream(**kwargs):
        raise TimeoutError("inner timeout")
        yield

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    with database.SessionLocal() as db:
        task = db.get(database.ScheduledTask, "first")
        with pytest.raises(TimeoutError, match="inner timeout"):
            await scheduler._run_agent_loop(task.endpoint_url, task.model, task, "session")


@pytest.mark.parametrize("terminal", ["verified", "cancelled"])
async def test_expired_stream_cannot_override_timeout(scheduler, monkeypatch, terminal):
    async def stream(**kwargs):
        try:
            yield 'data: {"delta":"Released text"}\n\n'
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if terminal == "verified":
                yield 'data: {"type":"completion_decision","data":{"status":"verified"}}\n\n'
            else:
                payload = {"type": "agent_terminal", "data": {
                    "status": "cancelled", "action_receipts": [{"action_id": "a"}],
                    "effect_assessments": [{"verdict": "unknown"}],
                }}
                yield f"data: {json.dumps(payload)}\n\n"

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    with database.SessionLocal() as db:
        task = db.get(database.ScheduledTask, "first")
        async with asyncio.timeout(4):
            result = await scheduler._run_agent_loop(task.endpoint_url, task.model, task, "session")
    assert result.outcome.scheduler_status == "error"
    assert result == "Released text"
    assert "timed out" in result.outcome.scheduler_error
    assert not result.outcome.retry_safe
    if terminal == "cancelled":
        assert result.outcome.receipts == [{"action_id": "a"}]
        assert result.outcome.effect_assessments == [{"verdict": "unknown"}]
    assert not asyncio.current_task().cancelling()


@pytest.mark.parametrize(("value", "expected"), [
    (1, 1), ("3600", 3600), (86400, 86400), (86401, 86400), (0, 1800), (-1, 1800), (True, 1800),
    (1.5, 1800), ("invalid", 1800), (None, 1800), (float("inf"), 1800),
])
def test_scheduled_agent_deadline_is_bounded(monkeypatch, value, expected):
    from src.task_scheduler import _task_agent_timeout_seconds

    monkeypatch.setattr("src.settings.get_setting", lambda key, default: value)
    assert _task_agent_timeout_seconds() == expected


@pytest.mark.parametrize("during_aclose", [True, False])
async def test_expired_stream_close_timeout_propagates(scheduler, monkeypatch, during_aclose):
    async def stream(**kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            try:
                if during_aclose:
                    yield 'data: {"type":"cancelled"}\n\n'
            finally:
                raise TimeoutError("transport close failed")

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    with database.SessionLocal() as db:
        task = db.get(database.ScheduledTask, "first")
        async with asyncio.timeout(4):
            with pytest.raises(TimeoutError, match="transport close failed"):
                await scheduler._run_agent_loop(task.endpoint_url, task.model, task, "session")


@pytest.mark.parametrize(("source", "message"), [
    ("user", "Stopped by user"),
    ("shutdown", "Stopped for application shutdown"),
    ("foreground", "Interrupted because you started using Odysseus"),
])
async def test_external_cancellation_keeps_abort_policy(scheduler, monkeypatch, source, message):
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def stream(**kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield
        finally:
            closed.set()

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    monkeypatch.setattr("src.task_scheduler._task_agent_timeout_seconds", lambda: 60)
    try:
        async with asyncio.timeout(5):
            assert await scheduler.run_task_now("first")
            handle = scheduler._task_handles["first"]
            await entered.wait()
            if source == "user":
                assert await scheduler.stop_task("first")
            elif source == "shutdown":
                assert await scheduler.stop() == 0
            else:
                assert await scheduler.stop_background_tasks_for_foreground(owner="alice") == 1
            await handle
    finally:
        await scheduler.stop()

    assert closed.is_set()
    with database.SessionLocal() as db:
        row = db.query(database.TaskRun).one()
        assert row.status == "aborted" and row.error == message and row.finished_at
        if source == "foreground":
            # The current scheduler advances to the regular schedule, not a retry.
            assert row.task.next_run > row.task.last_run
            assert row.task.next_run.strftime("%H:%M") == "08:00"
    scheduler._deliver_task_result.assert_not_awaited()
    scheduler._run_chained.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
async def test_notification_and_chaining_follow_completion(scheduler, monkeypatch, success):
    async def stream(**kwargs):
        yield 'data: {"delta":"Answer"}\n\n'
        if success:
            yield 'data: {"type":"completion_decision","data":{"status":"verified"}}\n\n'
        else:
            yield 'event: error\ndata: {"error":"private upstream detail"}\n\n'

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
    await scheduler._execute_task("first")
    if scheduler._owned_tasks:
        await asyncio.gather(*scheduler._owned_tasks)
    notification, = scheduler.pop_notifications("alice")
    with database.SessionLocal() as db:
        row = db.query(database.TaskRun).one()
        assert row.result == "Answer"
        if success:
            assert notification["status"] == "success" and notification["body"] == "Answer"
            scheduler._deliver_task_result.assert_awaited_once()
            scheduler._run_chained.assert_awaited_once_with("chain")
        else:
            assert notification["status"] == "error" and notification["body"] == row.error
            assert "provider error" in row.error and "private" not in row.error
            scheduler._deliver_task_result.assert_not_awaited()
            scheduler._run_chained.assert_not_called()
