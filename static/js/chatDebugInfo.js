// Debug details appended to "Copy chat" so a pasted transcript says which
// build, search provider, router and harness settings produced it, plus a
// per-turn line (thinking, tools, timing). Contains no API keys: only whether
// a provider has one.

const API = (typeof window !== 'undefined' && window.API_BASE) || '';

const SURFACE_LABELS = {
  full: 'Basic', compact: 'Ajax Router', spec: 'Ajax Router', none: 'Tools off',
};
const SEARCH_LABELS = {
  searxng: 'SearXNG', duckduckgo: 'DuckDuckGo', brave: 'Brave', google_pse: 'Google PSE',
  google: 'Google', tavily: 'Tavily', serper: 'Serper', you_com: 'You.com',
  keenable: 'Keenable', exa: 'Exa', parallel: 'Parallel', disabled: 'Disabled',
};

function jst(date) {
  const d = new Date(date.getTime() + 9 * 3600 * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ${p(d.getUTCHours())}:${p(d.getUTCMinutes())} JST`;
}

async function getJson(url) {
  try {
    const res = await fetch(API + url, { credentials: 'same-origin' });
    if (!res.ok) return null;
    return await res.json();
  } catch (_) {
    return null;
  }
}

function searchName(p, info) {
  const name = SEARCH_LABELS[p] || p || 'unknown';
  const k = info && info.search && info.search.keys ? info.search.keys[p] : undefined;
  if (k === true) return name + ' (key added)';
  if (k === false) return name + ' (NO KEY)';
  return name;
}

function onOff(v, dflt) {
  const raw = v == null || v === '' ? dflt : String(v);
  return ['0', 'false', 'off', 'no'].includes(String(raw).toLowerCase()) ? 'off' : 'on';
}

function oneLine(text, n) {
  const t = String(text || '').replace(/\s+/g, ' ').trim();
  return t.length > n ? t.slice(0, n) + '…' : t;
}

function turnLine(i, userText, m) {
  const md = (m && m.metadata) || {};
  if (md.source === 'quick_lookup' || md.quick_lookup) {
    return `#${i} quick search card for "${oneLine(userText, 50)}"`;
  }
  const tools = [];
  for (const e of md.tool_events || []) {
    if (e && e.type === 'tool_output' && e.tool) {
      const failed = e.exit_code && e.exit_code !== 0 ? ' (failed)' : '';
      tools.push(e.tool + failed);
    }
  }
  const parts = [md.model || 'model ?'];
  if (md.thinking_mode) parts.push('thinking ' + md.thinking_mode);
  if (md.agent_rounds != null) parts.push('rounds ' + md.agent_rounds);
  parts.push('tools: ' + (tools.length ? tools.join(', ') : 'none'));
  if (md.response_time != null) parts.push(Number(md.response_time).toFixed(1) + ' s');
  if (md.input_tokens != null || md.output_tokens != null) {
    parts.push(`tok in ${md.input_tokens ?? '?'} / out ${md.output_tokens ?? '?'}`);
  }
  if (md.temperature != null) parts.push('temp ' + md.temperature);
  if (md.schema_mode) parts.push(md.schema_mode);
  if (md.stopped) parts.push('STOPPED by user');
  return `#${i} "${oneLine(userText, 50)}" -> ${parts.join(' | ')}`;
}

export async function buildChatDebugInfo(sessionId) {
  const [info, hist, eps] = await Promise.all([
    getJson('/api/debug-info'),
    sessionId ? getJson(`/api/history/${encodeURIComponent(sessionId)}`) : Promise.resolve(null),
    getJson('/api/model-endpoints'),
  ]);
  const app = (info && info.app) || {};
  const search = (info && info.search) || {};
  const harness = (info && info.harness) || {};
  const model = (hist && hist.model) || 'unknown';
  const endpoint = (hist && hist.endpoint_url) || 'unknown';

  let surface = 'unknown';
  if (Array.isArray(eps) && hist) {
    const ep = eps.find((x) => x && ((hist.endpoint_id != null && x.id === hist.endpoint_id)
      || (hist.endpoint_url && x.base_url === hist.endpoint_url)));
    const mode = ep && ep.model_tool_modes ? ep.model_tool_modes[model] : undefined;
    surface = mode ? (SURFACE_LABELS[String(mode).toLowerCase()] || String(mode)) : 'Auto';
  }

  let display = 'folded';
  try { if (localStorage.getItem('odysseus.thinkingOpenPref') === '1') display = 'open'; } catch (_) {}

  const env = harness.env || {};
  const fallbacks = (search.fallback_chain || []).map((p) => searchName(p, info)).join(', ') || 'none';
  const commit = String(app.source_commit || 'unknown').slice(0, 8) + (app.local_changes ? ' (+local changes)' : '');
  const header = [
    '--- Odysseus debug info ---',
    `App: ${app.version || 'unknown'} | Build: ${app.build || 'unknown'} | Commit: ${commit}`,
    `Harness updated: ${harness.updated || 'unknown'} | UI updated: ${harness.ui_updated || 'unknown'}`,
    `Session: ${sessionId || 'unknown'} | Model: ${model} @ ${endpoint} | Tool surface: ${surface}`,
    `Search: ${searchName(search.provider, info)} | Fallbacks: ${fallbacks} | Research search: ${searchName(search.research_provider || search.provider, info)} | Results: ${search.result_count ?? '?'}`,
    `Router: ${env.ODYSSEUS_SPEC_ROUTER_MODEL || 'unknown'} (${env.ODYSSEUS_SPEC_MODE || 'default'}) | Think router: ${onOff(env.ODYSSEUS_SPEC_THINK_ROUTER, '0') === 'on' ? (env.ODYSSEUS_SPEC_THINK_MODEL || '?') + ' min p ' + (env.ODYSSEUS_SPEC_THINK_MIN_P || '?') : 'off'}`,
    `Force search: ${onOff(env.ODYSSEUS_SPEC_FORCE_SEARCH, '1')} (p >= ${env.ODYSSEUS_SPEC_FORCE_SEARCH_MIN_P || '0.5'}) | Think after web: ${onOff(env.ODYSSEUS_THINK_AFTER_WEB, '1')} | Think tools: ${env.ODYSSEUS_THINK_TOOLS || 'default'} | Think temp floor: ${env.ODYSSEUS_THINK_MIN_TEMP || 'off'}`,
    `Thinking display: ${display} | Browser: ${oneLine((typeof navigator !== 'undefined' && navigator.userAgent) || '', 90)}`,
    `Copied: ${jst(new Date())}`,
    '---------------------------',
  ].join('\n');

  const turns = [];
  const msgs = (hist && Array.isArray(hist.history)) ? hist.history : [];
  let lastUser = '';
  let n = 0;
  for (const m of msgs) {
    if (!m) continue;
    if (m.role === 'user') { lastUser = typeof m.content === 'string' ? m.content : ''; continue; }
    if (m.role !== 'assistant') continue;
    n += 1;
    turns.push(turnLine(n, lastUser, m));
  }
  const turnBlock = turns.length ? ['--- Turn details ---', ...turns].join('\n') : '';
  return { header, turns: turnBlock };
}
