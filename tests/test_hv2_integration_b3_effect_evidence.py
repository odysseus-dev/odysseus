"""Cross-lane check with actual objects: B3 dispatch through Gate08 leaves JSONL
that the integrated A evidence reader accepts and binds to the same journal/action.

No adapter is involved. This pins the one A/B interface that already exists
(contract row "Existing JSONL settlement"): JSONL v1 stays the effect truth and A
references point into those exact bytes.
"""
from contextlib import contextmanager

import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, run, script, write_request


@contextmanager
def _journals(monkeypatch):
    import src.agent_runtime.completion as completion
    created, original = [], completion.ActionJournal

    def journal(*args, **kwargs):
        created.append(original(*args, **kwargs))
        return created[-1]
    monkeypatch.setattr(completion, 'ActionJournal', journal)
    yield created


@pytest.mark.parametrize('entry', ['main', 'wrapped'])
async def test_candidate_write_effect_is_readable_by_durable_evidence(
        monkeypatch, security_admin, entry):  # noqa: F811
    from src.agent_runtime.canonical_selection import candidate_enrollment
    from src.agent_runtime.durability.evidence import EffectEvidence
    monkeypatch.setenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', 'true')
    target = security_admin / 'result.txt'
    script(monkeypatch, [frames(call('write-1', 'write_file', {'path': str(target), 'content': 'bytes'})),
                         frames(answer='I created result.txt.')])
    with _journals(monkeypatch) as journals, candidate_enrollment():
        await run(write_request(security_admin, entry), entry)
    assert target.read_text() == 'bytes'
    assert len(journals) == 1
    journal = journals[0]
    log = journal.effects
    assert log.run_id == journal.run_id and log.path is not None
    before = log.path.read_bytes()

    evidence = EffectEvidence(log.path.parent)
    view = evidence.inspect(log.run_id)
    assert log.path.read_bytes() == before  # neutral inspection never repairs or appends
    claims = [r for r in view.references if r.record_kind == 'claim']
    outcomes = [r for r in view.references if r.record_kind == 'outcome']
    assert len(claims) == 1 and len(outcomes) == 1
    (action,) = journal.actions
    for reference in (claims[0], outcomes[0]):
        assert reference.root_effect_log_id == journal.run_id
        assert reference.claim_journal_invocation_id == journal.run_id
        assert reference.action_id == action.action_id
        assert reference.effect_id == claims[0].effect_id
        evidence.validate(reference)
    assert view.complete_byte_boundary == len(before)
