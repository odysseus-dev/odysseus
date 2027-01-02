"""Operation settlement consumes the dispatcher's facts and matching journal entry."""

import asyncio
import json

import pytest

from src.agent_runtime.journal import (
    ActionJournal, bind_journal, dispatched, execute_action, record_action, record_dispatch_result,
)
from src.agent_runtime.outcome import OutcomeReader
from src.tool_types import ToolBlock


@pytest.mark.parametrize("continued", [False, True])
@pytest.mark.parametrize(
    ("entered", "classification", "result", "success", "blocked", "pending", "process_code"),
    [
        (True, (True, None), {"doc_id": "draft"}, True, False, False, None),
        (True, (True, None), {"exit_code": 0}, True, False, False, None),
        (True, (True, 0), {"exit_code": 0}, True, False, False, 0),
        (True, (True, 3), {"exit_code": 3}, False, False, False, 3),
        (True, (False, None), {"error": "failed"}, False, False, False, None),
        (True, None, {"output": "claimed success"}, False, False, False, None),
        (True, None, {"failure_kind": "resource_denied"}, False, True, False, None),
        (False, None, {"blocked": True, "exit_code": 1}, False, True, False, None),
        (False, None, {"approval_required": True, "blocked": True},
         False, False, True, None),
        (False, None, {"exit_code": 0}, False, False, False, None),
    ],
)
async def test_receipt_separates_operation_and_process_result(
    continued, entered, classification, result, success, blocked, pending, process_code,
):
    async def backend():
        return result

    @record_action
    async def dispatcher(block):
        output = await dispatched(backend()) if entered else result
        if classification is not None:
            succeeded, code = classification
            record_dispatch_result(succeeded=succeeded, subprocess_exit_code=code)
        return "fixture", output

    journal = ActionJournal()
    block = ToolBlock("create_document", "Draft")
    with bind_journal(journal):
        if continued:
            action = journal.propose(block, call_id="approval-continuation")
            await execute_action(dispatcher, action, block)
        else:
            await dispatcher(block)

    (receipt,) = journal.actions
    (evidence,) = journal.evidence_events()
    assert receipt.execution_attempted is evidence["execution_attempted"] is entered
    assert receipt.operation_succeeded is evidence["operation_success"] is success
    assert receipt.outcome["subprocess_exit_code"] == evidence["subprocess_exit_code"] == process_code
    assert receipt.outcome["blocked"] is blocked
    assert receipt.outcome["approval_pending"] is pending
    assert receipt.outcome["failed"] is (entered and not success and not pending)
    assert receipt.outcome["durable_effect_verified"] is False
    assert receipt.outcome["exit_code"] == result.get("exit_code")


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_entered_interruption_preserves_attempt(failure):
    async def backend():
        raise failure

    @record_action
    async def dispatcher(block):
        return await dispatched(backend())

    journal = ActionJournal()
    with bind_journal(journal), pytest.raises(failure):
        await dispatcher(ToolBlock("fixture", "{}"))
    (action,) = journal.actions
    assert action.execution_attempted
    assert not action.operation_succeeded
    assert action.outcome["subprocess_exit_code"] is None
    assert not action.outcome["durable_effect_verified"]


async def test_classification_requires_actual_dispatch_and_is_single_use():
    @record_action
    async def dispatcher(block):
        assert journal.actions[0].dispatch_classified is False
        with pytest.raises(RuntimeError, match="single entered"):
            record_dispatch_result(succeeded=True)

        async def backend():
            return {"output": "settled"}

        result = await dispatched(backend())
        with pytest.raises(TypeError, match="Invalid dispatch"):
            record_dispatch_result(succeeded=True, subprocess_exit_code=False)
        record_dispatch_result(succeeded=False, subprocess_exit_code=7)
        assert journal.actions[0].dispatch_classified is True
        with pytest.raises(RuntimeError, match="single entered"):
            record_dispatch_result(succeeded=True)
        assert journal.actions[0].dispatch_classified is True
        return "fixture", result

    journal = ActionJournal()
    with bind_journal(journal):
        await dispatcher(ToolBlock("fixture", "{}"))
    assert journal.actions[0].outcome["subprocess_exit_code"] == 7
    assert journal.actions[0].outcome["success"] is False


@pytest.mark.parametrize("inline_receipt", [False, True])
def test_terminal_denial_receipt_is_named_in_the_scheduled_reply(inline_receipt):
    reader = OutcomeReader()
    receipt = {
        "action_id": "fixture-action", "tool": "fixture",
        "transitions": [{"stage": "authorization_denied"}],
    }

    def feed(event):
        reader.feed(f"data: {json.dumps(event)}\n\n")

    feed({"type": "tool_output", "tool": "fixture", "blocked": True})
    assert reader.outcome.refusals == []
    if inline_receipt:
        feed({"type": "tool_output", "tool": "fixture", "action_receipt": receipt})
    feed({"type": "metrics", "data": {"action_receipts": [receipt]}})
    feed({"type": "completion_decision", "data": {"status": "satisfied"}})
    feed({"delta": "Handled the rest of the task."})
    outcome = reader.finish()
    assert outcome.status == "completed"
    assert len(outcome.refusals) == 1
    assert outcome.scheduler_status == "success" and outcome.scheduler_error is None
    assert outcome.skipped_steps == "One step was skipped because this task is not allowed to do it: fixture."
    outcome.answer = ""
    assert outcome.scheduler_status == "error" and not outcome.skipped_steps
    assert "refused by server authority" in outcome.scheduler_error
