from __future__ import annotations

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "first,second",
    [
        ("src.agent_evidence", "backend.agent.evidence"),
        ("backend.agent.evidence", "src.agent_evidence"),
    ],
)
def test_legacy_and_canonical_imports_share_module_in_fresh_process(first, second):
    code = f'''\
import importlib
import pickle
import sys

first = importlib.import_module({first!r})
second = importlib.import_module({second!r})
legacy = importlib.import_module("src.agent_evidence")
canonical = importlib.import_module("backend.agent.evidence")
assert legacy is canonical
assert first is second is canonical
assert sys.modules["src.agent_evidence"] is canonical
assert sys.modules["backend.agent.evidence"] is canonical
assert sys.modules["src"].agent_evidence is canonical
assert sys.modules["backend.agent"].evidence is canonical
assert legacy.EvidenceLedger is canonical.EvidenceLedger
assert legacy.CompletionRequirements is canonical.CompletionRequirements

marker = object()
legacy._compatibility_marker = marker
assert canonical._compatibility_marker is marker
del canonical._compatibility_marker

requirements = legacy.CompletionRequirements(required_artifacts=("result.txt",))
assert requirements.to_dict()["required_artifacts"] == ["result.txt"]
ledger = legacy.EvidenceLedger(requirements)
assert ledger.requirements is requirements
assert pickle.loads(pickle.dumps(requirements)) == requirements

# Pickles written before relocation refer to the legacy module path.
requirements_type = legacy.CompletionRequirements
requirements_type.__module__ = "src.agent_evidence"
try:
    legacy_pickle = pickle.dumps(requirements)
finally:
    requirements_type.__module__ = "backend.agent.evidence"
assert pickle.loads(legacy_pickle) == requirements
assert "src.llm_core" not in sys.modules
assert "core.database" not in sys.modules
'''
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHON_DOTENV_DISABLED"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_legacy_evidence_import_preserves_existing_json_contract():
    from src.agent_evidence import CompletionRequirements, EvidenceEvent, EvidenceKind

    requirements = CompletionRequirements(required_artifacts=("result.txt",))
    assert requirements.to_dict()["required_artifacts"] == ["result.txt"]

    event = EvidenceEvent(
        event_id="event-1",
        kind=EvidenceKind.TOOL_RESULT,
        success=True,
        authoritative=True,
        tool="read_file",
        detail="read complete",
    )
    assert event.to_dict() == {
        "event_id": "event-1",
        "kind": "tool_result",
        "success": True,
        "authoritative": True,
        "round": None,
        "tool": "read_file",
        "artifact_path": "",
        "exit_code": None,
        "command_sha256": "",
        "output_sha256": "",
        "detail": "read complete",
        "action_id": "",
        "execution_id": "",
        "artifact_id": "",
        "verification_id": "",
    }
