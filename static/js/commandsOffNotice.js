// static/js/commandsOffNotice.js
//
// Native Windows and macOS have no sandbox for the agent, so its Bash and
// Python stay off there until an administrator turns them on in Settings. This
// notice above the composer says so. It only opens that switch: turning
// commands on stays a decision a person makes in Settings.

import { getSettings } from './appConfig.js';
import { loadSettingsAccess } from './authStatus.js';
import Storage, { KEYS } from './storage.js';

const NOTICE_ID = 'commands-off-notice';
export const COMMANDS_SETTING_EVENT = 'odysseus:commands-setting-changed';

const NOTICE_TEXT = 'Bash, Python and background commands are off, because this system has no sandbox for them. '
  + 'If you turn them on, they can reach all your files, including Odysseus\'s own data and logins.';

let _run = 0;

/**
 * Only for someone the switch would help: an administrator, on a system without
 * a sandbox. Without login the server refuses commands whatever the switch says.
 */
export function shouldShowCommandsNotice(settings, access) {
  return !!access?.canManage && access.authEnabled
    && settings?.agent_sandbox_available === false
    && settings.agent_unsandboxed_commands !== true;
}

function _isAgentMode() {
  return !!document.getElementById('mode-agent-btn')?.classList.contains('active');
}

function _remove() {
  document.getElementById(NOTICE_ID)?.remove();
}

function _render() {
  const bar = document.querySelector('.chat-input-bar');
  if (!bar || document.getElementById(NOTICE_ID)) return;
  const notice = document.createElement('div');
  notice.id = NOTICE_ID;
  notice.className = 'import-prompt-banner commands-off-notice';
  notice.setAttribute('role', 'region');
  notice.setAttribute('aria-label', 'Bash and Python are off');
  const text = document.createElement('span');
  text.textContent = NOTICE_TEXT;
  notice.appendChild(text);
  const open = document.createElement('button');
  open.type = 'button';
  open.textContent = 'Open setting';
  open.addEventListener('click', () => {
    window.settingsModule?.open('tools', { section: 'agent-limits' });
  });
  notice.appendChild(open);
  const dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.textContent = '\u00d7';
  dismiss.className = 'import-prompt-dismiss';
  dismiss.setAttribute('aria-label', 'Dismiss');
  dismiss.title = 'Dismiss';
  dismiss.addEventListener('click', (event) => {
    Storage.set(KEYS.COMMANDS_OFF_DISMISSED, '1');
    _remove();
    // Only a keyboard press: focusing on touch would open the phone keyboard.
    if (event.detail === 0) document.getElementById('message')?.focus();
  });
  notice.appendChild(dismiss);
  bar.parentNode.insertBefore(notice, bar);
}

/** Show or remove the notice for the current mode, caller and setting. */
export async function syncCommandsOffNotice() {
  const run = ++_run;
  if (!_isAgentMode() || Storage.get(KEYS.COMMANDS_OFF_DISMISSED, '') === '1') {
    _remove();
    return;
  }
  let show = false;
  try {
    const [settings, access] = await Promise.all([getSettings(), loadSettingsAccess()]);
    show = shouldShowCommandsNotice(settings, access);
  } catch (_) {
    // Unknown state: say nothing rather than something wrong.
  }
  if (run !== _run) return;
  _remove();
  if (show) _render();
}

window.addEventListener(COMMANDS_SETTING_EVENT, () => { syncCommandsOffNotice(); });
