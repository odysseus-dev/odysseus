"""Regression tests for Agent settings per-field saves and failed-load safety."""

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_HAS_NODE = shutil.which("node") is not None


def _run_agent_settings_node(scenario_js: str) -> dict:
    if not _HAS_NODE:
        pytest.skip("node binary not on PATH")
    agent_src = (_REPO / "static/js/settings/agent.js").read_text(encoding="utf-8")
    # Strip module imports and bind lightweight stubs so we execute the real agent.js body.
    stripped = "\n".join(
        line for line in agent_src.splitlines() if not line.startswith("import ")
    )
    script = textwrap.dedent(
        f"""
        const elements = {{}};
        function makeEl(id, extra = {{}}) {{
          const listeners = {{}};
          const node = {{
            id,
            value: '',
            checked: false,
            textContent: '',
            hidden: false,
            style: {{ display: '' }},
            addEventListener(ev, fn) {{ (listeners[ev] ||= []).push(fn); }},
            trigger(ev) {{ for (const fn of (listeners[ev] || [])) fn(); }},
            ...extra,
          }};
          elements[id] = node;
          return node;
        }}
        const el = (id) => elements[id] || null;
        const posted = [];
        const _postSettings = async (payload) => {{ posted.push(payload); return {{ ok: true }}; }};
        const showWorkspaceSharing = async () => {{}};

        makeEl('set-agentMaxTools', {{ value: '0' }});
        makeEl('set-agentMaxRounds', {{ value: '20' }});
        makeEl('set-externalContextGate', {{ checked: false }});
        makeEl('set-followupSuggestions', {{ checked: true }});
        makeEl('set-previewFullAccess', {{ checked: false }});
        makeEl('set-unsandboxedCommands', {{ checked: true }});
        makeEl('set-unsandboxedRow', {{ style: {{ display: 'none' }} }});
        makeEl('set-agentMsg');

        {stripped.replace("export async function initAgentSettings", "async function initAgentSettings")}

        {scenario_js}
        """
    )
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return json.loads(res.stdout)


def test_failed_settings_load_never_overwrites_saved_safeguards():
    out = _run_agent_settings_node(
        """
        globalThis.fetch = async () => ({
          ok: false,
          status: 500,
          json: async () => ({ detail: 'boom' }),
        });
        await initAgentSettings();
        elements['set-agentMaxTools'].value = '25';
        elements['set-agentMaxTools'].trigger('change');
        elements['set-externalContextGate'].checked = false;
        elements['set-externalContextGate'].trigger('change');
        await new Promise(r => setTimeout(r, 10));
        process.stdout.write(JSON.stringify({ posted, msg: elements['set-agentMsg'].textContent }));
        """
    )
    assert out["posted"] == []
    assert "Could not load" in out["msg"]


def test_changing_tool_limit_sends_only_changed_field_and_preserves_safeguards():
    out = _run_agent_settings_node(
        """
        globalThis.fetch = async () => ({
          ok: true,
          status: 200,
          json: async () => ({
            agent_max_tool_calls: 0,
            agent_max_rounds: 20,
            external_untrusted_context_gate: true,
            followup_suggestions: true,
            preview_full_access: true,
            agent_sandbox_available: true,
          }),
        });
        await initAgentSettings();
        elements['set-agentMaxTools'].value = '25';
        elements['set-agentMaxTools'].trigger('change');
        elements['set-externalContextGate'].checked = false;
        elements['set-externalContextGate'].trigger('change');
        await new Promise(r => setTimeout(r, 10));
        process.stdout.write(JSON.stringify({
          posted,
          gateAfterLoad: elements['set-externalContextGate'].checked,
          fullAccessAfterLoad: elements['set-previewFullAccess'].checked,
        }));
        """
    )
    assert out["posted"] == [
        {"agent_max_tool_calls": 25},
        {"external_untrusted_context_gate": False},
    ]
    assert out["fullAccessAfterLoad"] is True


def test_unsandboxed_commands_switch_shows_on_only_when_saved_on():
    out = _run_agent_settings_node(
        """
        const shown = [];
        for (const saved of [{}, { agent_unsandboxed_commands: false }, { agent_unsandboxed_commands: true }]) {
          globalThis.fetch = async () => ({
            ok: true, status: 200, json: async () => ({ agent_sandbox_available: false, ...saved }),
          });
          await initAgentSettings();
          shown.push(elements['set-unsandboxedCommands'].checked);
        }
        process.stdout.write(JSON.stringify({ shown, row: elements['set-unsandboxedRow'].style.display }));
        """
    )
    assert out == {"shown": [False, False, True], "row": ""}


def test_unsandboxed_commands_copy_matches_off_by_default():
    html = (_REPO / "static/index.html").read_text(encoding="utf-8")
    idx = html.index('id="set-unsandboxedCommands"')
    assert "Off by default" in html[max(0, idx - 500):idx]


def test_full_access_copy_matches_on_by_default():
    html = (_REPO / "static/index.html").read_text(encoding="utf-8")
    idx = html.index('id="set-previewFullAccess"')
    snippet = html[max(0, idx - 500):idx]
    assert "On by default" in snippet
    assert "Off by default" not in snippet


def test_integrations_gallery_unlocks_when_auth_off_and_escapes_notice():
    src = (_REPO / "static/js/settings/integrations/unified.js").read_text(encoding="utf-8")
    assert "window._canManageSettings === true || !!window._isAdmin" in src
    assert "const admin = _canManageIntegrations();" in src
    assert "if (!_canManageIntegrations()) return;" in src
    assert "${esc(integrationNotice)}" in src
    assert "${integrationNotice}" not in src
