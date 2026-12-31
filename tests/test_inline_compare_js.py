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
          toasts: [],
          errors: [],
          spinnersDestroyed: 0,
        };

        globalThis.__TEST_STUBS__ = {
          sessionModule: { getCurrentSessionId: () => globalThis.__CURRENT_SESSION_ID__ || 'sess-1' },
          uiModule: {
            esc: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
            copyToClipboard: () => {},
            showToast: (m) => stateLog.toasts.push(m),
            showError: (m) => stateLog.errors.push(m),
          },
          markdownModule: {
            squashOutsideCode: (s) => String(s ?? '').replace(/\n{3,}/g, '\n\n'),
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
    assert out["fallback"] == {
        "id": "custom-v2",
        "name": "custom-v2",
        "url": "http://other/v1/chat/completions",
        "endpointId": "ep-2",
        "endpointName": "Secondary",
    }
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
    assert out["seedErr"] == "Could not copy the conversation context"
    assert out["stillStreamingAfterErr"] is False
    assert out["spinnersDestroyed"] >= 2
    assert out["fallbackStoredText"] == "Fallback compare ok"
    assert out["fallbackOriginalName"] == "removed-model"


def test_source_wiring_and_no_version_query_or_unsanitized_markdown():
    inline_src = (_REPO / "static/js/inlineCompare.js").read_text(encoding="utf-8")
    renderer_src = (_REPO / "static/js/chatRenderer.js").read_text(encoding="utf-8")
    sessions_src = (_REPO / "static/js/sessions.js").read_text(encoding="utf-8")

    # Never assign raw processWithThinking HTML directly to innerHTML
    assert "processWithThinking" not in inline_src
    assert "replaceWithProcessedMarkdown" in inline_src
    assert "stripToolBlocks" in inline_src

    # Keep dev's exact existing module specifiers and no ?v= on inlineCompare.js
    assert "import uiModule from './ui.js?v=20260916largetoolscroll1';" in inline_src
    assert "import chatRenderer from './chatRenderer.js?v=20260914metricssummary1';" in inline_src
    assert "import markdownModule from './markdown.js';" in inline_src
    assert "import('./inlineCompare.js')" in renderer_src
    assert "import('./inlineCompare.js')" in sessions_src
    assert not re.search(r"inlineCompare\.js\?v=", renderer_src)
    assert not re.search(r"inlineCompare\.js\?v=", sessions_src)

    # Compare button wired into chatRenderer footer defaults
    assert "id: 'compare'" in renderer_src
    assert "const defaults = ['copy', 'compare', 'delete', 'fork'];" in renderer_src

    # Restore and delete cleanup wired into sessions.js
    assert "restoreInlineCompares" in sessions_src
    assert "_purgeInlineComparesForSession" in sessions_src
