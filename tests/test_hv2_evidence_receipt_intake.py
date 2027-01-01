"""Application receipts can attest results without a subprocess return code."""
import pytest

from backend.agent.evidence import EvidenceKind, EvidenceLedger
from src.agent_runtime.journal import (
    ActionJournal, bind_journal, execute_action, mark_dispatch, record_action, record_dispatch_result,
)
from src.tool_types import ToolBlock


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeded, raw_status", [(True, None), (False, 0), (False, None)])
async def test_application_receipt_controls_ledger_authority(succeeded, raw_status):
    journal = ActionJournal()
    block = ToolBlock("read_file", '{"path":"test.txt"}')
    action = journal.propose(block)

    @record_action
    async def dispatch(block):
        mark_dispatch()
        record_dispatch_result(succeeded=succeeded)
        result = {"output": "synthetic read"}
        if raw_status is not None:
            result["exit_code"] = raw_status
        return "read", result

    with bind_journal(journal):
        await execute_action(dispatch, action, block)
    ledger = EvidenceLedger.from_tool_events(journal.evidence_events())
    entry = ledger.events[0]
    assert entry.kind is EvidenceKind.TOOL_RESULT
    assert entry.authoritative is True
    assert entry.success is succeeded
    assert entry.exit_code == raw_status
    assert action.outcome["subprocess_exit_code"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("process_exit", [None, 0, 3])
async def test_native_verifier_requires_the_attested_exit_even_if_raw_status_is_zero(process_exit):
    from backend.agent.evidence import CompletionRequirements

    journal = ActionJournal()
    block = ToolBlock("bash", "pytest")
    action = journal.propose(block)

    @record_action
    async def dispatch(block):
        mark_dispatch()
        record_dispatch_result(succeeded=True, subprocess_exit_code=process_exit)
        return "process", {"output": "synthetic output", "exit_code": 0}

    with bind_journal(journal):
        await execute_action(dispatch, action, block)
    ledger = EvidenceLedger.from_tool_events(
        journal.evidence_events(), CompletionRequirements(required_commands=("pytest",)),
    )
    verifier = next(entry for entry in ledger.events if entry.kind is EvidenceKind.VERIFIER_RESULT)
    assert verifier.authoritative is (process_exit is not None)
    assert verifier.exit_code == process_exit
    assert verifier.success is (process_exit == 0)
    assert ledger.evaluate().can_complete is (process_exit == 0)
