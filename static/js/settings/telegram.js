// Telegram card in Integrations: the administrator's bot, and your own link to it.
import { byId as el } from './dom.js';

const REFRESH_MS = 2500;

export function initTelegramSettings() {
  const card = el('set-telegramCard');
  if (!card) return;

  const message = el('set-telegramMsg');
  const toggle = el('set-telegram');
  const token = el('set-telegramToken');
  const linkButton = el('set-telegramLink');
  const linkBox = el('set-telegramLinkBox');
  let view = null;
  let expiresAt = 0;
  let timer = null;

  async function api(method = 'GET', path = '', body = undefined) {
    const response = await fetch(`/api/telegram${path}`, {
      method,
      credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'The request failed.');
    return data;
  }

  const show = (id, visible) => { el(id).style.display = visible ? '' : 'none'; };

  function botStatus() {
    if (!view.has_token) return 'No bot yet.';
    if (!view.bot) return view.error;
    const name = `@${view.bot}`;
    if (!view.enabled) return `${name} is off.`;
    if (view.state === 'running') return `${name} is running.`;
    return view.error ? `${name}: ${view.error}` : `${name} is connecting.`;
  }

  function render(next) {
    view = next;
    show('set-telegramAdmin', view.admin);
    if (view.admin) {
      toggle.checked = view.enabled;
      toggle.disabled = !view.has_token;
      el('set-telegramState').textContent = botStatus();
      token.placeholder = view.has_token ? 'Saved. Paste a new token to replace it' : 'Paste the token from @BotFather';
      show('set-telegramRemove', view.has_token);
    }
    if (view.linked_as || !view.enabled) expiresAt = 0;
    show('set-telegramLinkBox', expiresAt > 0);
    linkButton.disabled = !view.enabled && !view.linked_as;
    linkButton.textContent = view.linked_as ? 'Unlink' : expiresAt ? 'New link' : 'Link Telegram';
    el('set-telegramAccount').textContent = view.linked_as
      ? `Linked to ${view.linked_as}.`
      : view.enabled ? 'Not linked.' : view.admin ? 'Turn the bot on first.' : 'An administrator has not turned this on.';
    schedule();
  }

  // Ask again only while something is about to change.
  function schedule() {
    clearTimeout(timer);
    const settling = view.admin && view.enabled && view.state !== 'running';
    if (!expiresAt && !settling) return;
    timer = setTimeout(async () => {
      if (!expiresAt && card.offsetParent === null) { // Settings is closed.
        schedule();
        return;
      }
      if (expiresAt && Date.now() > expiresAt) {
        expiresAt = 0;
        message.textContent = 'The link has expired. Make a new one.';
      }
      try {
        const wasLinking = expiresAt > 0;
        render(await api());
        if (wasLinking && view.linked_as) message.textContent = 'Telegram is linked.';
      } catch {
        schedule();
      }
    }, REFRESH_MS);
  }

  async function run(control, action, done = '') {
    const focused = document.activeElement === control;
    control.disabled = true;
    message.textContent = '';
    try {
      const next = await action();
      control.disabled = false;
      if (next) render(next);
      message.textContent = done;
    } catch (error) {
      control.disabled = false;
      if (view) render(view);
      message.textContent = error.message;
    }
    // Disabling a control drops the keyboard focus.
    if (focused && !control.disabled) control.focus();
  }

  toggle.addEventListener('change', () => run(toggle, () => api('PUT', '', { enabled: toggle.checked })));

  el('set-telegramForm').addEventListener('submit', (event) => {
    event.preventDefault();
    const value = token.value.trim();
    if (!value) {
      message.textContent = 'Paste the bot token first.';
      token.focus();
      return;
    }
    run(el('set-telegramSave'), async () => {
      const next = await api('PUT', '', { token: value, enabled: true });
      token.value = '';
      return next;
    }, 'The bot is saved and turned on.');
  });

  el('set-telegramRemove').addEventListener('click', async () => {
    const confirmed = await window.styledConfirm(
      'Remove the bot? Every linked Telegram account is disconnected. Chats stay in Odysseus.',
      { confirmText: 'Remove', danger: true });
    if (confirmed) run(el('set-telegramRemove'), () => api('DELETE'), 'The bot is removed.');
  });

  linkButton.addEventListener('click', async () => {
    if (view.linked_as) {
      const confirmed = await window.styledConfirm(
        'Unlink this Telegram account? Chats stay in Odysseus.', { confirmText: 'Unlink', danger: true });
      if (confirmed) run(linkButton, () => api('DELETE', '/link'), 'Telegram is unlinked.');
      return;
    }
    run(linkButton, async () => {
      const link = await api('POST', '/link', { timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '' });
      expiresAt = link.expires_at * 1000;
      el('set-telegramOpen').href = link.url;
      el('set-telegramBot').textContent = `@${link.bot}`;
      el('set-telegramCommand').textContent = link.command;
      return view;
    });
  });

  api().then(render, () => { message.textContent = 'Could not load this setting. Reload the page.'; });
}
