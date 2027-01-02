// A chat starts with thousands of tokens of tools and instructions. A freshly
// launched model reads them here, so the first message does not wait for it.
import Storage from './storage.js';

// With web search off, a question about facts still gets the web tools, and
// llama.cpp cannot reuse a prompt whose tool list differs even at its end.
const TOOL_LISTS = ['What can you do?', "What's the capital of France?"];

const checked = id => (document.getElementById(id)?.checked ? 'true' : 'false');

/** The switches a chat message would be sent with now: they decide which tools the model is told about. */
function chatSwitches() {
  const mode = Storage.loadToggleState().mode === 'agent' ? 'agent' : 'chat';
  const fields = { mode, allow_bash: checked('bash-toggle') };
  if (mode === 'agent') fields.allow_web_search = checked('web-toggle');
  if (document.getElementById('rag-toggle')?.checked === false) fields.use_rag = 'false';
  const workspace = Storage.get(Storage.KEYS.WORKSPACE, '');
  if (workspace) fields.workspace = workspace;
  else if (Storage.get(Storage.KEYS.WORKSPACE_DISABLED, '') === '1') fields.workspace_off = 'true';
  return fields;
}

/** The system prompt names the time zone near its start, so the warm-up sends the same headers as a chat message. */
function timeZoneHeaders() {
  let name = '';
  try { name = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch {}
  return { 'X-Tz-Offset': String(-new Date().getTimezoneOffset()), 'X-Tz-Name': name };
}

const post = (url, fields) => fetch(url, { method: 'POST', credentials: 'same-origin', headers: timeZoneHeaders(), body: new URLSearchParams(fields) });

/** Wait until the model starts to answer: it has read the prompt then. The answer itself is not needed. */
async function untilFirstToken(response) {
  const reader = response.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let seen = '';
  for (let part = await reader.read(); !part.done; part = await reader.read()) {
    seen = (seen + decoder.decode(part.value, { stream: true })).slice(-4000);
    if (/"delta"\s*:\s*"[^"]/.test(seen)) break;
  }
  await reader.cancel();
}

/** Runs in a hidden chat that is deleted afterwards. Failing only means the first answer starts later. */
export async function warmFirstPrompt(endpointId, model) {
  let sid = '';
  try {
    const created = await post('/api/session', { name: 'Warm-up', endpoint_id: endpointId, model, incognito: 'true', skip_validation: 'true' });
    if (!created.ok) return;
    sid = (await created.json()).id;
    for (const message of TOOL_LISTS) {
      await untilFirstToken(await post('/api/chat_stream', { message, session: sid, warm_up: 'true', ...chatSwitches() }));
      await post(`/api/chat/stop/${encodeURIComponent(sid)}`, {});
    }
  } catch {
  } finally {
    if (sid) fetch(`/api/session/${encodeURIComponent(sid)}`, { method: 'DELETE', credentials: 'same-origin' }).catch(() => {});
  }
}
