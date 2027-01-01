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
import src.settings as settings_mod
import src.tool_security as tool_security
from src.agent_runtime.authority import bind_request_authority, create_request_authority
from src.tool_capabilities import TOOL_APPROVAL_GATE_ENABLED, TOOL_APPROVAL_GATE_ENV_RETIRED, ToolRunSecurityContext
setting_mode = %r
if setting_mode is not None:
    settings_mod.get_setting = lambda key, default=None: setting_mode if key == "external_untrusted_context_gate" else default
tool_security.owner_is_admin_or_single_user = lambda owner: True
context = ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["read_email"])
unbound_decisions = {tool: context.decision_for(tool, "{}") for tool in ("bash", "send_email", "delete_email", "read_file")}
token_context = ToolRunSecurityContext(delegated_credential=True, external_untrusted_context_seen=True, external_sources=["read_email"])
token_decisions = {tool: token_context.decision_for(tool, "{}") for tool in ("bash", "send_email", "web_fetch", "manage_notes")}
live_authority = create_request_authority("hello", owner="admin", session_id="s", live_owner_chat=True)
with bind_request_authority(live_authority):
    decisions = {tool: context.decision_for(tool, "{}") for tool in ("bash", "send_email", "delete_email", "read_file")}
print(json.dumps({
    "enabled": TOOL_APPROVAL_GATE_ENABLED,
    "retired": TOOL_APPROVAL_GATE_ENV_RETIRED,
    "allowed": {tool: d.allowed for tool, d in decisions.items()},
    "reasons": {tool: d.reason for tool, d in decisions.items()},
    "unbound_allowed": {tool: d.allowed for tool, d in unbound_decisions.items()},
    "token_allowed": {tool: d.allowed for tool, d in token_decisions.items()},
}))
"""


def _probe(gate_value, *, setting_enabled=None):
    env = {key: value for key, value in os.environ.items() if key != "ODYSSEUS_TOOL_APPROVAL_GATE"}
    if gate_value is not None:
        env["ODYSSEUS_TOOL_APPROVAL_GATE"] = gate_value
    out = subprocess.run(
        [sys.executable, "-c", _PROBE % (setting_enabled,)], cwd=REPO, env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, (
        f"approval gate probe exited with {out.returncode}\n"
        f"stdout:\n{out.stdout}\n"
        f"stderr:\n{out.stderr}"
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_gate_ships_off_for_live_owner_chat_and_stays_on_outside_live_chat():
    default_result = _probe(None, setting_enabled=None)
    assert default_result["enabled"] is True and default_result["retired"] is False
    # Commands ask after outside text with the guard off too, and the reason does not blame the guard.
    assert default_result["allowed"] == {
        "bash": False, "send_email": True, "delete_email": True, "read_file": True,
    }
    assert "#settings-tools--agent-limits" not in default_result["reasons"]["bash"]
    assert default_result["unbound_allowed"] == {
        "bash": False, "send_email": False, "delete_email": False, "read_file": True,
    }
    assert default_result["token_allowed"] == {
        "bash": False, "send_email": False, "web_fetch": False, "manage_notes": False,
    }

    enabled_result = _probe(None, setting_enabled=True)
    assert enabled_result["enabled"] is True and enabled_result["retired"] is False
    assert enabled_result["allowed"] == {
        "bash": False, "send_email": False, "delete_email": False, "read_file": True,
    }
    assert "#settings-tools--agent-limits" in enabled_result["reasons"]["bash"]


@pytest.mark.parametrize("value, flagged", [
    ("0", True), ("false", True), ("no", True), ("off", True), (" OFF ", True), ("1", False),
])
def test_the_retired_variable_never_turns_the_gate_off(value, flagged):
    result = _probe(value, setting_enabled=True)
    # A value that used to disable the gate is reported to admins as retired.
    assert result["enabled"] is True and result["retired"] is flagged
    assert result["allowed"] == {
        "bash": False, "send_email": False, "delete_email": False, "read_file": True,
    }
