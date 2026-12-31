// static/js/shareFolder.js
//
// In Docker, Odysseus only sees its own files. This shows the command that
// shares a folder of the computer it runs on (docker/share-a-folder.sh).
// Used by the Workspace window and Settings > Agent.

import uiModule from './ui.js?v=20261221smoothscroll1';

async function fetchShare() {
  try {
    const res = await fetch('/api/workspace/share', { credentials: 'same-origin' });
    return res.ok ? await res.json() : null;
  } catch { return null; }
}

/** Fill `box`, which stays hidden outside Docker. `onShared` runs after the shared folder changed. */
export async function showFolderSharing(box, onShared) {
  const share = await fetchShare();
  box.hidden = !share?.available;
  if (box.hidden) return;
  box.classList.add('workspace-share');
  box.innerHTML = `
    <span aria-live="polite"></span>
    <button type="button" class="confirm-btn confirm-btn-secondary workspace-share-start"></button>
    <div class="workspace-share-command" hidden>
      <select class="styled-prompt-input" aria-label="This computer runs"><option value="unix">Mac or Linux</option><option value="windows">Windows</option></select>
      <button type="button" class="confirm-btn confirm-btn-secondary workspace-share-copy">Copy</button>
      <code></code>
    </div>`;
  const message = box.querySelector('span');
  const start = box.querySelector('.workspace-share-start');
  const panel = box.querySelector('.workspace-share-command');
  const system = box.querySelector('select');
  const command = box.querySelector('code');
  const copy = box.querySelector('.workspace-share-copy');
  message.textContent = share.shared
    ? `Shared from your computer: ${share.shared}`
    : 'Odysseus runs in Docker, so it only sees its own files.';
  start.textContent = share.shared ? 'Change or stop' : 'Share a folder of this computer';

  const showCommand = () => {
    const windows = system.value === 'windows';
    command.textContent = windows ? share.windows_command : share.command;
    message.textContent = `Open ${windows ? 'PowerShell' : 'a terminal'} on the computer where Odysseus is installed and paste this. It asks which folder to share, then restarts Odysseus. The agent can then read, change and delete everything in that folder.`;
  };
  system.value = share.windows ? 'windows' : 'unix';
  system.addEventListener('change', showCommand);
  copy.addEventListener('click', async () => {
    await uiModule.copyToClipboard(command.textContent);
    copy.textContent = 'Copied';
    setTimeout(() => { copy.textContent = 'Copy'; }, 1500);
  });
  start.addEventListener('click', async () => {
    showCommand();
    start.hidden = true;
    panel.hidden = false;
    while (panel.isConnected && panel.offsetParent) {
      await new Promise((done) => setTimeout(done, 3000));
      const now = await fetchShare();
      if (!panel.isConnected || !now?.available || now.shared === share.shared) continue;
      await onShared?.();
      await showFolderSharing(box, onShared);
      return;
    }
  });
}
