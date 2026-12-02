// Unified Integrations panel: the combined gallery of API, CalDAV, CardDAV,
// email, vault, MCP and agent integrations and their create/edit forms.

import { byId as el } from '../dom.js';
import { notifyIntegrationsChanged } from './events.js';
import { esc } from '../html.js';
import { bindMenuDismiss } from '../../escMenuStack.js';
import { showApiForm } from './forms/api.js';
import { showCalDavForm } from './forms/caldav.js';
import { showCardDavForm } from './forms/carddav.js';
import { showEmailForm } from './forms/email.js';
import { showVaultForm } from './forms/vault.js';
import { showMcpForm } from './forms/mcp.js';
import { showAgentForm } from './forms/agent.js';

const INTG_TYPES = {
  api:     { label: 'API',     icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>' },
  caldav:  { label: 'CalDAV',  icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>' },
  contacts: { label: 'Contacts', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>' },
  carddav: { label: 'CardDAV', icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>' },
  email:   { label: 'Email',   icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg>' },
  mcp:     { label: 'MCP',     icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>' },
  codex:   { label: 'Codex',   icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M22.282 9.821a5.985 5.985 0 0 0-.516-4.91 6.046 6.046 0 0 0-6.51-2.9A6.065 6.065 0 0 0 10.696.453a6.023 6.023 0 0 0-5.75 4.172 6.061 6.061 0 0 0-3.946 2.945 6.024 6.024 0 0 0 .742 7.099 5.98 5.98 0 0 0 .516 4.911 6.046 6.046 0 0 0 6.51 2.9A5.996 5.996 0 0 0 13.26 23.547a6.023 6.023 0 0 0 5.75-4.172 6.061 6.061 0 0 0 3.946-2.945 6.024 6.024 0 0 0-.674-6.609zM13.26 21.047a4.508 4.508 0 0 1-2.886-1.041l.143-.082 4.793-2.769a.777.777 0 0 0 .391-.676V10.34l2.026 1.17a.072.072 0 0 1 .039.061v5.596a4.532 4.532 0 0 1-4.506 4.48zM3.968 17.64a4.473 4.473 0 0 1-.537-3.018l.143.086 4.793 2.769a.79.79 0 0 0 .782 0l5.852-3.379v2.34a.072.072 0 0 1-.029.062l-4.845 2.796a4.532 4.532 0 0 1-6.159-1.656zM2.804 7.922a4.49 4.49 0 0 1 2.348-1.973V11.6a.778.778 0 0 0 .391.676l5.852 3.378-2.026 1.17a.072.072 0 0 1-.068 0L4.456 14.03a4.532 4.532 0 0 1-1.652-6.108zm16.423 3.823L13.375 8.367l2.026-1.17a.072.072 0 0 1 .068 0l4.845 2.796a4.525 4.525 0 0 1-.7 8.08V12.42a.778.778 0 0 0-.387-.676zm2.015-3.025l-.143-.086-4.793-2.769a.79.79 0 0 0-.782 0L9.672 9.243V6.903a.072.072 0 0 1 .029-.062l4.845-2.796a4.525 4.525 0 0 1 6.696 4.675zM8.598 12.66L6.57 11.49a.072.072 0 0 1-.039-.061V5.833a4.525 4.525 0 0 1 7.413-3.48l-.143.082-4.793 2.769a.777.777 0 0 0-.391.676l-.019 6.78zm1.1-2.379l2.607-1.505 2.607 1.505v3.01l-2.607 1.505-2.607-1.505z"/></svg>' },
  claude:  { label: 'Claude',  icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z"/></svg>' },
  vault:   { label: 'Vault',   icon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>' },
};

const _intgTile = (content, bg) => `<svg viewBox="0 0 40 40" width="40" height="40" aria-hidden="true" focusable="false"><rect width="40" height="40" rx="10" fill="${bg}"/>${content}</svg>`;
const _intgLetter = (letter, bg) => _intgTile(`<text x="20" y="26" text-anchor="middle" font-family="system-ui,-apple-system,sans-serif" font-size="18" font-weight="700" fill="#fff">${letter}</text>`, bg);
const _intgGlyph = (glyph, bg) => _intgTile(`<g transform="translate(8 8)" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${glyph}</g>`, bg);

const INTG_LOGOS = {
  miniflux:        _intgLetter('M', '#214c87'),
  gitea:           _intgLetter('G', '#609926'),
  linkding:        _intgGlyph('<path d="M5 3h14a1 1 0 0 1 1 1v17l-8-5-8 5V4a1 1 0 0 1 1-1z"/>', '#1f2937'),
  homeassistant:   _intgGlyph('<path d="M3 11 12 4l9 7"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/>', '#41bdf5'),
  ntfy:            _intgGlyph('<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9"/><path d="M10 21h4"/>', '#317f43'),
  discord_webhook: _intgLetter('D', '#5865f2'),
  vaultwarden:     _intgGlyph('<rect x="4" y="10" width="16" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>', '#175ddc'),
  freshrss:        _intgGlyph('<path d="M4 11a9 9 0 0 1 9 9"/><path d="M4 4a16 16 0 0 1 16 16"/><circle cx="5" cy="19" r="1.5" fill="#fff" stroke="none"/>', '#ef6c00'),
  email:           _intgGlyph('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/>', '#4a5568'),
  whatsapp:        _intgGlyph('<path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 9 9 0 0 1-3.8-.8L3 21l1.9-5.2a8.4 8.4 0 0 1-.9-3.8 8.5 8.5 0 0 1 8.5-8.5 8.4 8.4 0 0 1 8.5 8"/><path d="M8.5 11.5h.01M12 11.5h.01M15.5 11.5h.01"/>', '#25d366'),
  caldav:          _intgGlyph('<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>', '#c05621'),
  contacts:        _intgGlyph('<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>', '#2f855a'),
  carddav:         _intgGlyph('<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>', '#2f855a'),
  mcp:             _intgGlyph('<path d="M12 2 2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>', '#6b46c1'),
  codex:           _intgLetter('C', '#111'),
  claude:          _intgLetter('C', '#d97757'),
  gmail:           _intgGlyph('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/>', '#ea4335'),
  google_drive:    _intgGlyph('<path d="M8 3h8l6 10-4 7H6l-4-7z"/><path d="M8 3l4 7 4-7"/><path d="M12 10 6 20"/>', '#34a853'),
  google_calendar: _intgGlyph('<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/><path d="M8 14h3v3H8z"/>', '#4285f4'),
  github:          _intgLetter('G', '#24292f'),
  slack:           _intgLetter('S', '#4a154b'),
  notion:          _intgLetter('N', '#111827'),
  linear:          _intgLetter('L', '#5e6ad2'),
  api:             _intgGlyph('<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>', '#4a5568'),
};

const INTG_NATIVE_CATALOG = [
  { type: 'email', preset: 'gmail', name: 'Gmail', category: 'Communication', summary: 'Connect a Gmail inbox with Google OAuth.', logo: 'gmail' },
  { type: 'email', name: 'Email', category: 'Communication', summary: 'Read, search, and send from your own IMAP/SMTP mailbox.' },
  { type: 'caldav', name: 'CalDAV Calendar', category: 'Productivity', summary: 'Sync calendars from Fastmail, Nextcloud, Google, and more.' },
  { type: 'carddav', name: 'Contacts', category: 'Productivity', summary: 'Sync contacts from a CardDAV address book.' },
  { type: 'mcp', name: 'MCP Server', category: 'Work', summary: 'Give the agent tools from a Model Context Protocol server.' },
  { type: 'codex', name: 'Codex Agent', category: 'AI Agents', summary: 'Connect a Codex agent with a scoped Odysseus token.' },
  { type: 'claude', name: 'Claude Agent', category: 'AI Agents', summary: 'Connect a Claude agent with a scoped Odysseus token.' },
];

const INTG_MCP_CATALOG = [
  {
    type: 'mcp', preset: 'google_drive', name: 'Google Drive', category: 'Productivity', logo: 'google_drive',
    summary: 'Search, read, and summarize files in Google Drive.',
    command: 'npx', args: ['-y', '@modelcontextprotocol/server-gdrive'], env: {},
    help: 'Click Save, then authorize Google Drive in the browser tab if prompted.',
  },
  {
    type: 'mcp', preset: 'google_calendar', name: 'Google Calendar', category: 'Productivity', logo: 'google_calendar',
    summary: 'Read and create events in Google Calendar.',
    command: 'npx', args: ['-y', '@cocal/google-calendar-mcp'], env: { GOOGLE_OAUTH_CREDENTIALS: '' },
    help: 'Set GOOGLE_OAUTH_CREDENTIALS to the full path of a downloaded Google OAuth desktop credentials JSON file.',
  },
  {
    type: 'mcp', preset: 'github', name: 'GitHub', category: 'Work', logo: 'github',
    summary: 'Browse repos, issues, pull requests, and code on GitHub.',
    command: 'npx', args: ['-y', '@modelcontextprotocol/server-github'], env: { GITHUB_PERSONAL_ACCESS_TOKEN: '' },
    help: 'Paste a GitHub fine-grained personal access token into GITHUB_PERSONAL_ACCESS_TOKEN.',
  },
  {
    type: 'mcp', preset: 'slack', name: 'Slack', category: 'Communication', logo: 'slack',
    summary: 'Read channels and send messages in Slack.',
    command: 'npx', args: ['-y', '@modelcontextprotocol/server-slack'], env: { SLACK_BOT_TOKEN: '', SLACK_TEAM_ID: '' },
    help: 'Fill in a Slack bot token (starts with xoxb-) and your Slack team ID.',
  },
  {
    type: 'mcp', preset: 'notion', name: 'Notion', category: 'Productivity', logo: 'notion',
    summary: 'Search pages and databases in Notion.',
    command: 'npx', args: ['-y', '@notionhq/notion-mcp-server'], env: { OPENAPI_MCP_HEADERS: '{"Authorization":"Bearer YOUR_NOTION_TOKEN","Notion-Version":"2022-06-28"}' },
    help: 'Replace YOUR_NOTION_TOKEN in OPENAPI_MCP_HEADERS with a Notion internal integration secret.',
  },
  {
    type: 'mcp', preset: 'linear', name: 'Linear', category: 'Work', logo: 'linear',
    summary: 'Read and update issues, projects, and cycles in Linear.',
    command: 'npx', args: ['-y', 'mcp-linear'], env: { LINEAR_API_KEY: '' },
    help: 'Fill in a Linear personal API key.',
  },
];

const INTG_PRESET_FALLBACK = {
  miniflux: { category: 'Reading', summary: 'Read feeds and articles from your Miniflux instance.' },
  gitea: { category: 'Work', summary: 'Browse repos, issues, and pull requests in Gitea.' },
  linkding: { category: 'Reading', summary: 'Search and save bookmarks from Linkding.' },
  homeassistant: { category: 'Home', summary: 'Control smart-home devices and read sensor state.' },
  ntfy: { category: 'Notifications', summary: 'Send push notifications to your phone through ntfy.' },
  discord_webhook: { category: 'Notifications', summary: 'Post reminders and alerts to a Discord channel.' },
  vaultwarden: { category: 'Security', summary: 'Read vault items from a Vaultwarden server.' },
  freshrss: { category: 'Reading', summary: 'Read and manage feeds from your FreshRSS server.' },
};

const INTG_HIDDEN_PRESETS = new Set(['vaultwarden']);
const INTG_CATEGORY_ORDER = ['Reading', 'Work', 'Home', 'Communication', 'Notifications', 'Productivity', 'AI Agents', 'Security'];

function intgLogo(key) {
  return INTG_LOGOS[key] || INTG_LOGOS.api;
}

let _unifiedInited = false;
let _refreshForAccess = null;

/**
 * Tell the list that Settings access has just been resolved. Only a list that
 * was built while access was unknown (a failed /api/auth/status lookup) is
 * rebuilt, once, so recovery shows the caller's integrations without a reload.
 * Any other case is a no-op, so a normal open never fetches twice.
 */
export function refreshIntegrationsForAccess() {
  return _refreshForAccess ? _refreshForAccess() : Promise.resolve();
}

export async function initUnifiedIntegrations({ openSettings, restricted = () => false, accessKnown = () => true }) {
  if (_unifiedInited) return;
  _unifiedInited = true;

  const listEl = el('unified-integrations-list');
  const formEl = el('unified-intg-form');
  const addBtn = el('unified-intg-add-btn');
  if (!listEl) return;
  let integrationNotice = '';
  const setNotice = (text) => { integrationNotice = text; };

  // Hide the "+ Add Integration" button whenever the per-type create form
  // is open so it doesn't compete visually with the in-progress form.
  // Many call sites toggle formEl.style.display directly; observe instead
  // of patching every one of them.
  if (formEl && addBtn && addBtn.parentElement && !formEl._addBtnObserved) {
    formEl._addBtnObserved = true;
    const addBtnWrap = addBtn.parentElement;
    const _syncAddBtnWrap = () => {
      const formOpen = formEl.style.display && formEl.style.display !== 'none';
      addBtnWrap.style.display = formOpen ? 'none' : '';
    };
    new MutationObserver(_syncAddBtnWrap).observe(formEl, { attributes: true, attributeFilter: ['style'] });
    _syncAddBtnWrap();
  }

  function _openEmailSettings() {
    openSettings('email');
  }

  // Admin-managed routes: a caller who may not manage settings gets the empty
  // answer without asking (the server would refuse the request anyway).
  // Set when an admin-managed list was skipped only because the caller's
  // access was still unknown, so a later answer can fill it in.
  let adminListsSkippedWhileUnknown = false;
  const adminJson = async (url, empty) => {
    const isRestricted = typeof restricted === 'function' ? await restricted() : false;
    if (isRestricted) {
      if (!accessKnown()) adminListsSkippedWhileUnknown = true;
      return empty;
    }
    try {
      const r = await fetch(url, { credentials: 'same-origin' });
      if (!r.ok) {
        if (r.status !== 401 && r.status !== 403) {
          console.warn('[settings] unexpected response from ' + url + ': HTTP ' + r.status);
        }
        return empty;
      }
      return await r.json();
    } catch (e) {
      console.warn('[settings] network failure fetching ' + url, e);
      return empty;
    }
  };

  async function fetchAll() {
    const [apiRes, calRes, cardRes, contactsRes, emailAccountsRes, mcpRes, vaultRes, tokenRes, presetsRes] = await Promise.all([
      adminJson('/api/auth/integrations', { integrations: [] }),
      fetch('/api/calendar/config/accounts', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : { accounts: [] }).catch(() => ({ accounts: [] })),
      adminJson('/api/contacts/config', {}),
      adminJson('/api/contacts/list', { contacts: [], count: 0 }),
      fetch('/api/email/accounts', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : { accounts: [] }).catch(() => ({ accounts: [] })),
      adminJson('/api/mcp/servers', []),
      adminJson('/api/vault/config', {}),
      adminJson('/api/tokens', []),
      fetch('/api/auth/integrations/presets', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : { presets: {} }).catch(() => ({ presets: {} })),
    ]);
    const presets = presetsRes.presets || {};
    const items = [];
    // API integrations
    for (const intg of (apiRes.integrations || [])) {
      const meta = { ...(INTG_PRESET_FALLBACK[intg.preset] || {}), ...(presets[intg.preset] || {}) };
      const enabled = intg.enabled !== false;
      items.push({
        type: 'api',
        id: intg.id,
        name: intg.name || 'Unnamed',
        detail: intg.base_url || '',
        summary: meta.summary || (intg.preset ? 'API connector' : 'Custom API connection'),
        category: meta.category || 'Work',
        enabled,
        status: enabled ? 'Connected' : 'Disabled',
        statusTone: enabled ? 'ok' : 'muted',
        data: intg,
      });
    }
    // CalDAV — one card per account
    for (const acc of (calRes.accounts || [])) {
      items.push({ type: 'caldav', id: acc.id, name: acc.label || 'Calendar (CalDAV)', detail: acc.url, summary: 'Connected calendar account.', category: 'Productivity', enabled: true, status: 'Connected', statusTone: 'ok', data: acc });
    }
    // Contacts import first, then the optional CardDAV sync account.
    const contactCount = Number(contactsRes.count || (contactsRes.contacts || []).length || 0);
    if (contactCount > 0) {
      items.push({
        type: 'contacts',
        id: '__contacts__',
        name: 'Contacts Import',
        detail: `${contactCount} contact${contactCount === 1 ? '' : 's'}`,
        summary: 'Contacts imported from a file.',
        category: 'Productivity',
        enabled: true,
        status: 'Connected',
        statusTone: 'ok',
        data: contactsRes,
      });
    }
    if (cardRes.url) {
      items.push({
        type: 'carddav',
        id: '__carddav__',
        name: 'Contacts (CardDAV)',
        detail: cardRes.url,
        summary: 'Contact sync from a CardDAV address book.',
        category: 'Productivity',
        enabled: true,
        status: 'Connected',
        statusTone: 'ok',
        data: cardRes,
      });
    }
    // Email — one entry per EmailAccount row
    for (const acc of (emailAccountsRes.accounts || [])) {
      const label = acc.name + (acc.is_default ? ' (default)' : '');
      const detail = [acc.from_address || acc.imap_user, acc.imap_host].filter(Boolean).join(' — ');
      const enabled = acc.enabled !== false;
      items.push({ type: 'email', id: acc.id, name: label, detail, summary: 'Mailbox connection for reading and sending.', category: 'Communication', enabled, status: enabled ? 'Connected' : 'Disabled', statusTone: enabled ? 'ok' : 'muted', data: acc });
    }
    // MCP servers
    const mcpList = Array.isArray(mcpRes) ? mcpRes : (mcpRes.servers || []);
    for (const srv of mcpList) {
      const statusText = srv.needs_oauth ? 'needs auth' : srv.status === 'connected' ? `${srv.enabled_tool_count}/${srv.tool_count} tools` : srv.status === 'error' ? 'error' : 'disconnected';
      let status = 'Configured';
      let statusTone = 'muted';
      if (srv.needs_oauth) { status = 'Needs auth'; statusTone = 'warn'; }
      else if (srv.status === 'error') { status = 'Error'; statusTone = 'error'; }
      else if (srv.status === 'connected') { status = 'Connected'; statusTone = 'ok'; }
      if (srv.is_enabled === false) { status = 'Disabled'; statusTone = 'muted'; }
      items.push({ type: 'mcp', id: srv.id || srv.name, name: srv.name || 'MCP Server', detail: statusText, summary: 'Tools exposed to the agent over MCP.', category: 'Work', enabled: srv.is_enabled !== false, status, statusTone, data: srv });
    }
    for (const tok of (Array.isArray(tokenRes) ? tokenRes : [])) {
      const scopes = tok.scopes || [];
      const lowerName = (tok.name || '').toLowerCase();
      let agentType = null;
      if (lowerName.startsWith('claude agent')) agentType = 'claude';
      else if (lowerName.startsWith('codex agent')) agentType = 'codex';
      else if (scopes.some(s => String(s || '').startsWith('todos:') || String(s || '').startsWith('email:') || String(s || '').startsWith('documents:'))) {
        // Legacy / un-prefixed scoped tokens fall back to Codex for backwards compat.
        agentType = 'codex';
      }
      if (!agentType) continue;
      const detail = `${tok.token_prefix || 'token'}... - ${scopes.join(', ') || 'chat'}`;
      items.push({ type: agentType, id: tok.id, name: tok.name || (agentType === 'claude' ? 'Claude Agent' : 'Codex Agent'), detail, summary: 'Scoped access token for an external agent.', category: 'AI Agents', enabled: true, status: 'Connected', statusTone: 'ok', data: tok });
    }
    // Vaultwarden removed as an integration option.
    return { items, presets };
  }

  let _galleryQuery = '';
  let _galleryCategory = 'all';

  function renderConnectedCard(item) {
    const statusTone = item.statusTone || (item.enabled ? 'ok' : 'muted');
    const status = item.status || (item.enabled ? 'Connected' : 'Disabled');
    const category = item.category || (INTG_TYPES[item.type]?.label || 'Connector');
    const search = [item.name, item.summary, item.detail, category, status].filter(Boolean).join(' ').toLowerCase();
    const logoKey = item.type === 'api' ? (item.data?.preset || 'api') : item.type;
    const removeBtn = item.removable === false ? '' : `<button class="intg-del-btn" data-intg-id="${esc(item.id)}" data-intg-type="${esc(item.type)}" data-intg-name="${esc(item.name)}" title="Remove" aria-label="Remove ${esc(item.name)}">
          <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
        </button>`;
    return `<article class="intg-card intg-tile" role="button" tabindex="0" data-intg-id="${esc(item.id)}" data-intg-type="${esc(item.type)}" data-intg-category="${esc(category)}" data-intg-search="${esc(search)}" title="Click to manage">
      <div class="intg-tile-top">
        <span class="intg-logo">${intgLogo(logoKey)}</span>
        <div class="intg-tile-title"><div class="intg-name">${esc(item.name)}</div><div class="intg-cat">${esc(category)}</div></div>
        ${removeBtn}
      </div>
      <p class="intg-summary">${esc(item.summary || '')}</p>
      <div class="intg-tile-foot">
        <span class="intg-status intg-status-${esc(statusTone)}"><span class="intg-status-dot"></span>${esc(status)}</span>
        <span class="intg-manage">Manage<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
      </div>
    </article>`;
  }

  function renderAvailableCard(entry) {
    const admin = !!window._isAdmin;
    const search = [entry.name, entry.summary, entry.category, entry.preset, entry.type].filter(Boolean).join(' ').toLowerCase();
    const logoKey = entry.logo || (entry.type === 'api' ? (entry.preset || 'api') : entry.type);
    return `<article class="intg-card intg-tile intg-tile-available${admin ? '' : ' intg-tile-locked'}" role="${admin ? 'button' : 'group'}" tabindex="${admin ? '0' : '-1'}" data-intg-add="1" data-intg-type="${esc(entry.type)}" data-intg-preset="${esc(entry.preset || '')}" data-intg-category="${esc(entry.category)}" data-intg-search="${esc(search)}">
      <div class="intg-tile-top">
        <span class="intg-logo">${intgLogo(logoKey)}</span>
        <div class="intg-tile-title"><div class="intg-name">${esc(entry.name)}</div><div class="intg-cat">${esc(entry.category)}</div></div>
      </div>
      <p class="intg-summary">${esc(entry.summary)}</p>
      <div class="intg-tile-foot">
        <span class="intg-status intg-status-muted">${admin ? 'Available' : 'Admin only'}</span>
        <span class="intg-connect">${admin ? 'Connect' : 'Locked'}<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg></span>
      </div>
    </article>`;
  }

  function _catalogEntries(items, presets) {
    const connectedPresets = new Set();
    const connectedNames = new Set();
    const connectedTypes = new Set();
    let connectedGmail = false;
    for (const item of items) {
      connectedTypes.add(item.type);
      if (item.name) connectedNames.add(String(item.name).trim().toLowerCase());
      if (item.type === 'api' && item.data?.preset) connectedPresets.add(item.data.preset);
      if (item.type === 'email') {
        const acc = item.data || {};
        if (acc.oauth_provider === 'google' || String(acc.from_address || '').toLowerCase().endsWith('@gmail.com')) connectedGmail = true;
      }
    }
    const entries = [];
    for (const [key, p] of Object.entries(presets)) {
      if (INTG_HIDDEN_PRESETS.has(key)) continue;
      const name = p.name || key;
      if (connectedPresets.has(key) || connectedNames.has(name.trim().toLowerCase())) continue;
      const meta = { ...(INTG_PRESET_FALLBACK[key] || {}), ...p };
      entries.push({ type: 'api', preset: key, name, category: meta.category || 'Work', summary: meta.summary || 'Connect an API service.' });
    }
    entries.push({ type: 'api', preset: '', name: 'Custom API', category: 'Work', summary: 'Connect any HTTP service with a base URL and key.' });
    for (const entry of INTG_NATIVE_CATALOG) {
      if (entry.type === 'carddav' && connectedTypes.has('carddav')) continue;
      if (entry.preset === 'gmail' && connectedGmail) continue;
      entries.push({ ...entry });
    }
    for (const entry of INTG_MCP_CATALOG) {
      if (connectedNames.has(entry.name.trim().toLowerCase())) continue;
      entries.push({ ...entry });
    }
    return entries;
  }

  function _galleryCategories(items, catalog) {
    const found = new Set();
    for (const item of items) if (item.category) found.add(item.category);
    for (const entry of catalog) if (entry.category) found.add(entry.category);
    const ordered = INTG_CATEGORY_ORDER.filter(c => found.has(c));
    const rest = [...found].filter(c => !INTG_CATEGORY_ORDER.includes(c)).sort();
    return ['all', ...ordered, ...rest];
  }

  function _applyGalleryFilter() {
    const q = _galleryQuery.trim().toLowerCase();
    const filtering = !!q || _galleryCategory !== 'all';
    let anyVisible = false;
    listEl.querySelectorAll('[data-intg-search]').forEach(card => {
      const matchesQuery = !q || (card.dataset.intgSearch || '').includes(q);
      const matchesCategory = _galleryCategory === 'all' || card.dataset.intgCategory === _galleryCategory;
      card.hidden = !(matchesQuery && matchesCategory);
    });
    listEl.querySelectorAll('.intg-section').forEach(section => {
      const cards = [...section.querySelectorAll('[data-intg-search]')];
      const visible = cards.some(card => !card.hidden);
      if (cards.length === 0) {
        section.hidden = filtering;
        if (!filtering) anyVisible = true;
      } else {
        section.hidden = !visible;
        if (visible) anyVisible = true;
      }
    });
    const noResults = listEl.querySelector('.intg-no-results');
    if (noResults) noResults.hidden = !filtering || anyVisible;
  }

  // Only the newest render may touch the list: an older, slower response
  // (an overlapping refresh) must not replace what a newer one showed.
  let renderSeq = 0;
  let latestRender = Promise.resolve();
  function renderList() {
    const seq = ++renderSeq;
    latestRender = renderListNow(seq);
    return latestRender;
  }

  async function renderListNow(seq) {
    const { items, presets } = await fetchAll();
    if (seq !== renderSeq) return latestRender;
    const catalog = _catalogEntries(items, presets);
    let waStatus = null;
    try {
      const wr = await fetch('/api/whatsapp/status', { credentials: 'same-origin' });
      if (wr.ok) waStatus = await wr.json();
    } catch (_) {}
    const waConnected = !!(waStatus && (waStatus.connected || waStatus.connection === 'connected'));
    if (waConnected) {
      const me = waStatus.me;
      const identity = typeof me === 'string' ? me : (me && (me.name || me.id)) || '';
      items.push({ type: 'whatsapp', id: 'whatsapp', name: 'WhatsApp', summary: identity || 'Linked account ready.', category: 'Communication', enabled: true, status: 'Connected', statusTone: 'ok', removable: false });
    } else {
      catalog.push({ type: 'whatsapp', name: 'WhatsApp', category: 'Communication', summary: 'Connect your personal WhatsApp account by scanning a QR code.' });
    }
    if (seq !== renderSeq) return latestRender;
    const categories = _galleryCategories(items, catalog);
    const noticeHtml = integrationNotice ? `
      <div class="intg-followup-note" style="display:flex;align-items:center;gap:8px;padding:8px 10px;margin-bottom:8px;border:1px solid color-mix(in srgb, var(--accent, var(--red)) 35%, transparent);border-left:3px solid var(--accent, var(--red));border-radius:5px;background:color-mix(in srgb, var(--accent, var(--red)) 8%, transparent);font-size:11px;">
        <span style="flex:1;line-height:1.35">${integrationNotice}</span>
        <button type="button" class="admin-btn-sm intg-open-email-settings" style="white-space:nowrap;">Email settings</button>
      </div>` : '';
    const connectedHtml = items.length
      ? items.map(renderConnectedCard).join('')
      : '<div class="intg-section-empty">Nothing connected yet. Pick a connector below to get started.</div>';
    const catalogHtml = catalog.length
      ? catalog.map(renderAvailableCard).join('')
      : '<div class="intg-section-empty">Every connector in the catalog is connected.</div>';
    listEl.innerHTML = `${noticeHtml}
      <div class="intg-gallery-toolbar">
        <label class="intg-search">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
          <input id="intg-gallery-search" type="search" placeholder="Search connectors" autocomplete="off" value="${esc(_galleryQuery)}">
        </label>
        <div class="intg-filter-row" role="tablist" aria-label="Connector categories">
          ${categories.map(c => `<button type="button" class="intg-filter${c === _galleryCategory ? ' active' : ''}" data-cat="${esc(c)}" role="tab" aria-selected="${c === _galleryCategory ? 'true' : 'false'}">${esc(c === 'all' ? 'All' : c)}</button>`).join('')}
        </div>
      </div>
      <section class="intg-section" data-intg-section="connected">
        <div class="intg-section-head"><h3>Connected</h3><span>${items.length}</span></div>
        <div class="intg-grid">${connectedHtml}</div>
      </section>
      <section class="intg-section" data-intg-section="available">
        <div class="intg-section-head"><h3>Available</h3><span>${catalog.length} connector${catalog.length === 1 ? '' : 's'}</span></div>
        <div class="intg-grid">${catalogHtml}</div>
      </section>
      <div class="intg-no-results" hidden>No connectors match that search.</div>`;
    listEl.querySelector('.intg-open-email-settings')?.addEventListener('click', (e) => {
      e.stopPropagation();
      _openEmailSettings();
    });
    const searchInput = el('intg-gallery-search');
    searchInput?.addEventListener('input', () => {
      _galleryQuery = searchInput.value;
      _applyGalleryFilter();
    });
    listEl.querySelectorAll('.intg-filter').forEach(btn => {
      btn.addEventListener('click', () => {
        _galleryCategory = btn.dataset.cat || 'all';
        listEl.querySelectorAll('.intg-filter').forEach(b => {
          const active = b === btn;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        _applyGalleryFilter();
      });
    });
    listEl.querySelectorAll('.intg-card[data-intg-id]').forEach(card => {
      const openCard = () => {
        const type = card.dataset.intgType;
        const id = card.dataset.intgId;
        listEl.querySelectorAll('.intg-card.intg-card-active').forEach(c => c.classList.remove('intg-card-active'));
        card.classList.add('intg-card-active');
        showForm(type, id);
        setTimeout(() => formEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' }), 120);
      };
      card.addEventListener('click', (e) => {
        if (e.target.closest('.intg-del-btn')) return;
        openCard();
      });
      card.addEventListener('keydown', (e) => {
        if (e.target.closest('.intg-del-btn')) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openCard();
        }
      });
    });
    listEl.querySelectorAll('.intg-del-btn').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const intgName = btn.dataset.intgName || 'this integration';
        if (!await window.styledConfirm(`Remove "${intgName}"?`, { confirmText: 'Remove', danger: true })) return;
        const type = btn.dataset.intgType;
        const id = btn.dataset.intgId;
        try {
          if (type === 'api') await fetch(`/api/auth/integrations/${id}`, { method: 'DELETE', credentials: 'same-origin' });
          else if (type === 'caldav') await fetch(`/api/calendar/config/accounts/${id}`, { method: 'DELETE', credentials: 'same-origin' });
          else if (type === 'contacts') {
            await fetch('/api/contacts/clear', { method: 'DELETE', credentials: 'same-origin' });
          }
          else if (type === 'carddav') {
            await fetch('/api/contacts/config', { method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ carddav_url: '', carddav_username: '', carddav_password: '' }) });
          }
          else if (type === 'email') await fetch(`/api/email/accounts/${id}`, { method: 'DELETE', credentials: 'same-origin' });
          else if (type === 'mcp') await fetch(`/api/mcp/servers/${id}`, { method: 'DELETE', credentials: 'same-origin' });
          else if (type === 'codex' || type === 'claude') await fetch(`/api/tokens/${id}`, { method: 'DELETE', credentials: 'same-origin' });
          else if (type === 'vault') await fetch('/api/vault/logout', { method: 'POST', credentials: 'same-origin' });
        } catch (_) {}
        closeForm();
        await renderList();
        notifyIntegrationsChanged();
      });
    });
    listEl.querySelectorAll('[data-intg-add]').forEach(card => {
      const addCard = () => {
        if (!window._isAdmin) return;
        const type = card.dataset.intgType;
        const preset = card.dataset.intgPreset || undefined;
        showForm(type, 'new', preset);
        setTimeout(() => formEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' }), 120);
      };
      card.addEventListener('click', addCard);
      card.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          addCard();
        }
      });
    });
    _applyGalleryFilter();
  }

  function closeForm() {
    formEl.style.display = 'none';
    formEl.innerHTML = '';
    listEl.querySelectorAll('.intg-card.intg-card-active').forEach(c => c.classList.remove('intg-card-active'));
    if (addBtn && addBtn.parentElement && addBtn.parentElement.style.display !== 'none') {
      addBtn.focus();
    }
  }

  async function showForm(type, editId, presetKey) {
    formEl.style.display = '';
    const ctx = { formEl, renderList, setNotice, closeForm };
    if (type === 'api') await showApiForm(ctx, editId, presetKey);
    else if (type === 'caldav') await showCalDavForm(ctx, editId);
    else if (type === 'contacts' || type === 'carddav') await showCardDavForm(ctx);
    else if (type === 'email') await showEmailForm(ctx, editId);
    else if (type === 'mcp') await showMcpForm(ctx, editId);
    else if (type === 'codex') await showAgentForm(ctx, 'codex', editId);
    else if (type === 'claude') await showAgentForm(ctx, 'claude', editId);
    else if (type === 'vault') await showVaultForm(ctx);

    const first = formEl.querySelector('input:not([type="hidden"]):not([tabindex="-1"]), select:not([tabindex="-1"]), button:not([tabindex="-1"])');
    if (first && typeof first.focus === 'function') {
      first.focus();
    }
  }

  // ── Add button now drops a type-picker menu directly anchored to itself ──
  if (addBtn) {
    const _typeOptions = [
      ['api', 'API Service'],
      ['caldav', 'CalDAV Calendar'],
      ['claude', 'Claude Agent'],
      ['codex', 'Codex Agent'],
      ['carddav', 'Contacts (CardDAV)'],
      ['contacts', 'Contacts Import'],
      ['email', 'Email (IMAP/SMTP)'],
      ['mcp', 'MCP Tool Server'],
    ];
    const _iconFor = (k) => (INTG_TYPES[k]?.icon || '').replace(/width="14"/, 'width="16"').replace(/height="14"/, 'height="16"');
    const _rowsHtml = _typeOptions.map(([k, label]) => `<button type="button" role="menuitem" class="uf-type-option" data-value="${k}" style="display:flex;align-items:center;gap:10px;width:100%;padding:8px 10px;background:transparent;border:0;color:var(--fg);font:inherit;cursor:pointer;text-align:left;"><span style="display:inline-flex;color:var(--accent, var(--red));flex-shrink:0;">${_iconFor(k)}</span><span>${esc(label)}</span></button>`).join('');

    // Anchor wrapper so the absolutely-positioned menu lands directly under
    // the add button. The button is the wrapper's only sibling.
    addBtn.setAttribute('aria-haspopup', 'menu');
    addBtn.setAttribute('aria-expanded', 'false');
    if (!addBtn.parentElement.classList.contains('uf-add-anchor')) {
      addBtn.parentElement.style.position = 'relative';
      addBtn.parentElement.classList.add('uf-add-anchor');
    }
    // Menu is created per open and removed on close. _closeMenu routes through
    // the bindMenuDismiss close() bound when the menu opens, so the outside-click
    // listener + Escape-stack entry are torn down alongside the node removal.
    let _menuEl = null;
    let _closeMenu = () => {};
    addBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (_menuEl) { _closeMenu(); return; }
      const menu = document.createElement('div');
      menu.className = 'uf-add-menu';
      menu.setAttribute('role', 'menu');
      menu.setAttribute('aria-label', 'Integration types');
      menu.innerHTML = _rowsHtml;
      menu.style.cssText = 'position:absolute;right:0;z-index:1000;background:var(--panel);border:1px solid var(--border);border-radius:6px;max-height:340px;overflow-y:auto;box-shadow:0 6px 18px rgba(0,0,0,0.25);min-width:220px;max-width:calc(100vw - 32px);';
      addBtn.parentElement.appendChild(menu);
      addBtn.setAttribute('aria-expanded', 'true');
      _menuEl = menu;
      // Drop-up when there isn't enough room below the button (modal near
      // the viewport bottom, mobile keyboard up, etc.).
      const tRect = addBtn.getBoundingClientRect();
      const mRect = menu.getBoundingClientRect();
      const below = window.innerHeight - tRect.bottom;
      const above = tRect.top;
      if (mRect.height > below && above > below) {
        menu.style.top = 'auto'; menu.style.bottom = 'calc(100% + 2px)';
      } else {
        menu.style.top = 'calc(100% + 2px)'; menu.style.bottom = 'auto';
      }
      const optionBtns = Array.from(menu.querySelectorAll('.uf-type-option'));
      if (optionBtns[0]) optionBtns[0].focus();
      menu.addEventListener('keydown', (ke) => {
        const idx = optionBtns.indexOf(document.activeElement);
        if (ke.key === 'ArrowDown') {
          ke.preventDefault();
          const next = (idx + 1) % optionBtns.length;
          optionBtns[next]?.focus();
        } else if (ke.key === 'ArrowUp') {
          ke.preventDefault();
          const prev = (idx - 1 + optionBtns.length) % optionBtns.length;
          optionBtns[prev]?.focus();
        }
      });
      optionBtns.forEach(btn => {
        btn.addEventListener('mouseenter', () => { btn.style.background = 'color-mix(in srgb, var(--fg) 8%, transparent)'; });
        btn.addEventListener('mouseleave', () => { btn.style.background = 'transparent'; });
        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          const k = btn.dataset.value;
          _closeMenu();
          formEl.style.display = '';
          showForm(k, 'new');
        });
      });
      _closeMenu = bindMenuDismiss(menu, () => {
        addBtn.setAttribute('aria-expanded', 'false');
        menu.remove();
        _menuEl = null;
      }, (ev) => !menu.contains(ev.target) && ev.target !== addBtn);
    });
  }

  _refreshForAccess = async () => {
    if (!adminListsSkippedWhileUnknown) return;
    adminListsSkippedWhileUnknown = false;
    // A caller who may not manage settings was shown exactly what they would
    // see now, so there is nothing to fetch for them.
    if (typeof restricted === 'function' && await restricted()) return;
    const active = listEl.querySelector('.intg-card.intg-card-active');
    const activeKey = active ? { type: active.dataset.intgType, id: active.dataset.intgId } : null;
    await renderList();
    if (!activeKey) return;
    const card = Array.from(listEl.querySelectorAll('.intg-card[data-intg-id]')).find(c => (
      c.dataset.intgType === activeKey.type && c.dataset.intgId === activeKey.id));
    if (card) card.classList.add('intg-card-active');
  };

  await renderList();
}
