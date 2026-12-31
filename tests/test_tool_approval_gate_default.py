"""Pin the production default of the post-external-context approval gate.

Every other gate test sets ``TOOL_APPROVAL_GATE_ENABLED`` explicitly, so none of
them notices if the default flips. The environment is read once at import, so
each case imports the module in a fresh interpreter with a controlled
environment. ``ODYSSEUS_TOOL_APPROVAL_GATE`` is retired: it used to switch the
gate off for every chat, which autonomy now replaces with per-chat, scoped,
expiring Auto and YOLO grants.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

_PROBE = """
import json
from src.tool_capabilities import TOOL_APPROVAL_GATE_ENABLED, TOOL_APPROVAL_GATE_ENV_RETIRED, ToolRunSecurityContext
context = ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["read_email"])
print(json.dumps({
    "enabled": TOOL_APPROVAL_GATE_ENABLED,
    "retired": TOOL_APPROVAL_GATE_ENV_RETIRED,
    "allowed": {tool: context.decision_for(tool, "{}").allowed
                for tool in ("bash", "send_email", "delete_email", "read_file")},
}))
"""


def _probe(gate_value):
    env = {key: value for key, value in os.environ.items() if key != "ODYSSEUS_TOOL_APPROVAL_GATE"}
    if gate_value is not None:
        env["ODYSSEUS_TOOL_APPROVAL_GATE"] = gate_value
    out = subprocess.run(
        [sys.executable, "-c", _PROBE], cwd=REPO, env=env,
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_gate_ships_off_until_the_setting_enables_it():
    result = _probe(None)
    assert result["enabled"] is True and result["retired"] is False
    assert result["allowed"] == {
        "bash": False, "send_email": False, "delete_email": False, "read_file": True,
    }


@pytest.mark.parametrize("value, flagged", [
    ("0", True), ("false", True), ("no", True), ("off", True), (" OFF ", True), ("1", False),
])
def test_the_retired_variable_never_turns_the_gate_off(value, flagged):
    result = _probe(value)
    # A value that used to disable the gate is reported to admins as retired.
    assert result["enabled"] is True and result["retired"] is flagged
    assert result["allowed"] == {
        "bash": False, "send_email": False, "delete_email": False, "read_file": True,
    }
