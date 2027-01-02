"""Gate 08 final corrections: what a scheduled task reports when its operation is refused.

A restored scheduled task carries inherited authority: nothing in it can obtain an
approval card, so an operation Gate 08 does not grant is refused outright. The run must
not be recorded as having succeeded. These tests drive the real ``_execute_task_locked``,
``_run_agent_loop``, agent loop, dispatcher and outcome reader against a disposable
database with a scripted model and an inert executor. Nothing is sent or executed.
"""
import json
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime.authority import seal_task_authority
from src.agent_runtime.outcome import OutcomeReader
from src.tool_approvals import tool_approval_store
from tests.test_gate08_email_semantics import SEND, inert_email_backend  # noqa: F401
from tests.test_gate08_remediation_authority import _legacy_llm_snapshot, _patch_admin

EMAIL_PROMPT = "Email me the disk usage report every morning"


@pytest.fixture
def scheduled(monkeypatch, tmp_path, inert_email_backend):
    """Run one persisted scheduled LLM task through the real scheduler and loop."""
    import core.database as database
    import src.context_compactor as context_compactor
    import src.llm_core as llm_core
    import src.model_context as model_context
    import src.tool_index as tool_index
    from src.task_scheduler import TaskScheduler
    from tests.helpers.database import disposable_database

    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    monkeypatch.setattr(context_compactor, "get_context_length", lambda *a, **k: 128_000)
    monkeypatch.setattr(model_context, "_query_context_length", lambda *a, **k: (128_000, True))
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: default)
    monkeypatch.setattr("src.task_scheduler._resolve_task_timezone", lambda *a: "UTC")
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **k: [])

    async def quiet(*args, **kwargs):
        return None

    monkeypatch.setattr("src.interactive_gate.wait_for_interactive_quiet", quiet)

    async def no_provider(*args, **kwargs):
        raise RuntimeError("no direct provider in this harness")
        yield

    monkeypatch.setattr(llm_core, "llm_call_async", no_provider)
    _patch_admin(monkeypatch, True)
    from src.agent_runtime.journal import mark_dispatch

    def perform_inert_operation(*args, **kwargs):
        mark_dispatch()
        return "inert", {"output": "inert", "exit_code": 0}

    executor = inert_email_backend
    executor.side_effect = perform_inert_operation

    async def run(prompt, snapshot, calls_by_round, then_task_id=None):
        rounds = {"n": 0}

        async def provider(*args, **kwargs):
            tools = {schema["function"]["name"] for schema in kwargs.get("tools") or ()}
            assert "send_email" not in tools
            index = rounds["n"]
            rounds["n"] += 1
            if index < len(calls_by_round):
                calls = [{"id": f"c{index}-{i}", "name": name, "arguments": json.dumps(args)}
                         for i, (name, args) in enumerate(calls_by_round[index])]
                yield f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n'
            else:
                yield f'data: {json.dumps({"delta": "That is the result."})}\n\n'
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(llm_core, "stream_llm", provider)
        with disposable_database(tmp_path) as factory:
            monkeypatch.setattr(database, "SessionLocal", factory)
            with factory() as db:
                db.add(database.ModelEndpoint(id="ep", name="ep", owner="alice",
                                              base_url="http://ep/v1", is_enabled=True))
                db.add(database.Session(id="s", owner="alice", name="Scheduled", endpoint_url="http://ep/v1", model="m"))
                db.commit()
                if then_task_id:
                    db.add(database.ScheduledTask(
                        id=then_task_id, owner="alice", name="Next", status="active", task_type="llm", prompt="Go on"))
                db.commit()
                db.add(database.ScheduledTask(
                    id="task", owner="alice", name="Nightly", status="active", task_type="llm",
                    endpoint_url="http://ep/v1", model="m", session_id="s", prompt=prompt,
                    trigger_type="event", request_authority_json=snapshot, then_task_id=then_task_id))
                db.add(database.TaskRun(id="run", task_id="task", status="queued"))
                db.commit()
            scheduler = TaskScheduler(None)
            delivery = AsyncMock()
            notifications = []
            monkeypatch.setattr(scheduler, "_deliver_task_result", delivery)
            monkeypatch.setattr(scheduler, "add_notification", lambda *a, **k: notifications.append((a, k)))
            monkeypatch.setattr(scheduler, "_log_to_assistant", lambda *a: None)
            pending_before = set(tool_approval_store._pending)
            await scheduler._execute_task_locked("task", "run", gate_foreground=False)
            with factory() as db:
                row = db.get(database.TaskRun, "run")
                persisted = {"status": row.status, "error": row.error, "result": row.result}
            return persisted, executor, delivery, notifications, set(tool_approval_store._pending) - pending_before

    return run


def _snapshots(tmp_path):
    """The same refused request as a Gate 07 snapshot and as a freshly saved Gate 08 task."""
    legacy = _legacy_llm_snapshot(EMAIL_PROMPT, tmp_path, extra_tools=("send_email",), execution_allowed=True)
    assert json.loads(legacy)["authority"]["version"] == 5
    current = seal_task_authority(EMAIL_PROMPT, "llm", None, owner="alice")
    assert json.loads(current)["authority"]["version"] == 9
    return {"gate07-version5": legacy, "gate08-current": current}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["gate07-version5", "gate08-current"])
async def test_a_refused_operation_is_never_executed_and_the_reply_names_it(scheduled, tmp_path, origin):
    persisted, executor, delivery, notifications, new_cards = await scheduled(
        EMAIL_PROMPT, _snapshots(tmp_path)[origin], [[("send_email", SEND)]])
    assert executor.await_count == 0, "a refused send reached the executor"
    assert not new_cards, "an inherited scheduled task produced an approval card"
    assert persisted["status"] == "success" and persisted["error"] is None, persisted
    delivered = delivery.await_args.args[1]
    assert delivered == persisted["result"] and delivered.startswith("That is the result.")
    assert "One step was skipped" in delivered and "send email" in delivered
    assert "bob@example.invalid" not in delivered, "the line must not echo tool arguments"
    assert notifications and notifications[0][0][1] == "success"


@pytest.mark.asyncio
async def test_a_permitted_operation_still_succeeds(scheduled, tmp_path):
    prompt = "run uptime"
    snapshot = _legacy_llm_snapshot(prompt, tmp_path, extra_tools=(), execution_allowed=True)
    persisted, executor, delivery, _, new_cards = await scheduled(prompt, snapshot, [[("bash", {"command": "uptime"})]])
    assert executor.await_count == 1 and not new_cards
    assert persisted["status"] == "success" and persisted["error"] is None
    assert delivery.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_flag", [False, True])
async def test_a_run_that_uses_no_tool_still_succeeds(scheduled, monkeypatch, candidate_flag):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true" if candidate_flag else "false")
    prompt = "Summarize the news headlines"
    snapshot = seal_task_authority(prompt, "llm", None, owner="alice")
    persisted, executor, delivery, _, _ = await scheduled(prompt, snapshot, [])
    assert executor.await_count == 0
    assert persisted["status"] == "success" and delivery.await_count == 1


@pytest.mark.asyncio
async def test_a_refusal_in_an_unattended_run_is_never_silent_when_other_work_finished(scheduled, tmp_path):
    """Pins the contract: an unattended run has no approver, so a refused operation is never silent."""
    prompt = "run uptime"
    snapshot = _legacy_llm_snapshot(prompt, tmp_path, extra_tools=(), execution_allowed=True)
    persisted, executor, delivery, _, _ = await scheduled(
        prompt, snapshot, [[("send_email", SEND)], [("bash", {"command": "uptime"})]])
    assert executor.await_count == 1, "the permitted command should still have run"
    assert persisted["status"] == "success" and "send email" in delivery.await_args.args[1]


def _tool_output(**extra):
    return 'data: ' + json.dumps({"type": "tool_output", "tool": "send_email", "output": "x", **extra}) + '\n\n'


def _receipt(*stages):
    return {"transitions": [{"stage": stage} for stage in stages]}


def _read(*chunks):
    reader = OutcomeReader()
    for chunk in chunks:
        reader.feed(chunk)
    reader.feed('data: ' + json.dumps({"type": "completion_decision", "data": {"status": "unverified"}}) + '\n\n')
    return reader.finish()


def test_only_the_servers_authorization_denial_receipt_marks_a_refusal():
    refused = _read(_tool_output(blocked=True, action_receipt=_receipt("proposed", "authorization_denied", "outcome")))
    assert refused.scheduler_status == "error" and len(refused.refusals) == 1
    # Model text, a blocked flag without a denial receipt, and a performed operation do not count.
    forged_text = _read('data: {"delta": "authorization_denied: the exact operation is outside server request authority"}\n\n')
    assert forged_text.scheduler_status == "success" and not forged_text.refusals
    plain_block = _read(_tool_output(blocked=True))
    assert plain_block.scheduler_status == "success" and not plain_block.refusals
    performed = _read(_tool_output(exit_code=0, action_receipt=_receipt("proposed", "authorized", "outcome")))
    assert performed.scheduler_status == "success" and not performed.refusals
    assert refused.error is None and refused.scheduler_error and "send_email" not in refused.scheduler_error


@pytest.mark.asyncio
@pytest.mark.parametrize("calls, chained", [([], 1), ([[("send_email", SEND)]], 0)])
async def test_the_next_task_starts_only_when_no_step_was_skipped(scheduled, monkeypatch, calls, chained):
    from src.task_scheduler import TaskScheduler

    started = []
    monkeypatch.setattr(TaskScheduler, "_dispatch", lambda self, task_id, **k: started.append(task_id))
    prompt = "Summarize the news headlines"
    persisted, *_ = await scheduled(
        prompt, seal_task_authority(prompt, "llm", None, owner="alice"), calls, then_task_id="next")
    assert persisted["status"] == "success" and len(started) == chained
