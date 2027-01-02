/** The Photostop card in the Gallery's Settings tab. */
import { TOOLS } from './build/toolbar.js?v=20261010brushpresets';
import {
  UNDO_STEPS, loadPreferences, resetPreferences, savePreferences, setToolKey, toolKeyProblem, toolKeys,
} from './preferences.js';

const VIEW_ROWS = [
  ['rulersVisible', 'Rulers', true], ['gridVisible', 'Grid', false],
  ['snapEnabled', 'Snap to edges and guides', false], ['snapToGrid', 'Snap to the grid', false],
];

function cardHTML(preferences) {
  const keys = toolKeys(preferences);
  const phone = window.matchMedia?.('(max-width: 700px)').matches;
  return `
    <h2>Photostop</h2>
    <p class="memory-desc doclib-desc">How the image editor behaves for every picture you open.</p>
    <div class="ge-pref-grid">
      ${VIEW_ROWS.map(([name, label, standard]) => `
        <label class="ge-pref-row"><span>${label}</span>
          <span class="toggle-switch"><input type="checkbox" data-pref-view="${name}" ${(preferences.view[name] ?? (standard && !phone)) ? 'checked' : ''} /><span class="toggle-slider"></span></span>
        </label>`).join('')}
      <label class="ge-pref-row"><span>Grid size (px)</span>
        <input type="number" min="2" max="1000" step="1" data-pref-grid value="${preferences.view.gridSize || 16}" /></label>
      <label class="ge-pref-row"><span>Undo steps</span>
        <select data-pref-undo title="More steps use more memory">${UNDO_STEPS.map(count => `<option value="${count}"${count === preferences.undoSteps ? ' selected' : ''}>${count}</option>`).join('')}</select></label>
    </div>
    <div class="ge-pref-keyboard">
    <h3 class="ge-pref-heading">Tool keys</h3>
    <p class="memory-desc doclib-desc">Click a key, then press the letter you want. Backspace removes it.</p>
    <div class="ge-pref-grid ge-pref-keys">
      ${Object.entries(TOOLS).map(([id, tool]) => `
        <div class="ge-pref-row"><span class="ge-pref-tool"><span class="ge-pref-icon" aria-hidden="true">${tool.icon}</span>${tool.label}</span>
          <button type="button" class="ge-pref-key" data-pref-key="${id}" aria-label="Key for ${tool.label}: ${keys[id] || 'none'}">${keys[id] || '–'}</button></div>`).join('')}
    </div>
    </div>
    <div class="ge-pref-foot"><span class="ge-pref-note" role="status"></span>
      <button type="button" class="memory-toolbar-btn" data-pref-reset>Reset to default</button></div>`;
}

export function renderPreferencesCard(card) {
  let waiting = null;
  const note = text => { const el = card.querySelector('.ge-pref-note'); if (el) el.textContent = text; };
  const draw = () => { waiting = null; card.innerHTML = cardHTML(loadPreferences()); };
  draw();
  if (card.dataset.wired) return;
  card.dataset.wired = 'true';

  const stopWaiting = () => {
    if (!waiting) return;
    waiting.classList.remove('is-waiting');
    waiting.textContent = toolKeys()[waiting.dataset.prefKey] || '–';
    waiting = null;
  };
  card.addEventListener('change', event => {
    const { target } = event;
    const { view } = loadPreferences();
    if (target.dataset.prefView) savePreferences({ view: { ...view, [target.dataset.prefView]: target.checked } });
    else if (target.matches('[data-pref-undo]')) savePreferences({ undoSteps: Number(target.value) });
    else if (target.matches('[data-pref-grid]')) {
      const size = Math.max(2, Math.min(1000, Math.round(Number(target.value)) || 16));
      target.value = String(size);
      savePreferences({ view: { ...view, gridSize: size } });
    }
  });
  card.addEventListener('click', event => {
    if (event.target.closest('[data-pref-reset]')) {
      resetPreferences();
      draw();
      note('Back to the default settings.');
      return;
    }
    const button = event.target.closest('[data-pref-key]');
    const again = button && button === waiting;
    stopWaiting();
    if (!button || again) return;
    waiting = button;
    button.classList.add('is-waiting');
    button.textContent = '…';
    button.focus();
    note('Press a letter.');
  });
  card.addEventListener('focusout', () => stopWaiting());
  card.addEventListener('keydown', event => {
    if (!waiting || event.ctrlKey || event.metaKey || event.altKey || event.key === 'Tab') return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Escape') { stopWaiting(); note(''); return; }
    const remove = event.key === 'Backspace' || event.key === 'Delete';
    const problem = remove ? '' : toolKeyProblem(event.key);
    if (problem) { note(problem); return; }
    const id = waiting.dataset.prefKey;
    const { previousOwner } = setToolKey(id, remove ? '' : event.key);
    draw();
    card.querySelector(`[data-pref-key="${id}"]`)?.focus();
    const label = TOOLS[id].label;
    note(remove ? `${label} has no key now.`
      : `${event.key.toUpperCase()} now picks ${label}.${previousOwner ? ` ${TOOLS[previousOwner]?.label || previousOwner} has no key now.` : ''}`);
  });
}
