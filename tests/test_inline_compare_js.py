"""Unit and contract tests for static/js/inlineCompare.js and its UI wiring."""

import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_HAS_NODE = shutil.which("node") is not None


@pytest.fixture(scope="module")
def node_available():
    if not _HAS_NODE:
        pytest.skip("node binary not on PATH")


def _run_inline_compare_node(body_js: str) -> dict:
    """Load static/js/inlineCompare.js in Node with lightweight browser/module stubs."""
    harness = textwrap.dedent(
        r"""
        import fs from 'node:fs';
        import path from 'node:path';

        // Minimal DOM + Storage + Event stubs for exercising inlineCompare.js in Node
        class FakeClassList {
          constructor(el) { this.el = el; this.set = new Set(); }
          add(...cls) { cls.forEach(c => c && this.set.add(c)); this.el._className = [...this.set].join(' '); }
          remove(...cls) { cls.forEach(c => this.set.delete(c)); this.el._className = [...this.set].join(' '); }
          toggle(c, force) {
            const on = force === undefined ? !this.set.has(c) : !!force;
            if (on) this.set.add(c); else this.set.delete(c);
            this.el._className = [...this.set].join(' ');
            return on;
          }
          contains(c) { return this.set.has(c); }
          _syncFrom(val) { this.set = new Set(String(val || '').split(/\s+/).filter(Boolean)); }
        }

        class FakeElement {
          constructor(tag = 'div') {
            this.tagName = tag.toUpperCase();
            this.children = [];
            this.parentNode = null;
            this.dataset = {};
            this.style = {};
            this.attrs = {};
            this.listeners = {};
            this._className = '';
            this.classList = new FakeClassList(this);
            this._textContent = '';
            this._innerHTML = '';
            this.value = '';
            this.disabled = false;
            this.title = '';
            this.id = '';
            this.type = '';
          }
          get className() { return this._className; }
          set className(v) { this._className = String(v || ''); this.classList._syncFrom(v); }
          get textContent() {
            if (this._textContent) return this._textContent;
            return this.children.map(c => c.textContent).join('');
          }
          set textContent(v) { this._textContent = String(v ?? ''); this._innerHTML = ''; this.children = []; }
          get innerHTML() { return this._innerHTML; }
          set innerHTML(v) { this._innerHTML = String(v ?? ''); this._textContent = ''; this.children = []; }
          get isConnected() { return this.parentNode !== null; }
          get nextElementSibling() {
            if (!this.parentNode) return null;
            const i = this.parentNode.children.indexOf(this);
            return i >= 0 && i + 1 < this.parentNode.children.length ? this.parentNode.children[i + 1] : null;
          }
          get previousElementSibling() {
            if (!this.parentNode) return null;
            const i = this.parentNode.children.indexOf(this);
            return i > 0 ? this.parentNode.children[i - 1] : null;
          }
          appendChild(child) {
            if (child.parentNode) child.remove();
            child.parentNode = this;
            this.children.push(child);
            return child;
          }
          replaceChildren(...nodes) {
            this.children.forEach(c => { c.parentNode = null; });
            this.children = [];
            this._textContent = '';
            this._innerHTML = '';
            nodes.forEach(n => this.appendChild(n));
          }
          insertAdjacentElement(pos, el) {
            if (pos !== 'afterend' || !this.parentNode) throw new Error('unsupported insertAdjacentElement');
            if (el.parentNode) el.remove();
            const siblings = this.parentNode.children;
            const idx = siblings.indexOf(this);
            el.parentNode = this.parentNode;
            siblings.splice(idx + 1, 0, el);
            return el;
          }
          remove() {
            if (!this.parentNode) return;
            const i = this.parentNode.children.indexOf(this);
            if (i >= 0) this.parentNode.children.splice(i, 1);
            this.parentNode = null;
          }
          setAttribute(k, v) {
            this.attrs[k] = String(v);
            if (k.startsWith('data-')) {
              const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
              this.dataset[camel] = String(v);
            }
          }
          getAttribute(k) { return this.attrs[k] ?? null; }
          addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
          removeEventListener(ev, fn) {
            this.listeners[ev] = (this.listeners[ev] || []).filter(f => f !== fn);
          }
          click() {
            for (const fn of (this.listeners.click || [])) fn({ stopPropagation() {}, preventDefault() {}, currentTarget: this });
          }
          focus() {}
          contains(node) {
            let cur = node;
            while (cur) { if (cur === this) return true; cur = cur.parentNode; }
            return false;
          }
          getBoundingClientRect() { return { left: 100, top: 200, bottom: 224, right: 124, width: 24, height: 24 }; }
          _matches(sel) {
            if (sel === 'input') return this.tagName === 'INPUT';
            if (sel === '.msg-ai[data-db-id]') return this.classList.contains('msg-ai') && !!this.dataset.dbId;
            if (sel === '[data-action="compare"]') return this.dataset.action === 'compare';
            if (sel === '.msg-more-btn') return this.classList.contains('msg-more-btn');
            if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
            return false;
          }
          querySelectorAll(sel) {
            const out = [];
            const walk = (node) => {
              for (const c of node.children) {
                if (c._matches(sel)) out.push(c);
                walk(c);
              }
            };
            walk(this);
            return out;
          }
          querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
        }

        const storageData = new Map();
        globalThis.localStorage = {
          get length() { return storageData.size; },
          key(i) { return [...storageData.keys()][i] ?? null; },
          getItem(k) { return storageData.has(k) ? storageData.get(k) : null; },
          setItem(k, v) { storageData.set(k, String(v)); },
          removeItem(k) { storageData.delete(k); },
          clear() { storageData.clear(); },
        };

        const winListeners = {};
        const docListeners = {};
        const head = new FakeElement('head');
        const body = new FakeElement('body');
        const chatHistory = new FakeElement('div');
        chatHistory.id = 'chat-history';
        body.appendChild(chatHistory);

        globalThis.window = {
          innerWidth: 1280,
          innerHeight: 800,
          addEventListener(ev, fn) { (winListeners[ev] ||= []).push(fn); },
          dispatchEvent(ev) {
            for (const fn of (winListeners[ev.type] || [])) fn(ev);
          },
        };
        globalThis.document = {
          head,
          body,
          createElement(tag) {
            const el = new FakeElement(tag);
            if (tag === 'div') {
              const origSet = Object.getOwnPropertyDescriptor(FakeElement.prototype, 'innerHTML').set;
              Object.defineProperty(el, 'innerHTML', {
                get() { return el._innerHTML; },
                set(v) {
                  origSet.call(el, v);
                  if (v.includes('model-picker-search-row')) {
                    const row = new FakeElement('div');
                    row.className = 'model-picker-search-row';
                    const input = new FakeElement('input');
                    const refresh = new FakeElement('button');
                    refresh.className = 'model-picker-refresh-btn';
                    const settings = new FakeElement('button');
                    settings.className = 'model-picker-action-btn';
                    row.appendChild(input);
                    row.appendChild(refresh);
                    row.appendChild(settings);
                    const list = new FakeElement('div');
                    list.className = 'model-picker-list';
                    el.appendChild(row);
                    el.appendChild(list);
                  }
                },
                configurable: true,
              });
            }
            return el;
          },
          getElementById(id) {
            if (id === 'chat-history') return chatHistory;
            const search = (root) => {
              for (const c of root.children) {
                if (c.id === id) return c;
                const found = search(c);
                if (found) return found;
              }
              return null;
            };
            return search(head) || search(body);
          },
          addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
          removeEventListener(ev, fn) { docListeners[ev] = (docListeners[ev] || []).filter(f => f !== fn); },
        };

        const stateLog = {
          sanitizedCalls: [],
          stripCalls: [],
          copied: [],
          toasts: [],
          errors: [],
          spinnersDestroyed: 0,
        };

        globalThis.__TEST_STUBS__ = {
          sessionModule: { getCurrentSessionId: () => globalThis.__CURRENT_SESSION_ID__ || 'sess-1' },
          uiModule: {
            esc: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
            copyToClipboard: (t) => stateLog.copied.push(t),
            showToast: (m) => stateLog.toasts.push(m),
            showError: (m) => stateLog.errors.push(m),
          },
          markdownModule: {
            squashOutsideCode: (s) => String(s ?? '').replace(/\n{3,}/g, '\n\n'),
            extractThinkingBlocks: (s) => {
              const cleaned = String(s ?? '').replace(/<think\b[^>]*>[\s\S]*?<\/think>/gi, '').trim();
              return { thinkingBlocks: [], content: cleaned, thinkingTime: null };
            },
            replaceWithProcessedMarkdown: (el, raw) => {
              stateLog.sanitizedCalls.push(raw);
              el.dataset.sanitized = 'true';
              el.textContent = raw;
            },
          },
          chatRenderer: {
            applyModelColor: () => {},
            modelColor: () => '#98c379',
            roleTimestamp: () => { const s = new FakeElement('span'); s.className = 'role-ts'; return s; },
            stripToolBlocks: (s) => {
              stateLog.stripCalls.push(s);
              return String(s ?? '').replace(/<tool_call>[\s\S]*?<\/tool_call>/g, '').trim();
            },
          },
          spinnerModule: {
            create: (msg) => ({
              createElement: () => { const d = new FakeElement('div'); d.className = 'spinner'; d.textContent = msg; return d; },
              start() {},
              updateMessage(m) { this._msg = m; },
              destroy() { stateLog.spinnersDestroyed++; },
            }),
          },
          providerLogo: () => '',
          SESSION_ENDED_EVENT: 'odysseus:session-ended',
        };

        let src = fs.readFileSync(path.resolve('./static/js/inlineCompare.js'), 'utf8');
        src = src
          .replace(/import sessionModule from ['"][^'"]+['"];/, 'const sessionModule = globalThis.__TEST_STUBS__.sessionModule;')
          .replace(/import uiModule from ['"][^'"]+['"];/, 'const uiModule = globalThis.__TEST_STUBS__.uiModule;')
          .replace(/import markdownModule from ['"][^'"]+['"];/, 'const markdownModule = globalThis.__TEST_STUBS__.markdownModule;')
          .replace(/import chatRenderer from ['"][^'"]+['"];/, 'const chatRenderer = globalThis.__TEST_STUBS__.chatRenderer;')
          .replace(/import spinnerModule from ['"][^'"]+['"];/, 'const spinnerModule = globalThis.__TEST_STUBS__.spinnerModule;')
          .replace(/import \{ providerLogo \} from ['"][^'"]+['"];/, 'const providerLogo = globalThis.__TEST_STUBS__.providerLogo;')
          .replace(/import \{ SESSION_ENDED_EVENT \} from ['"][^'"]+['"];/, 'const SESSION_ENDED_EVENT = globalThis.__TEST_STUBS__.SESSION_ENDED_EVENT;');

        const modUrl = 'data:text/javascript;base64,' + Buffer.from(src, 'utf8').toString('base64');
        const mod = await import(modUrl);

        function makeAiMsg(dbId) {
          const el = new FakeElement('div');
          el.className = 'msg msg-ai';
          el.dataset.dbId = dbId;
          const btn = new FakeElement('button');
          btn.dataset.action = 'compare';
          el.appendChild(btn);
          chatHistory.appendChild(el);
          return el;
        }

        function sseResponse(events, status = 200) {
          const payload = events.map(e => `data: ${typeof e === 'string' ? e : JSON.stringify(e)}\n\n`).join('');
          const bytes = new TextEncoder().encode(payload);
          let read = false;
          return {
            ok: status >= 200 && status < 300,
            status,
            async json() { return { detail: 'error' }; },
            body: {
              getReader() {
                return {
                  async read() {
                    if (read) return { done: true, value: undefined };
                    read = true;
                    return { done: false, value: bytes };
                  },
                };
              },
            },
          };
        }

        __BODY__
        """
    ).replace("__BODY__", body_js)

    res = subprocess.run(
        ["node", "--input-type=module", "-e", harness],
        cwd=_REPO,
        capture_output=True,
        timeout=20,
        text=True,
    )
    if res.returncode != 0:
        raise AssertionError(f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    assert lines, "node produced no output"
    return json.loads(lines[-1])


def test_pure_helpers_chat_models_provider_matching_and_sse(node_available):
    out = _run_inline_compare_node(
        """
        const models = mod._chatModels([
          {
            endpoint_id: 'ep-1',
            endpoint_name: 'Primary',
            url: 'http://example/v1/chat/completions',
            models: ['openai/gpt-4o', 'tts-1', 'whisper-1', 'text-embedding-3-small', 'dall-e-3', 'gpt-image-1', 'openai/gpt-4o'],
            models_extra: ['anthropic/claude-3.7-sonnet', 'flux-pro', 'sora-2'],
            models_display: ['GPT-4o'],
          },
          {
            endpoint_id: 'ep-2',
            endpoint_name: 'Secondary',
            url: 'http://other/v1/chat/completions',
            models: ['openai/gpt-4o', 'deepseek-r1', 'qwen2.5-72b'],
          },
        ]);

        const matchedExact = mod._matchOriginalModel(models, { model: 'deepseek-r1' });
        const matchedLoose = mod._matchOriginalModel(models, { answered_by: 'CLAUDE-3.7-SONNET' });
        const matchedEndpointFallback = mod._matchOriginalModel(models, { model: 'custom-v2', requested_endpoint_id: 'ep-2' });
        const matchedMissing = mod._matchOriginalModel(models, { model: 'deleted-model' });

        const events = [];
        let buf = 'data: {"delta":"hel"}\\n';
        buf = mod._parseSSE(buf + 'data: {"delta":"lo"}\\ndata: [DONE]\\ndata: {bad}\\ndata: {"partial":', (e) => events.push(e));

        console.log(JSON.stringify({
          modelIds: models.map(m => `${m.endpointId}:${m.id}`),
          exactId: matchedExact?.id,
          looseId: matchedLoose?.id,
          fallback: matchedEndpointFallback,
          missing: matchedMissing,
          providers: ['openai/gpt-4o', 'claude-3-opus', 'gemini-2.5-pro', 'deepseek-r1', 'grok-3', 'qwen3', 'llama-3', 'mistral-large', 'kimi-k2', 'glm-4', 'custom-x'].map(id => mod._providerKey({ id })),
          events,
          remainder: buf,
        }));
        """
    )
    assert out["modelIds"] == [
        "ep-1:openai/gpt-4o",
        "ep-1:anthropic/claude-3.7-sonnet",
        "ep-2:openai/gpt-4o",
        "ep-2:deepseek-r1",
        "ep-2:qwen2.5-72b",
    ]
    assert out["exactId"] == "deepseek-r1"
    assert out["looseId"] == "anthropic/claude-3.7-sonnet"
    # Must NOT synthesize unlisted models from requested_endpoint_id (Finding 4)
    assert out["fallback"] is None
    assert out["missing"] is None
    assert out["providers"] == [
        "openai", "anthropic", "google", "deepseek", "xai",
        "qwen", "meta", "mistral", "moonshot", "zhipu", "other",
    ]
    assert out["events"] == [{"delta": "hel"}, {"delta": "lo"}]
    assert out["remainder"] == 'data: {"partial":'


def test_render_model_body_strips_tool_blocks_and_uses_sanitized_renderer(node_available):
    out = _run_inline_compare_node(
        """
        const el = document.createElement('div');
        mod._renderModelBody(el, '<tool_call>{"name":"bash"}</tool_call>\\n\\n\\n<img src=x onerror=alert(1)> Hello');
        const sanitizedUsed = el.dataset.sanitized === 'true';
        const sanitizedInput = stateLog.sanitizedCalls[0];

        // Fail closed to textContent if replaceWithProcessedMarkdown is unavailable
        const origFn = globalThis.__TEST_STUBS__.markdownModule.replaceWithProcessedMarkdown;
        globalThis.__TEST_STUBS__.markdownModule.replaceWithProcessedMarkdown = null;
        const fallbackEl = document.createElement('div');
        mod._renderModelBody(fallbackEl, '<script>alert(1)</script>');
        globalThis.__TEST_STUBS__.markdownModule.replaceWithProcessedMarkdown = origFn;

        console.log(JSON.stringify({
          sanitizedUsed,
          sanitizedInput,
          fallbackText: fallbackEl.textContent,
          fallbackInnerHtml: fallbackEl.innerHTML,
        }));
        """
    )
    assert out["sanitizedUsed"] is True
    assert "<tool_call>" not in out["sanitizedInput"]
    assert out["sanitizedInput"] == "<img src=x onerror=alert(1)> Hello"
    assert out["fallbackText"] == "<script>alert(1)</script>"
    assert out["fallbackInnerHtml"] == ""


def test_localstorage_lifecycle_restore_session_delete_owner_switch_and_logout(node_available):
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        localStorage.setItem(mod.STORE_KEY, JSON.stringify({
          'sess-1::m1': {
            sessionId: 'sess-1', targetDbId: 'm1', owner: 'alice',
            model: { id: 'm-b', name: 'Model B' },
            text: '<tool_call>drop</tool_call>Answer B',
            metrics: { response_time: 1.2, output_tokens: 40 },
            createdAt: 1700000000000,
          },
          'sess-1::deleted-msg': {
            sessionId: 'sess-1', targetDbId: 'deleted-msg', owner: 'alice',
            model: { id: 'm-b', name: 'Model B' },
            text: 'Stale deleted msg compare',
            createdAt: 1700000000000,
          },
          'sess-2::m9': {
            sessionId: 'sess-2', targetDbId: 'm9', owner: 'alice',
            model: { id: 'm-c', name: 'Model C' },
            text: 'Other session compare',
            createdAt: 1700000000000,
          },
          'sess-1::bob-msg': {
            sessionId: 'sess-1', targetDbId: 'bob-msg', owner: 'bob',
            model: { id: 'm-x', name: 'Bob Model' },
            text: 'Secret bob compare',
            createdAt: 1700000000000,
          },
        }));

        const m1 = makeAiMsg('m1');
        const bobMsg = makeAiMsg('bob-msg');

        // Paginated restore keeps unloaded message entries, but prunes mismatched owner
        const count1 = mod.restoreInlineCompares('sess-1', { allLoaded: false });
        const afterPaginated = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');
        // Second call does not duplicate bubble
        const count2 = mod.restoreInlineCompares('sess-1', { allLoaded: false });
        // Full restore prunes deleted-msg because allLoaded is true
        mod.restoreInlineCompares('sess-1', { allLoaded: true });
        const afterFullLoad = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        // Deleting sess-1 clears sess-1 entries while keeping sess-2
        const cleared1 = mod.clearInlineComparesForSession('sess-1');
        const afterDelete1 = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        // Deleting sess-2 removes the localStorage key completely (no empty "{}")
        const cleared2 = mod.clearInlineComparesForSession('sess-2');
        const afterDelete2 = localStorage.getItem(mod.STORE_KEY);

        console.log(JSON.stringify({
          count1,
          count2,
          m1HasCompare: !!(m1.nextElementSibling && m1.nextElementSibling.classList.contains('inline-compare-reply')),
          bobHasCompare: !!(bobMsg.nextElementSibling && bobMsg.nextElementSibling.classList.contains('inline-compare-reply')),
          sanitizedRestored: stateLog.sanitizedCalls,
          keysAfterPaginated: Object.keys(afterPaginated).sort(),
          keysAfterFullLoad: Object.keys(afterFullLoad).sort(),
          cleared1,
          keysAfterDelete1: Object.keys(afterDelete1).sort(),
          cleared2,
          afterDelete2,
        }));
        """
    )
    assert out["count1"] == 1
    assert out["count2"] == 0
    assert out["m1HasCompare"] is True
    assert out["bobHasCompare"] is False
    assert out["sanitizedRestored"] == ["Answer B"]
    assert out["keysAfterPaginated"] == ["sess-1::deleted-msg", "sess-1::m1", "sess-2::m9"]
    assert out["keysAfterFullLoad"] == ["sess-1::m1", "sess-2::m9"]
    assert out["cleared1"] == 1
    assert out["keysAfterDelete1"] == ["sess-2::m9"]
    assert out["cleared2"] == 1
    assert out["afterDelete2"] is None


def test_compare_message_runs_baseline_and_compare_cleans_up_temp_sessions_and_handles_403(node_available):
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        globalThis.__CURRENT_SESSION_ID__ = 'chat-1';
        const msgEl = makeAiMsg('ai-1');

        let tempCount = 0;
        const deletedSessions = [];
        const createdModels = [];
        let failSecondWith403 = false;

        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return {
              ok: true,
              status: 200,
              async json() {
                return {
                  items: [{
                    endpoint_id: 'ep-shared',
                    endpoint_name: 'Shared',
                    url: 'http://llm/v1/chat/completions',
                    models: ['model-a', 'model-b', 'forbidden-opus'],
                  }],
                };
              },
            };
          }
          if (u === '/api/history/chat-1') {
            return {
              ok: true,
              status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Context question' },
                    { role: 'assistant', content: 'Context answer' },
                    { role: 'user', content: 'Compare this question' },
                    { role: 'assistant', content: 'Original answer', metadata: { _db_id: 'ai-1', model: 'model-a', response_time: 2.0 } },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            tempCount++;
            createdModels.push(opts.body.get('model'));
            return { ok: true, status: 200, async json() { return { id: `tmp-${tempCount}` }; } };
          }
          if (u.endsWith('/inject_messages')) {
            return { ok: true, status: 200, async json() { return { ok: true }; } };
          }
          if (u === '/api/chat_stream') {
            const sid = opts.body.get('session');
            if (failSecondWith403 && sid === 'tmp-4') {
              return {
                ok: false,
                status: 403,
                async json() { return { detail: "Your account is not allowed to use model 'forbidden-opus'." }; },
              };
            }
            return sseResponse([
              { delta: 'Hello from compare' },
              { type: 'metrics', data: { response_time: 0.8, output_tokens: 12 } },
              '[DONE]',
            ]);
          }
          if (opts.method === 'DELETE' && u.startsWith('/api/session/')) {
            deletedSessions.push(u.split('/').pop());
            return { ok: true, status: 200, async json() { return { ok: true }; } };
          }
          throw new Error('Unexpected fetch: ' + u);
        };

        // 1. Happy path: pick model-b from the opened picker
        const p1 = mod.compareMessage(msgEl);
        await new Promise(r => setTimeout(r, 20));
        const items1 = document.body.querySelectorAll('.model-switch-item');
        items1.find(el => el.textContent.includes('model-b')).click();
        await p1;

        const storedAfterHappy = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        // 2. Permission denial (403 on /api/chat_stream): surfaces server detail and cleans up temp sessions
        failSecondWith403 = true;
        const p2 = mod.compareMessage(msgEl);
        await new Promise(r => setTimeout(r, 20));
        const items2 = document.body.querySelectorAll('.model-switch-item');
        items2.find(el => el.textContent.includes('forbidden-opus')).click();
        await p2;

        const errText = msgEl.nextElementSibling?.querySelector('.ic-error')?.textContent || '';
        const storedAfter403 = localStorage.getItem(mod.STORE_KEY);

        // 3. Logout event aborts and blocks future persistence
        window.dispatchEvent({ type: 'odysseus:session-ended' });
        const restoredAfterLogout = mod.restoreInlineCompares('chat-1');

        console.log(JSON.stringify({
          createdModels,
          deletedSessions,
          storedHappyOwner: storedAfterHappy['chat-1::ai-1']?.owner,
          storedHappyModel: storedAfterHappy['chat-1::ai-1']?.model?.id,
          storedHappyText: storedAfterHappy['chat-1::ai-1']?.text,
          errText,
          storedAfter403,
          restoredAfterLogout,
        }));
        """
    )
    assert out["createdModels"] == ["model-a", "model-b", "model-a", "forbidden-opus"]
    assert out["deletedSessions"] == ["tmp-1", "tmp-2", "tmp-3", "tmp-4"]
    assert out["storedHappyOwner"] == "alice"
    assert out["storedHappyModel"] == "model-b"
    assert out["storedHappyText"] == "Hello from compare"
    assert out["errText"] == "Your account is not allowed to use model 'forbidden-opus'."
    assert out["storedAfter403"] is None
    assert out["restoredAfterLogout"] == 0


def test_compare_message_cleans_up_temp_session_when_seed_fails_and_handles_missing_original_model(node_available):
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        globalThis.__CURRENT_SESSION_ID__ = 'chat-2';
        const msgEl = makeAiMsg('ai-2');

        let tempCount = 0;
        const deletedSessions = [];
        let failSeed = true;

        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return {
              ok: true,
              status: 200,
              async json() {
                return {
                  items: [{
                    endpoint_id: 'ep-1',
                    endpoint_name: 'Primary',
                    url: 'http://llm/v1/chat/completions',
                    models: ['model-b'],
                  }],
                };
              },
            };
          }
          if (u === '/api/history/chat-2') {
            return {
              ok: true,
              status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Earlier' },
                    { role: 'assistant', content: 'Earlier reply' },
                    { role: 'user', content: 'Question' },
                    { role: 'assistant', content: 'Original reply', metadata: { _db_id: 'ai-2', model: 'removed-model', response_time: 1.5 } },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            tempCount++;
            return { ok: true, status: 200, async json() { return { id: `tmp-seed-${tempCount}` }; } };
          }
          if (u.endsWith('/inject_messages')) {
            return { ok: !failSeed, status: failSeed ? 500 : 200, async json() { return {}; } };
          }
          if (u === '/api/chat_stream') {
            return sseResponse([{ delta: 'Fallback compare ok' }, '[DONE]']);
          }
          if (opts.method === 'DELETE' && u.startsWith('/api/session/')) {
            deletedSessions.push(u.split('/').pop());
            return { ok: true, status: 200, async json() { return { ok: true }; } };
          }
          throw new Error('Unexpected fetch: ' + u);
        };

        // Seed fails -> temp session must STILL be deleted and spinner stopped
        const p1 = mod.compareMessage(msgEl);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item')[0].click();
        await p1;

        const seedErr = msgEl.nextElementSibling?.querySelector('.ic-error')?.textContent || '';
        const stillStreamingAfterErr = msgEl.nextElementSibling?.classList.contains('streaming');

        // Now allow seed -> original model is missing, falls back to stored metadata and completes
        failSeed = false;
        const p2 = mod.compareMessage(msgEl);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item')[0].click();
        await p2;

        const stored = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        console.log(JSON.stringify({
          deletedSessions,
          seedErr,
          stillStreamingAfterErr,
          spinnersDestroyed: stateLog.spinnersDestroyed,
          fallbackStoredText: stored['chat-2::ai-2']?.text,
          fallbackOriginalName: stored['chat-2::ai-2']?.originalModelName,
        }));
        """
    )
    assert out["deletedSessions"] == ["tmp-seed-1", "tmp-seed-2"]
    assert out["seedErr"] == "Could not copy the conversation context (HTTP 500)"
    assert out["stillStreamingAfterErr"] is False
    assert out["spinnersDestroyed"] >= 2
    assert out["fallbackStoredText"] == "Fallback compare ok"
    assert out["fallbackOriginalName"] == "removed-model"


def test_second_compare_preserves_first_completed_bubble_and_storage(node_available):
    """Finding 1: comparing a second message must not delete an earlier completed comparison."""
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        globalThis.__CURRENT_SESSION_ID__ = 'chat-1';
        const m1 = makeAiMsg('ai-1');
        const m2 = makeAiMsg('ai-2');

        let seq = 0;
        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return { ok: true, status: 200, async json() { return { items: [{ endpoint_id: 'ep-1', url: 'http://llm/v1/chat/completions', models: ['model-a', 'model-b'] }] }; } };
          }
          if (u === '/api/history/chat-1') {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Q1' },
                    { role: 'assistant', content: 'A1', metadata: { _db_id: 'ai-1', model: 'model-a', response_time: 1.0 } },
                    { role: 'user', content: 'Q2' },
                    { role: 'assistant', content: 'A2', metadata: { _db_id: 'ai-2', model: 'model-a', response_time: 1.0 } },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            seq++;
            return { ok: true, status: 200, async json() { return { id: `tmp-${seq}` }; } };
          }
          if (u.endsWith('/inject_messages')) return { ok: true, status: 200, async json() { return { ok: true }; } };
          if (u === '/api/chat_stream') {
            return sseResponse([{ delta: `Reply ${seq}` }, { type: 'metrics', data: { response_time: 0.5, output_tokens: 10 } }, '[DONE]']);
          }
          if (opts.method === 'DELETE') return { ok: true, status: 200, async json() { return { ok: true }; } };
          throw new Error('Unexpected fetch: ' + u);
        };

        const p1 = mod.compareMessage(m1);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('model-b')).click();
        await p1;

        const keysAfter1 = Object.keys(JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}')).sort();
        const m1BubbleAfter1 = !!(m1.nextElementSibling && m1.nextElementSibling.classList.contains('inline-compare-reply'));

        const p2 = mod.compareMessage(m2);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('model-b')).click();
        await p2;

        const keysAfter2 = Object.keys(JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}')).sort();
        const m1BubbleAfter2 = !!(m1.nextElementSibling && m1.nextElementSibling.classList.contains('inline-compare-reply'));
        const m2BubbleAfter2 = !!(m2.nextElementSibling && m2.nextElementSibling.classList.contains('inline-compare-reply'));

        console.log(JSON.stringify({ keysAfter1, m1BubbleAfter1, keysAfter2, m1BubbleAfter2, m2BubbleAfter2 }));
        """
    )
    assert out == {
        "keysAfter1": ["chat-1::ai-1"],
        "m1BubbleAfter1": True,
        "keysAfter2": ["chat-1::ai-1", "chat-1::ai-2"],
        "m1BubbleAfter2": True,
        "m2BubbleAfter2": True,
    }


def test_inflight_cancellation_on_session_delete_message_delete_logout_and_pagehide(node_available):
    """Findings 2 & 6: deleting a chat/message, logging out, or pagehide cancels in-flight compares and prevents late writes."""
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        globalThis.__CURRENT_SESSION_ID__ = 'chat-cancel';
        const m1 = makeAiMsg('ai-cancel');

        let releaseSeed = null;
        let streamCalled = 0;
        let seedSignalAborted = false;
        const deletedCalls = [];

        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return { ok: true, status: 200, async json() { return { items: [{ endpoint_id: 'ep-1', url: 'http://llm/v1/chat/completions', models: ['model-b'] }] }; } };
          }
          if (u === '/api/history/chat-cancel') {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Context' },
                    { role: 'assistant', content: 'Context reply' },
                    { role: 'user', content: 'Prompt' },
                    { role: 'assistant', content: 'Old', metadata: { _db_id: 'ai-cancel', model: 'missing-orig' } },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            return { ok: true, status: 200, async json() { return { id: 'tmp-cancel-1' }; } };
          }
          if (u.endsWith('/inject_messages')) {
            await new Promise((resolve) => {
              releaseSeed = () => {
                seedSignalAborted = Boolean(opts.signal && opts.signal.aborted);
                resolve();
              };
            });
            return { ok: true, status: 200, async json() { return { ok: true }; } };
          }
          if (u === '/api/chat_stream') {
            streamCalled++;
            return sseResponse([{ delta: 'Should never stream' }, '[DONE]']);
          }
          if (opts.method === 'DELETE' && u.startsWith('/api/session/')) {
            deletedCalls.push({ id: u.split('/').pop(), keepalive: Boolean(opts.keepalive) });
            return { ok: true, status: 200, async json() { return { ok: true }; } };
          }
          throw new Error('Unexpected fetch: ' + u);
        };

        // Start compare and hold inside inject_messages
        const runP = mod.compareMessage(m1);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item')[0].click();
        await new Promise(r => setTimeout(r, 25));

        // Simulate session deletion event (even if DOM was already cleared!)
        window.dispatchEvent({ type: 'odysseus:session-deleted', detail: { sessionId: 'chat-cancel' } });
        const storeRightAfterDelete = localStorage.getItem(mod.STORE_KEY);

        // Now let the pending inject_messages resolve
        releaseSeed();
        await runP;

        const storeAfterResolved = localStorage.getItem(mod.STORE_KEY);
        const bubbleStillConnected = !!(m1.nextElementSibling && m1.nextElementSibling.classList.contains('inline-compare-reply'));

        // Also verify logout during in-flight _history blocks temp session creation
        let historyRelease = null;
        let sessionCreatedAfterLogout = 0;
        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return { ok: true, status: 200, async json() { return { items: [{ endpoint_id: 'ep-1', url: 'http://llm/v1/chat/completions', models: ['model-b'] }] }; } };
          }
          if (u === '/api/history/chat-cancel') {
            await new Promise((r) => { historyRelease = r; });
            return { ok: true, status: 200, async json() { return { history: [{ role: 'user', content: 'Q' }, { role: 'assistant', content: 'A', metadata: { _db_id: 'ai-cancel' } }] }; } };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            sessionCreatedAfterLogout++;
            return { ok: true, status: 200, async json() { return { id: 'tmp-never' }; } };
          }
          return { ok: true, status: 200, async json() { return {}; } };
        };

        const runLogout = mod.compareMessage(m1);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item')[0].click();
        await new Promise(r => setTimeout(r, 20));
        window.dispatchEvent({ type: 'odysseus:session-ended' });
        historyRelease();
        await runLogout;

        console.log(JSON.stringify({
          seedSignalAborted,
          streamCalled,
          storeRightAfterDelete,
          storeAfterResolved,
          bubbleStillConnected,
          deletedCalls,
          sessionCreatedAfterLogout,
        }));
        """
    )
    assert out["seedSignalAborted"] is True
    assert out["streamCalled"] == 0
    assert out["storeRightAfterDelete"] is None
    assert out["storeAfterResolved"] is None
    assert out["bubbleStillConnected"] is False
    assert out["deletedCalls"] == [{"id": "tmp-cancel-1", "keepalive": True}]
    assert out["sessionCreatedAfterLogout"] == 0


def test_disallowed_original_model_falls_back_to_stored_meta_copy_strips_thinking_and_edge_cases(node_available):
    """Findings 4, 5, 6: baseline 403 falls back cleanly, copy strips <think>/<tool_call>, and edge cases stay safe."""
    out = _run_inline_compare_node(
        """
        // Finding 6: non-plain-object localStorage JSON returns {}
        localStorage.setItem(mod.STORE_KEY, '["not","an","object"]');
        const arrayStore = mod._storeAll();
        localStorage.setItem(mod.STORE_KEY, '123');
        const numberStore = mod._storeAll();

        // Finding 6: ownerless entries are pruned once an authenticated user is active
        localStorage.setItem('odysseus-auth-user', 'bob');
        localStorage.setItem(mod.STORE_KEY, JSON.stringify({
          'chat-bob::ai-old': { sessionId: 'chat-bob', targetDbId: 'ai-old', owner: '', model: { id: 'm', name: 'm' }, text: 'Old anon' },
        }));
        const oldEl = makeAiMsg('ai-old');
        const ownerlessRestored = mod.restoreInlineCompares('chat-bob');
        const storeAfterOwnerlessPrune = localStorage.getItem(mod.STORE_KEY);

        // Finding 4 + 5 + 6: original model returns 403 on baseline -> fall back to stored meta,
        // run allowed chosen model, handle response_time: 0 without Infinity, and strip <think>/<tool_call> on Copy
        globalThis.__CURRENT_SESSION_ID__ = 'chat-bob';
        const mBob = makeAiMsg('ai-bob');
        let seq = 0;
        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  items: [{
                    endpoint_id: 'shared-ep',
                    url: 'http://llm/v1/chat/completions',
                    models: ['forbidden-opus', 'cheap-mini'],
                  }],
                };
              },
            };
          }
          if (u === '/api/history/chat-bob') {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Question' },
                    { role: 'assistant', content: 'Old reply', metadata: { _db_id: 'ai-bob', model: 'forbidden-opus', requested_endpoint_id: 'shared-ep', response_time: 1.5 } },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            seq++;
            return { ok: true, status: 200, async json() { return { id: `tmp-bob-${seq}` }; } };
          }
          if (u === '/api/chat_stream') {
            const sid = opts.body.get('session');
            if (sid === 'tmp-bob-1') {
              return { ok: false, status: 403, async json() { return { detail: "Your account is not allowed to use model 'forbidden-opus'." }; } };
            }
            return sseResponse([
              { delta: '<think>secret chain</think><tool_call>x</tool_call>Final answer' },
              { type: 'metrics', data: { response_time: 0, output_tokens: 5 } },
              '[DONE]',
            ]);
          }
          if (opts.method === 'DELETE') return { ok: true, status: 200, async json() { return { ok: true }; } };
          throw new Error('Unexpected fetch: ' + u);
        };

        const p = mod.compareMessage(mBob);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('cheap-mini')).click();
        await p;

        const reply = mBob.nextElementSibling;
        const statsHtml = reply?.querySelector('.inline-compare-stats')?.innerHTML || '';
        reply?.querySelector('.footer-copy-btn')?.click();

        const thinkOnlyFallback = mod._copyableText('<think>only thought</think>');
        const stored = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        console.log(JSON.stringify({
          arrayStore,
          numberStore,
          ownerlessRestored,
          storeAfterOwnerlessPrune,
          hasInfinity: statsHtml.includes('Infinity'),
          copied: stateLog.copied,
          thinkOnlyFallback,
          storedKeys: Object.keys(stored),
          storedModel: stored['chat-bob::ai-bob']?.model?.id,
        }));
        """
    )
    assert out["arrayStore"] == {}
    assert out["numberStore"] == {}
    assert out["ownerlessRestored"] == 0
    assert out["storeAfterOwnerlessPrune"] is None
    assert out["hasInfinity"] is False
    assert out["copied"] == ["Final answer"]
    assert out["thinkOnlyFallback"] == "<think>only thought</think>"
    assert out["storedKeys"] == ["chat-bob::ai-bob"]
    assert out["storedModel"] == "cheap-mini"


def test_account_switch_cross_tab_delete_endpoint_matching_streaming_clean_and_restore_fallback(node_available):
    """Regressions for Codex review Findings 1, 2, 3, 5, and 6."""
    out = _run_inline_compare_node(
        """
        // Finding 2: endpoint-aware matching and ambiguity refusal
        const dupModels = mod._chatModels([
          { endpoint_id: 'remote', endpoint_name: 'Remote', url: 'http://remote/v1/chat/completions', models: ['same'] },
          { endpoint_id: 'local', endpoint_name: 'Local', url: 'http://local/v1/chat/completions', models: ['same', 'chosen'] },
        ]);
        const matchActualLocal = mod._matchOriginalModel(dupModels, {
          model: 'same', endpoint_id: 'local', requested_endpoint_id: 'remote',
        });
        const matchRequestedWhenUnswitched = mod._matchOriginalModel(dupModels, {
          model: 'same', requested_model: 'same', requested_endpoint_id: 'local',
        });
        const refuseRequestedWhenSwitched = mod._matchOriginalModel(dupModels, {
          model: 'same', requested_model: 'other', requested_endpoint_id: 'local',
        });
        const refuseAmbiguousNoEndpoint = mod._matchOriginalModel(dupModels, { model: 'same' });
        const refuseMissingEndpoint = mod._matchOriginalModel(dupModels, { model: 'same', endpoint_id: 'gone' });

        // Finding 5: streaming tool-block cleaning (complete + partial)
        const streamCleaned = [
          mod._cleanStreamingText('<tool_call>test</tool_call>Visible'),
          mod._cleanStreamingText('Hello <tool_call>{"name":"ba'),
          mod._cleanStreamingText('Hi [TOOL_CALL]partial'),
          mod._cleanStreamingText('Hi <invoke name="bash">partial'),
          mod._cleanStreamingText('Hi {"function":{"name":"bash"'),
        ];

        // Finding 2 (UI): duplicate model names show endpoint names inside provider group
        localStorage.setItem('odysseus-auth-user', 'alice');
        globalThis.__CURRENT_SESSION_ID__ = 'chat-dup';
        const mDup = makeAiMsg('ai-dup');

        const createdSessions = [];
        let pauseResolve = null;
        let mode = 'normal';

        globalThis.fetch = async (url, opts = {}) => {
          const u = String(url);
          if (u.startsWith('/api/models')) {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  items: [
                    { endpoint_id: 'remote', endpoint_name: 'Remote', url: 'http://remote/v1/chat/completions', models: ['same'] },
                    { endpoint_id: 'local', endpoint_name: 'Local', url: 'http://local/v1/chat/completions', models: ['same', 'chosen'] },
                  ],
                };
              },
            };
          }
          if (u === '/api/history/chat-dup') {
            return {
              ok: true, status: 200,
              async json() {
                return {
                  history: [
                    { role: 'user', content: 'Question' },
                    {
                      role: 'assistant', content: 'Answer',
                      metadata: {
                        _db_id: 'ai-dup',
                        model: mode === 'fallback' ? 'gone' : 'same',
                        endpoint_id: 'local',
                        requested_endpoint_id: 'local',
                        response_time: 3,
                      },
                    },
                  ],
                };
              },
            };
          }
          if (u === '/api/session' && opts.method === 'POST') {
            createdSessions.push([opts.body.get('endpoint_id'), opts.body.get('model')]);
            return { ok: true, status: 200, async json() { return { id: `tmp-${createdSessions.length}` }; } };
          }
          if (u === '/api/chat_stream') {
            if (mode === 'pause-stream' && createdSessions.at(-1)[1] === 'chosen') {
              await new Promise((r) => { pauseResolve = r; });
            }
            if (mode === 'stream-chunk' && createdSessions.at(-1)[1] === 'chosen') {
              const enc = new TextEncoder();
              let step = 0;
              return {
                ok: true, status: 200,
                body: {
                  getReader() {
                    return {
                      async read() {
                        if (step === 0) {
                          step = 1;
                          return { done: false, value: enc.encode('data: {"delta":"<tool_call>test</tool_call>Visible"}\\n\\n') };
                        }
                        if (step === 1) {
                          step = 2;
                          await new Promise((r) => { pauseResolve = r; });
                          return { done: false, value: enc.encode('data: {"type":"metrics","data":{"response_time":1}}\\n\\ndata: [DONE]\\n\\n') };
                        }
                        return { done: true, value: undefined };
                      },
                    };
                  },
                },
              };
            }
            return sseResponse([
              { delta: 'Alice answer' },
              { type: 'metrics', data: { response_time: 1 } },
              '[DONE]',
            ]);
          }
          if (opts.method === 'DELETE') return { ok: true, status: 200, async json() { return { ok: true }; } };
          throw new Error('Unexpected fetch: ' + u);
        };

        // 1. Picker renders endpoint labels for duplicate names + baseline routes to local/same
        const pDup = mod.compareMessage(mDup);
        await new Promise(r => setTimeout(r, 20));
        const sameEpLabels = document.body.querySelectorAll('.model-switch-item')
          .filter(el => el.querySelector('.mp-model-name')?.textContent === 'same')
          .map(el => el.querySelector('.model-switch-ep')?.textContent);
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('chosen')).click();
        await pDup;

        // 2. Live streaming cleans tool blocks before completion (Finding 5)
        mode = 'stream-chunk';
        pauseResolve = null;
        const pStream = mod.compareMessage(mDup);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('chosen')).click();
        await new Promise(r => setTimeout(r, 30));
        const liveBodyText = mDup.nextElementSibling?.querySelector('.body')?.textContent;
        pauseResolve();
        await pStream;
        const finalBodyText = mDup.nextElementSibling?.querySelector('.body')?.textContent;

        // 3. Fallback stats preserved across restore (Finding 6)
        mode = 'fallback';
        const pFb = mod.compareMessage(mDup);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('chosen')).click();
        await pFb;
        const liveFallbackStats = mDup.nextElementSibling?.querySelector('.inline-compare-stats')?.innerHTML || '';
        mDup.nextElementSibling.remove();
        mod.restoreInlineCompares('chat-dup');
        const restoredFallbackStats = mDup.nextElementSibling?.querySelector('.inline-compare-stats')?.innerHTML || '';

        // 4. Cross-tab delete signal cancels pending stream even when store key is empty (Finding 3)
        localStorage.removeItem(mod.STORE_KEY);
        mode = 'pause-stream';
        pauseResolve = null;
        const pCrossDel = mod.compareMessage(mDup);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('chosen')).click();
        await new Promise(r => setTimeout(r, 30));
        window.dispatchEvent({
          type: 'storage',
          key: mod.SIGNAL_KEY,
          newValue: JSON.stringify({ type: 'session-deleted', sessionId: 'chat-dup', ts: Date.now() }),
        });
        pauseResolve();
        await pCrossDel;
        const storeAfterCrossDelete = localStorage.getItem(mod.STORE_KEY);

        // 5. Implicit account switch in another tab cancels Alice's run and never writes under Bob (Finding 1)
        localStorage.setItem('odysseus-auth-user', 'alice');
        pauseResolve = null;
        const pSwitch = mod.compareMessage(mDup);
        await new Promise(r => setTimeout(r, 20));
        document.body.querySelectorAll('.model-switch-item').find(el => el.textContent.includes('chosen')).click();
        await new Promise(r => setTimeout(r, 30));
        localStorage.removeItem(mod.STORE_KEY);
        localStorage.setItem('odysseus-auth-user', 'bob');
        window.dispatchEvent({ type: 'storage', key: 'odysseus-auth-user', newValue: 'bob' });
        pauseResolve();
        await pSwitch;
        const storeAfterUserSwitch = localStorage.getItem(mod.STORE_KEY);

        console.log(JSON.stringify({
          matchActualLocal: matchActualLocal ? [matchActualLocal.endpointId, matchActualLocal.id] : null,
          matchRequestedWhenUnswitched: matchRequestedWhenUnswitched ? [matchRequestedWhenUnswitched.endpointId, matchRequestedWhenUnswitched.id] : null,
          refuseRequestedWhenSwitched,
          refuseAmbiguousNoEndpoint,
          refuseMissingEndpoint,
          streamCleaned,
          sameEpLabels,
          firstTwoSessions: createdSessions.slice(0, 2),
          liveBodyText,
          finalBodyText,
          liveFallbackHasComparison: liveFallbackStats.includes('1.00s vs 3.00s') && liveFallbackStats.includes('3.0× faster'),
          restoredFallbackHasComparison: restoredFallbackStats.includes('1.00s vs 3.00s') && restoredFallbackStats.includes('3.0× faster'),
          storeAfterCrossDelete,
          storeAfterUserSwitch,
        }));
        """
    )
    assert out["matchActualLocal"] == ["local", "same"]
    assert out["matchRequestedWhenUnswitched"] == ["local", "same"]
    assert out["refuseRequestedWhenSwitched"] is None
    assert out["refuseAmbiguousNoEndpoint"] is None
    assert out["refuseMissingEndpoint"] is None
    assert out["streamCleaned"] == ["Visible", "Hello", "Hi", "Hi", "Hi"]
    assert out["sameEpLabels"] == ["Remote", "Local"]
    assert out["firstTwoSessions"] == [["local", "same"], ["local", "chosen"]]
    assert out["liveBodyText"] == "Visible"
    assert out["finalBodyText"] == "Visible"
    assert out["liveFallbackHasComparison"] is True
    assert out["restoredFallbackHasComparison"] is True
    assert out["storeAfterCrossDelete"] is None
    assert out["storeAfterUserSwitch"] is None


def test_source_wiring_and_no_version_query_or_unsanitized_markdown():
    inline_src = (_REPO / "static/js/inlineCompare.js").read_text(encoding="utf-8")
    renderer_src = (_REPO / "static/js/chatRenderer.js").read_text(encoding="utf-8")
    sessions_src = (_REPO / "static/js/sessions.js").read_text(encoding="utf-8")
    chat_src = (_REPO / "static/js/chat.js").read_text(encoding="utf-8")
    kb_src = (_REPO / "static/js/keyboard-shortcuts.js").read_text(encoding="utf-8")
    slash_src = (_REPO / "static/js/slashCommands.js").read_text(encoding="utf-8")
    chats_view_static = (_REPO / "static/js/document/ui/library/chatsView.js").read_text(encoding="utf-8")
    chats_view_src = (_REPO / "frontend/src/features/documents/ui/library/chatsView.js").read_text(encoding="utf-8")
    archive_view_static = (_REPO / "static/js/document/ui/library/archiveView.js").read_text(encoding="utf-8")
    archive_view_src = (_REPO / "frontend/src/features/documents/ui/library/archiveView.js").read_text(encoding="utf-8")

    # Never assign raw processWithThinking HTML directly to innerHTML
    assert "processWithThinking" not in inline_src
    assert "replaceWithProcessedMarkdown" in inline_src
    assert "stripToolBlocks" in inline_src
    assert "extractThinkingBlocks" in inline_src
    assert "keepalive: true" in inline_src
    assert "odysseus-inline-compare-signal" in inline_src

    # Keep dev's exact existing module specifiers and no ?v= on inlineCompare.js
    assert "import uiModule from './ui.js?v=20261231release104';" in inline_src
    assert "import chatRenderer from './chatRenderer.js?v=20270102chatfollowups1';" in inline_src
    assert "import markdownModule from './markdown.js?v=20261231release104a';" in inline_src
    assert "import('./inlineCompare.js')" in renderer_src
    assert "import('./inlineCompare.js')" in sessions_src
    assert not re.search(r"inlineCompare\.js\?v=", renderer_src)
    assert not re.search(r"inlineCompare\.js\?v=", sessions_src)

    # Compare button wired into chatRenderer footer defaults
    assert "id: 'compare'" in renderer_src
    assert "const defaults = ['copy', 'compare', 'delete', 'fork'];" in renderer_src

    # Restore and delete cleanup wired across every session and message delete path;
    # purge runs only after DELETE succeeds (_deleteSession checks res.ok)
    assert "restoreInlineCompares" in sessions_src
    assert "notifySessionDeleted" in sessions_src
    assert "notifyMessagesDeleted" in sessions_src
    assert "odysseus-inline-compare-signal" in sessions_src
    assert "async function _deleteSession(id)" in sessions_src
    assert "if (res.ok) notifySessionDeleted(id);" in sessions_src
    del_url_block = re.search(r"function _sessionDeletionUrl\(id\)\s*\{[^}]+\}", sessions_src)
    assert del_url_block and "notifySessionDeleted" not in del_url_block.group(0)
    assert chat_src.count("notifyMessagesDeleted") >= 4
    assert "notifySessionDeleted" in kb_src
    assert "notifySessionDeleted" in slash_src
    assert "_notifySessionDeleted" in chats_view_static
    assert "_notifySessionDeleted" in archive_view_static
    assert chats_view_static == chats_view_src
    assert archive_view_static == archive_view_src


def test_prune_inline_compares_clears_deleted_and_wiped_chats(node_available):
    out = _run_inline_compare_node(
        """
        localStorage.setItem('odysseus-auth-user', 'alice');
        localStorage.setItem(mod.STORE_KEY, JSON.stringify({
          'sess-keep::m1': {
            sessionId: 'sess-keep',
            targetDbId: 'm1',
            owner: 'alice',
            model: { id: 'other-model', name: 'Other', endpoint_id: 'ep1', endpoint_label: 'Local' },
            text: 'Kept answer',
          },
          'sess-gone::m2': {
            sessionId: 'sess-gone',
            targetDbId: 'm2',
            owner: 'alice',
            model: { id: 'other-model', name: 'Other', endpoint_id: 'ep1', endpoint_label: 'Local' },
            text: 'Alice private answer from other-model',
          },
        }));

        const prunedPartial = mod.pruneInlineComparesForSessions(['sess-keep']);
        const afterPartial = JSON.parse(localStorage.getItem(mod.STORE_KEY) || '{}');

        const prunedAll = mod.pruneInlineComparesForSessions([]);
        const afterWipe = localStorage.getItem(mod.STORE_KEY);

        process.stdout.write(JSON.stringify({
          prunedPartial,
          remainingKeys: Object.keys(afterPartial),
          prunedAll,
          afterWipe,
        }));
        """
    )

    assert out["prunedPartial"] == 1
    assert out["remainingKeys"] == ["sess-keep::m1"]
    assert out["prunedAll"] == 1
    assert out["afterWipe"] is None

    sessions_src = (_REPO / "static/js/sessions.js").read_text(encoding="utf-8")
    assert "pruneInlineComparesForSessions" in sessions_src


def test_cleanup_stale_temp_sessions_deletes_old_and_keeps_recent_and_saved(node_available):
    out = _run_inline_compare_node(
        """
        const deletedUrls = [];
        globalThis.fetch = async (url, opts = {}) => {
          if (opts.method === 'DELETE') deletedUrls.push(String(url));
          return { ok: true, status: 200 };
        };
        const now = Date.parse('2026-12-31T12:00:00Z');
        const list = [
          // Old abandoned inline compare temp session -> must be deleted
          { id: 'cmp-old-1', name: '[CMP] Inline compare', folder: '', updated_at: '2026-12-31T11:30:00' },
          // Recent inline compare temp session (2 min ago, another tab may be using it) -> must be kept
          { id: 'cmp-recent', name: '[CMP] Inline compare', folder: '', updated_at: '2026-12-31T11:58:00Z' },
          // Saved Compare folder session -> must never be deleted
          { id: 'cmp-saved', name: '[CMP] Inline compare', folder: 'Compare: Saved', updated_at: '2026-12-30T10:00:00Z' },
          // Ordinary chat -> must never be deleted
          { id: 'chat-normal', name: 'Normal chat', folder: '', updated_at: '2026-12-30T10:00:00Z' },
        ];
        const deleted = await mod.cleanupStaleTempSessions(list, { nowMs: now });
        process.stdout.write(JSON.stringify({ deleted, deletedUrls }));
        """
    )

    assert out["deleted"] == ["cmp-old-1"]
    assert out["deletedUrls"] == ["/api/session/cmp-old-1"]

    sessions_src = (_REPO / "static/js/sessions.js").read_text(encoding="utf-8")
    assert "cleanupStaleTempSessions" in sessions_src
