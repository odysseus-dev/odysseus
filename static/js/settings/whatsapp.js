// The administrator's WhatsApp switch in Integrations.
import { byId as el } from './dom.js';

export async function initWhatsAppSettings() {
  const input = el('set-whatsapp');
  const message = el('set-whatsappMsg');
  if (!input) return;

  async function features(options) {
    const response = await fetch('/api/auth/features', { credentials: 'same-origin', ...options });
    if (!response.ok) {
      throw new Error(response.status === 403 ? 'Admin access is required to change this.' : 'Could not save this setting.');
    }
    return response.json();
  }

  function show(enabled) {
    input.checked = enabled;
    ['tool-whatsapp-btn', 'rail-whatsapp'].forEach((id) => {
      const entry = el(id);
      if (entry) entry.style.display = enabled ? '' : 'none';
    });
  }

  input.addEventListener('change', async () => {
    const wanted = input.checked;
    input.disabled = true;
    try {
      const saved = await features({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ whatsapp: wanted }),
      });
      show(saved.whatsapp === true);
      message.textContent = '';
    } catch (error) {
      input.checked = !wanted;
      message.textContent = error.message;
    }
    input.disabled = false;
  });

  try {
    input.checked = (await features()).whatsapp === true;
    input.disabled = false;
  } catch {
    message.textContent = 'Could not load this setting. Reload the page.';
  }
}
