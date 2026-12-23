"""Neutral inspection must never enter EffectLog's mutating recovery path."""
from dataclasses import replace
import hashlib
import json
import os

import pytest

from src.agent_runtime import effects as fx
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.durability.evidence import EffectEvidence, PRESENT
from src.agent_runtime.durability.contracts import EvidenceError as EvidenceInspectionError


def inspect_effect_log(root, *, directory):
    return EffectEvidence(directory).inspect(root)


def verify_effect_reference(ref, *, directory):
    return EffectEvidence(directory).validate(ref)

ROOT = "a" * 32
JOURNAL = "b" * 32


@pytest.fixture
def evidence(tmp_path):
    log = EffectLog(ROOT, directory=tmp_path)
    claim = log.claim(effect_id="effect1", run_id=JOURNAL, action_id=f"{JOURNAL}:action:1",
                      operation=fx.OperationRef("write_file", "", "0" * 64))
    log.outcome(effect_id=claim.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS,
                impact=fx.Impact.POSSIBLE, execution_id="dispatch1")
    return log


def test_exact_byte_record_prefix_and_identity(evidence):
    raw = evidence.path.read_bytes()
    inspected = inspect_effect_log(ROOT, directory=evidence.path.parent)
    assert inspected.complete_byte_boundary == len(raw)
    assert inspected.prefix_digest == hashlib.sha256(raw).hexdigest()
    assert all(r.sync_disposition == PRESENT for r in inspected.references)
    assert inspected.history == evidence.history()
    lines = raw.splitlines(keepends=True)
    start = 0
    for ref, line in zip(inspected.references, lines, strict=True):
        assert ref.record_digest == hashlib.sha256(line).hexdigest()
        assert ref.claim_journal_invocation_id == JOURNAL
        assert ref.effect_id == "effect1"
        assert ref.action_id == f"{JOURNAL}:action:1"
        assert raw[start:ref.complete_byte_boundary] == line
        assert ref.prefix_digest == hashlib.sha256(raw[:ref.complete_byte_boundary]).hexdigest()
        start = ref.complete_byte_boundary
    assert inspected.references[1].action_dispatch_id == "dispatch1"


def test_inspection_is_neutral_and_does_not_register_live(evidence, monkeypatch):
    path = evidence.path
    before = path.read_bytes(), path.stat().st_mtime_ns, tuple(path.parent.iterdir()), dict(EffectLog._LIVE)
    monkeypatch.setattr(EffectLog, "__init__", lambda *a, **k: pytest.fail("constructed live log"))
    monkeypatch.setattr(EffectLog, "recover_interrupted", lambda *a: pytest.fail("recovery attempted"))
    monkeypatch.setattr(os, "fsync", lambda *a: pytest.fail("inspection synced"))
    for _ in range(2):
        inspect_effect_log(ROOT, directory=path.parent)
    assert before == (path.read_bytes(), path.stat().st_mtime_ns, tuple(path.parent.iterdir()), dict(EffectLog._LIVE))


def test_volatile_success_does_not_enter_inspection(evidence, monkeypatch):
    log = EffectLog("c" * 32, directory=evidence.path.parent)
    made = log.claim(effect_id="unknown", action_id="action1", operation=fx.OperationRef("bash", "", "0" * 64))
    monkeypatch.setattr(log, "_write", lambda *args: (_ for _ in ()).throw(OSError("full")))
    log.outcome(effect_id=made.effect_id, execution=fx.ExecutionOutcome.REPORTED_SUCCESS, impact=fx.Impact.POSSIBLE)
    assert log.history().outcomes
    inspected = inspect_effect_log(log.run_id, directory=log.path.parent)
    assert inspected.history.outcomes == ()
    assert fx.assess(made, inspected.history).execution is fx.ExecutionOutcome.ATTEMPTED


@pytest.mark.parametrize("suffix", [b'{"v":1', b'not json\n', b'\n', b'{"v":2,"type":"claim","record":{}}\n',
    b'{"v":true,"type":"claim","record":{}}\n', b'{"v":1,"v":1,"type":"claim","record":{}}\n',
    b'{"v":1,"type":"claim","record":{"external":NaN}}\n', b'\xff\n'])
def test_invalid_tail_fails_whole_inspection_without_changing_bytes(evidence, suffix):
    with evidence.path.open("ab") as stream:
        stream.write(suffix)
    raw = evidence.path.read_bytes()
    for _ in range(2):
        with pytest.raises(EvidenceInspectionError):
            inspect_effect_log(ROOT, directory=evidence.path.parent)
        assert evidence.path.read_bytes() == raw


def test_duplicate_record_position_is_rejected(evidence):
    with evidence.path.open("ab") as stream:
        stream.write(evidence.path.read_bytes().splitlines(keepends=True)[0])
    with pytest.raises(EvidenceInspectionError):
        inspect_effect_log(ROOT, directory=evidence.path.parent)


def test_historical_prefix_cannot_hide_current_corrupt_tail(evidence):
    old = inspect_effect_log(ROOT, directory=evidence.path.parent)
    with evidence.path.open("ab") as stream:
        stream.write(b"torn")
    with pytest.raises(EvidenceInspectionError):
        verify_effect_reference(old.references[0], directory=evidence.path.parent)
    with pytest.raises(EvidenceInspectionError, match="torn"):
        inspect_effect_log(ROOT, directory=evidence.path.parent)


@pytest.mark.parametrize("change", ["truncate", "replace", "missing", "wrong_root", "identity"])
def test_saved_reference_cannot_hide_changed_evidence(evidence, change):
    ref = inspect_effect_log(ROOT, directory=evidence.path.parent).references[0]
    if change == "truncate":
        evidence.path.write_bytes(evidence.path.read_bytes()[:-1])
    elif change == "replace":
        evidence.path.write_bytes(evidence.path.read_bytes().replace(b"write_file", b"read__file"))
    elif change == "missing":
        evidence.path.unlink()
    elif change == "wrong_root":
        ref = replace(ref, root_effect_log_id="c" * 32)
    else:
        ref = replace(ref, claim_journal_invocation_id="d" * 32)
    with pytest.raises(EvidenceInspectionError):
        verify_effect_reference(ref, directory=evidence.path.parent)


@pytest.mark.parametrize("alias", ["symlink", "hardlink", "directory"])
def test_alias_and_nonregular_target_refused(evidence, tmp_path, alias):
    target = tmp_path / ("c" * 32 + ".jsonl")
    if alias == "symlink":
        target.symlink_to(evidence.path)
    elif alias == "hardlink":
        os.link(evidence.path, target)
    else:
        target.mkdir()
    with pytest.raises(EvidenceInspectionError):
        inspect_effect_log("c" * 32, directory=tmp_path)


def test_observation_correlation_is_not_invented(evidence):
    from src.agent_runtime.resources import OwnedResource
    resource = fx.resource_ref(OwnedResource("task", "owner", "session", "tasks", "resource"), "observed")
    evidence.observe(observation_id="observation1", resource=resource,
                     mechanism=fx.ObservationMechanism.EXECUTION_RECEIPT,
                     coverage=fx.Coverage.COMPLETE, source_action_id="read_action",
                     source_execution_id="read_dispatch")
    ref = inspect_effect_log(ROOT, directory=evidence.path.parent).references[-1]
    assert ref.record_kind == "observation"
    assert (ref.claim_journal_invocation_id, ref.effect_id, ref.action_id) == (None, None, None)
    assert ref.source_action_id == "read_action" and ref.action_dispatch_id == "read_dispatch"
