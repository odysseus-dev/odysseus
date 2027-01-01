// Agent settings panel.
// Extracted verbatim from static/js/settings.js. Behaviour is unchanged: the
// functions moved, their bodies did not. settings.js imports them and calls
// them from the same places, so load order and init sequence are untouched.

import { byId as el } from './dom.js';
import { postSettings as _postSettings } from './api.js';
import { showWorkspaceSharing } from '../workspace.js?v=20261231release104';

export async function initAgentSettings() {
  var toolsInput = el('set-agentMaxTools');
  var roundsInput = el('set-agentMaxRounds');
  var externalGateInput = el('set-externalContextGate');
  var followupInput = el('set-followupSuggestions');
  var fullAccessInput = el('set-previewFullAccess');
  var unsandboxedInput = el('set-unsandboxedCommands');
  var msg = el('set-agentMsg');
  if (!toolsInput) return;

  var folderAccess = el('set-folderAccess');
  if (folderAccess) showWorkspaceSharing(folderAccess).then(function () { el('set-folderAccessRow').hidden = folderAccess.hidden; });

  var loaded = false;
  try {
    var res = await fetch('/api/auth/settings', { credentials: 'same-origin' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    var settings = await res.json();
    if (!settings || typeof settings !== 'object') throw new Error('Invalid settings payload');
    if (settings.agent_max_tool_calls) toolsInput.value = settings.agent_max_tool_calls;
    if (roundsInput && settings.agent_max_rounds) roundsInput.value = settings.agent_max_rounds;
    if (externalGateInput) {
      externalGateInput.checked = settings.external_untrusted_context_gate === true;
    }
    if (followupInput) {
      followupInput.checked = settings.followup_suggestions !== false;
    }
    if (fullAccessInput) {
      fullAccessInput.checked = settings.preview_full_access !== false;
    }
    if (unsandboxedInput) {
      unsandboxedInput.checked = settings.agent_unsandboxed_commands === true;
      var unsandboxedRow = el('set-unsandboxedRow');
      if (unsandboxedRow) unsandboxedRow.style.display = settings.agent_sandbox_available === false ? '' : 'none';
    }
    var approvalEnvNote = el('set-toolApprovalEnvNote');
    if (approvalEnvNote) {
      if (settings.tool_approval_gate_env_retired) {
        approvalEnvNote.textContent =
          'ODYSSEUS_TOOL_APPROVAL_GATE is set on this server but is retired: it no longer turns the approval gate off. Use a chat\'s Auto or YOLO policy instead.';
        approvalEnvNote.style.display = 'block';
      } else if (settings.tool_approval_mode_off_retired) {
        approvalEnvNote.textContent =
          'Tool approval was set to Off on this server. That setting is retired: approval cards are back for every chat. Use a chat\'s Auto or YOLO policy instead.';
        approvalEnvNote.style.display = 'block';
      } else {
        approvalEnvNote.textContent = '';
        approvalEnvNote.style.display = 'none';
      }
    }
    loaded = true;
  } catch (e) {
    loaded = false;
  }

  // Clamp + coerce a raw input to an int in [lo, hi]; falls back to `dflt`
  // when blank/non-numeric. Mirrors the server-side validation.
  function clampInt(raw, lo, hi, dflt) {
    var n = parseInt(raw, 10);
    if (isNaN(n)) return dflt;
    return Math.max(lo, Math.min(n, hi));
  }

  function renderSummary() {
    if (!msg) return;
    if (!loaded) {
      msg.textContent = 'Could not load current agent settings; reload before changing.';
      msg.style.color = 'var(--red)';
      return;
    }
    var cur = clampInt(toolsInput.value, 0, 1000, 0);
    var curR = roundsInput ? clampInt(roundsInput.value, 1, 200, 20) : null;
    msg.textContent = (cur > 0 ? 'Limit: ' + cur + ' tool calls' : 'Unlimited tool calls') +
      (curR != null ? ' · ' + curR + ' steps/message' : '') +
      (followupInput && !followupInput.checked ? ' · suggestions off' : '') +
      (fullAccessInput && fullAccessInput.checked ? ' · full access' : '');
    msg.style.color = 'var(--fg)';
  }

  async function saveField(payload) {
    if (!loaded) {
      renderSummary();
      return;
    }
    try {
      await _postSettings(payload);
      renderSummary();
      if ('agent_unsandboxed_commands' in payload) {
        window.dispatchEvent(new CustomEvent('odysseus:commands-setting-changed'));
      }
    } catch (e) {
      if (msg) {
        msg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save';
        msg.style.color = 'var(--red)';
      }
    }
  }

  toolsInput.addEventListener('change', function () {
    var tools = clampInt(toolsInput.value, 0, 1000, 0);
    toolsInput.value = tools;
    saveField({ agent_max_tool_calls: tools });
  });
  if (roundsInput) {
    roundsInput.addEventListener('change', function () {
      var rounds = clampInt(roundsInput.value, 1, 200, 20);
      roundsInput.value = rounds;
      saveField({ agent_max_rounds: rounds });
    });
  }
  if (externalGateInput) {
    externalGateInput.addEventListener('change', function () {
      saveField({ external_untrusted_context_gate: !!externalGateInput.checked });
    });
  }
  if (followupInput) {
    followupInput.addEventListener('change', function () {
      saveField({ followup_suggestions: !!followupInput.checked });
    });
  }
  if (fullAccessInput) {
    fullAccessInput.addEventListener('change', function () {
      saveField({ preview_full_access: !!fullAccessInput.checked });
    });
  }
  if (unsandboxedInput) {
    unsandboxedInput.addEventListener('change', function () {
      var row = el('set-unsandboxedRow');
      if (row && row.style.display === 'none') return;
      saveField({ agent_unsandboxed_commands: !!unsandboxedInput.checked });
    });
  }
  renderSummary();

}
