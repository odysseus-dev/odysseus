// Agent settings panel.
// Extracted verbatim from static/js/settings.js. Behaviour is unchanged: the
// functions moved, their bodies did not. settings.js imports them and calls
// them from the same places, so load order and init sequence are untouched.

import { byId as el } from './dom.js';
import { postSettings as _postSettings } from './api.js';
import { showWorkspaceSharing } from '../workspace.js?v=20261231frontcheck';

export async function initAgentSettings() {
  var toolsInput = el('set-agentMaxTools');
  var roundsInput = el('set-agentMaxRounds');
  var supInput = el('set-agentSupervisorLadder');
  var approvalModeInput = el('set-toolApprovalMode');
  var externalGateInput = el('set-externalContextGate');
  var followupInput = el('set-followupSuggestions');
  var fullAccessInput = el('set-previewFullAccess');
  var unsandboxedInput = el('set-unsandboxedCommands');
  var msg = el('set-agentMsg');
  if (!toolsInput) return;

  var folderAccess = el('set-folderAccess');
  if (folderAccess) showWorkspaceSharing(folderAccess).then(function () { el('set-folderAccessRow').hidden = folderAccess.hidden; });

  try {
    var res = await fetch('/api/auth/settings', { credentials: 'same-origin' });
    var settings = await res.json();
    if (settings.agent_max_tool_calls) toolsInput.value = settings.agent_max_tool_calls;
    if (roundsInput && settings.agent_max_rounds) roundsInput.value = settings.agent_max_rounds;
    if (supInput) supInput.checked = !!settings.agent_supervisor_ladder;
    if (approvalModeInput) {
      approvalModeInput.value =
        settings.tool_approval_mode === 'off' ? 'off' : 'ask';
    }
    if (externalGateInput) {
      externalGateInput.checked = settings.external_untrusted_context_gate === true;
    }
    if (followupInput) {
      followupInput.checked = settings.followup_suggestions !== false;
    }
    if (fullAccessInput) {
      fullAccessInput.checked = settings.preview_full_access === true;
    }
    if (unsandboxedInput) {
      unsandboxedInput.checked = settings.agent_unsandboxed_commands !== false;
      el('set-unsandboxedRow').style.display = settings.agent_sandbox_available === false ? '' : 'none';
    }
    var approvalEnvNote = el('set-toolApprovalEnvNote');
    if (approvalEnvNote) {
      if (settings.tool_approval_gate_env_disabled) {
        approvalEnvNote.textContent =
          'Forced by deployment: ODYSSEUS_TOOL_APPROVAL_GATE is set to a falsy value on this server, so the approval gate is off for every run regardless of this setting.';
        approvalEnvNote.style.display = 'block';
      } else {
        approvalEnvNote.textContent = '';
        approvalEnvNote.style.display = 'none';
      }
    }
  } catch (e) {}

  // Clamp + coerce a raw input to an int in [lo, hi]; falls back to `dflt`
  // when blank/non-numeric. Mirrors the server-side validation.
  function clampInt(raw, lo, hi, dflt) {
    var n = parseInt(raw, 10);
    if (isNaN(n)) return dflt;
    return Math.max(lo, Math.min(n, hi));
  }

  async function save() {
    var tools = clampInt(toolsInput.value, 0, 1000, 0);
    var rounds = roundsInput ? clampInt(roundsInput.value, 1, 200, 20) : null;
    toolsInput.value = tools;                       // reflect the clamped value
    if (roundsInput) roundsInput.value = rounds;
    var payload = { agent_max_tool_calls: tools };
    if (rounds != null) payload.agent_max_rounds = rounds;
    if (supInput) payload.agent_supervisor_ladder = !!supInput.checked;
    if (approvalModeInput) {
      payload.tool_approval_mode =
        approvalModeInput.value === 'off' ? 'off' : 'ask';
    }
    if (externalGateInput) {
      payload.external_untrusted_context_gate = !!externalGateInput.checked;
    }
    if (followupInput) {
      payload.followup_suggestions = !!followupInput.checked;
    }
    if (fullAccessInput) {
      payload.preview_full_access = !!fullAccessInput.checked;
    }
    if (unsandboxedInput && el('set-unsandboxedRow').style.display !== 'none') {
      payload.agent_unsandboxed_commands = !!unsandboxedInput.checked;
    }
    try {
      await _postSettings(payload);
      msg.textContent = (tools > 0 ? 'Limit: ' + tools + ' tool calls' : 'Unlimited tool calls') +
        (rounds != null ? ' · ' + rounds + ' steps/message' : '') +
        (supInput && supInput.checked ? ' · supervisor on' : '') +
    (followupInput && !followupInput.checked ? ' · suggestions off' : '') +
    (fullAccessInput && fullAccessInput.checked ? ' · full access' : '');
      msg.style.color = 'var(--fg)';
    } catch (e) { msg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save'; msg.style.color = 'var(--red)'; }
  }

  toolsInput.addEventListener('change', save);
  if (roundsInput) roundsInput.addEventListener('change', save);
  if (supInput) supInput.addEventListener('change', save);
  if (approvalModeInput) approvalModeInput.addEventListener('change', save);
  if (followupInput) followupInput.addEventListener('change', save);
  if (fullAccessInput) fullAccessInput.addEventListener('change', save);
  if (unsandboxedInput) unsandboxedInput.addEventListener('change', save);
  var cur = parseInt(toolsInput.value, 10) || 0;
  var curR = roundsInput ? (parseInt(roundsInput.value, 10) || 20) : null;
  msg.textContent = (cur > 0 ? 'Limit: ' + cur + ' tool calls' : 'Unlimited tool calls') +
    (curR != null ? ' · ' + curR + ' steps/message' : '') +
    (supInput && supInput.checked ? ' · supervisor on' : '') +
    (followupInput && !followupInput.checked ? ' · suggestions off' : '') +
    (fullAccessInput && fullAccessInput.checked ? ' · full access' : '');

}
