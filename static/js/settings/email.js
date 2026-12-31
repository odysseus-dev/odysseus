// Email panel: composition preferences and the connected-accounts list.
// Extracted from settings.js; opening another Settings panel is injected.

import { byId as el } from './dom.js';

// Remove private prose caches left by older versions at module load, even if
// the legacy email panel is not mounted. Never persist writing style locally.
try {
  for (const key of Object.keys(localStorage)) {
    if (key === 'odysseus-email-writing-style' || key.startsWith('odysseus-email-writing-style:')) {
      localStorage.removeItem(key);
    }
  }
} catch (_) {}

export async function initEmailAccountsSettings({ openSettings }) {
  const root = el('settings-modal');
  if (!root || !root.querySelector('[data-settings-panel="email"]')) return;

  const emailPreferences = el('settings-email-preferences');
  if (emailPreferences && emailPreferences.dataset.emailSettingsBound !== '1') {
    emailPreferences.dataset.emailSettingsBound = '1';
    try {
      const mod = await import('../emailLibrary.js?v=20261205bubbleactions2');
      if (typeof mod.mountEmailSettings === 'function') {
        await mod.mountEmailSettings(emailPreferences);
      }
    } catch (e) {
      console.warn('Failed to mount Email settings', e);
    }
  }
  const manageBtn = el('set-email-open-integrations');
  if (manageBtn && manageBtn.dataset.bound !== '1') {
    manageBtn.dataset.bound = '1';
    manageBtn.addEventListener('click', () => openSettings('integrations'));
  }
  const tasksBtn = el('set-email-open-tasks');
  if (tasksBtn && tasksBtn.dataset.bound !== '1') {
    tasksBtn.dataset.bound = '1';
    tasksBtn.addEventListener('click', async () => {
      try {
        const mod = await import('../tasks.js?v=20261128tasksgallery15');
        const openTasks = mod.openTasks || (mod.default && mod.default.openTasks);
        if (typeof openTasks === 'function') openTasks(null, { filter: 'Email' });
        else document.getElementById('tool-tasks-btn')?.click();
      } catch (_) {
        document.getElementById('tool-tasks-btn')?.click();
      }
    });
  }
}
