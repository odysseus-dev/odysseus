// Models that run on the user's machines but were not started from Cookbook.

const RESCAN_MS = 60000;
let _servers = [];
let _scannedAt = 0;
let _scanning = null;

const STATES = {
  ready: { text: 'running', cls: 'cookbook-task-running' },
  locked: { text: 'running', cls: 'cookbook-task-running' },
  loading: { text: 'starting', cls: 'cookbook-task-queued' },
  silent: { text: 'not answering', cls: 'cookbook-task-error' },
};

export function foundModelName(model) {
  const names = (model.models || []).map(n => String(n).split('/').pop());
  if (!names.length) return `${model.engine || 'Model'} server`;
  return names.length > 1 ? `${names[0]} +${names.length - 1}` : names[0];
}

/** Scanned servers without the models that already have a card. `hasCard(serverKey, port)` tells which do. */
export function foundServers(hasCard = () => false, servers = _servers) {
  return servers
    .map(s => ({ ...s, models: (s.models || []).filter(m => !hasCard(s.key, m.port)) }))
    .filter(s => s.models.length);
}

/** Scan again when the last scan is old. Calls `onChange` only when something is different. */
export function scanRunningModels({ force = false, onChange } = {}) {
  if (_scanning) return _scanning;
  if (!force && Date.now() - _scannedAt < RESCAN_MS) return Promise.resolve(false);
  _scanning = (async () => {
    try {
      const res = await fetch(`/api/cookbook/running-models${force ? '?refresh=true' : ''}`, { credentials: 'same-origin' });
      if (!res.ok) return false;
      const servers = (await res.json()).servers || [];
      const changed = JSON.stringify(servers) !== JSON.stringify(_servers);
      _servers = servers;
      return changed;
    } catch {
      return false;
    } finally {
      _scannedAt = Date.now();
      _scanning = null;
    }
  })();
  return _scanning.then(changed => { if (changed || force) onChange?.(); return changed; });
}

function _note(model) {
  if (model.private) return 'only reachable on that machine';
  if (model.state === 'locked') return model.added ? '' : 'needs its API key';
  if (model.state === 'ready' && !model.url) return 'not reachable from Odysseus';
  return '';
}

export function foundSectionHtml(servers, { esc, modelLogo, headerStyle = () => '' }) {
  const unreachable = _servers.filter(s => !s.ok).map(s => s.name);
  const groups = servers.map(server => {
    const rows = server.models.map(model => {
      const state = STATES[model.state] || STATES.silent;
      const name = foundModelName(model);
      const details = [model.engine, `port ${model.port}`, _note(model)].filter(Boolean).join(' · ');
      const target = `data-found-server="${esc(server.key)}" data-found-port="${esc(String(model.port))}"`;
      const keyField = model.state === 'locked'
        ? `<input type="password" class="cookbook-field-input cookbook-found-key" ${target} placeholder="API key" aria-label="API key for ${esc(name)}" autocomplete="off" maxlength="500">` : '';
      const action = model.added
        ? `<span class="cookbook-found-added">In Odysseus</span><button type="button" class="cookbook-btn cookbook-found-manage" data-endpoint-id="${esc(model.endpoint_id || '')}">Manage</button>`
        : (model.url ? `${keyField}<button type="button" class="cookbook-btn cookbook-found-add" ${target}>Add to Odysseus</button>` : '');
      return `<div class="cookbook-found-row"><div class="cookbook-task-header">
        <span class="cookbook-task-type" data-type="serve">serve</span>
        <span class="cookbook-task-name" title="${esc((model.models || []).join(', '))}">${modelLogo(name)}${esc(name)}</span>
        <span class="cookbook-found-details">${esc(details)}</span>
        ${action}<span class="cookbook-task-status ${state.cls}">${esc(state.text)}</span>
      </div></div>`;
    }).join('');
    return `<div class="cookbook-found-server"${headerStyle(server.key)}><span class="cookbook-srv-status ok"></span><span class="cookbook-section-title">${esc(server.name)}</span></div>${rows}`;
  }).join('');
  return `${groups}${
    unreachable.length ? `<p class="memory-desc doclib-desc">Could not reach ${esc(unreachable.join(', '))}.</p>` : ''}`;
}

/** Add one found model as an endpoint and return its name, endpoint id and model id. */
export async function addFoundModel(serverKey, port, key = '') {
  const server = _servers.find(s => s.key === serverKey);
  const model = server?.models.find(m => String(m.port) === String(port));
  if (!model?.url) throw new Error('This model is no longer available. Scan again.');
  const name = `${foundModelName(model)} (${server.name})`;
  const form = new FormData();
  form.append('base_url', model.url);
  form.append('name', name);
  form.append('endpoint_kind', 'local');
  form.append('require_models', 'true');
  if (!serverKey) form.append('container_local', 'true');
  if (key) form.append('api_key', key);
  const res = await fetch('/api/model-endpoints', { method: 'POST', credentials: 'same-origin', body: form });
  if (!res.ok) {
    const detail = (await res.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === 'string' ? detail : 'Could not add this model.');
  }
  model.added = true;
  model.endpoint_id = (await res.json().catch(() => ({}))).id || '';
  return [name, model.endpoint_id, model.models?.[0] || ''];
}

/** Handle the Add and Manage buttons and the API key field of every row in `sec`. */
export function wireFoundModels(sec, { onAdded, onError, onDone }) {
  sec.addEventListener('click', async (e) => {
    const manage = e.target.closest('.cookbook-found-manage');
    if (manage) {
      window.adminModule?.openEndpoint(manage.dataset.endpointId);
      return;
    }
    const btn = e.target.closest('.cookbook-found-add');
    if (!btn || btn.disabled) return;
    const keyField = btn.closest('.cookbook-found-row').querySelector('.cookbook-found-key');
    if (keyField && !keyField.value.trim()) {
      keyField.focus();
      return;
    }
    btn.disabled = true;
    try {
      onAdded(...await addFoundModel(btn.dataset.foundServer, btn.dataset.foundPort, keyField?.value.trim()));
    } catch (err) {
      onError(err.message);
    }
    onDone();
  });
  sec.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || !e.target.classList.contains('cookbook-found-key')) return;
    e.preventDefault();
    e.target.closest('.cookbook-found-row').querySelector('.cookbook-found-add').click();
  });
}

/** Draw the list, keeping a key that is being typed. */
export function renderFoundModels(sec, found, helpers) {
  const html = foundSectionHtml(found, helpers);
  if (sec._html === html && !sec.querySelector('button:disabled')) return;
  const typed = [...sec.querySelectorAll('.cookbook-found-key')].map(el => ({ ...el.dataset, value: el.value, focused: el === document.activeElement }));
  sec.innerHTML = html;
  sec._html = html;
  for (const old of typed) {
    const field = [...sec.querySelectorAll('.cookbook-found-key')]
      .find(el => el.dataset.foundServer === old.foundServer && el.dataset.foundPort === old.foundPort);
    if (!field) continue;
    field.value = old.value;
    if (old.focused) field.focus();
  }
}
