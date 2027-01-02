import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

// Execute the production browser entry functions with local network/session
// adapters. These are behavioral DOM tests, not assertions about source text.
const renderer = await readFile(new URL('../static/js/chatRenderer.js', import.meta.url), 'utf8');
const chat = await readFile(new URL('../static/js/chat.js', import.meta.url), 'utf8');
const cards = renderer.slice(renderer.indexOf('export function removeAskUserCards('),
  renderer.indexOf('export function addMessage(')).replaceAll('export function', 'function');
const buildFollowups = renderer.slice(renderer.indexOf('export function buildFollowups('), renderer.indexOf('\n/**\n * Build a compact image-results gallery')).replace('export ', '');
const addMessage = renderer.slice(renderer.indexOf('export function addMessage('), renderer.indexOf('\nconst chatRenderer =')).replace('export ', '');
const linkifyEmail = renderer.slice(renderer.indexOf('function _linkifyEmailReferencesInHtml('), renderer.indexOf('export function linkifyEmailReferences'));
const toolHasEmail = renderer.slice(renderer.indexOf('function _toolHasEmailResults('), renderer.indexOf('export function toolDisplayInfo('));
const detach = chat.slice(chat.indexOf('function _cancelResumedStream('), chat.indexOf('/** Check if an SSE reader'))
  + chat.slice(chat.indexOf('export function detachCurrentStream('),
  chat.indexOf('// _notifyStreamComplete and _insertStreamDoneToast')).replace('export ', '');
const resume = chat.slice(chat.indexOf('export async function resumeStream('), chat.indexOf('\n  /**\n   * Check for background streams')).replace('export ', '');
let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

async function setup() {
  const page = await browser.newPage();
  await page.route('http://render.test/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<main id="chat-history"></main><button class="send-btn">Send</button>' });
    if (path === '/static/js/ui.js') return route.fulfill({ contentType: 'text/javascript', body: 'export default window.uiModule;' });
    if (!path.startsWith('/static/')) return route.abort();
    const source = await readFile(new URL('..' + path, import.meta.url), 'utf8');
    return route.fulfill({ contentType: 'text/javascript', body: source });
  });
  await page.goto('http://render.test/');
  await page.evaluate(async ({ addMessage, resume, cards, linkifyEmail, toolHasEmail, buildFollowups }) => {
    const noop = () => {};
    const esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('\"', '&quot;').replaceAll("'", '&#39;');
    Object.assign(window, {
      uiModule: { esc, scrollHistory: noop, showToast: value => window.toasts.push(value), showError: error => { throw Error(error); }, el: id => document.getElementById(id), captureHistoryScroll: () => ({ y: scrollY }), restoreHistoryScroll: s => scrollTo(0, s.y) },
      hideWelcomeScreen: noop, stripToolBlocks: text => text,
      userModePill: () => null, createUserMsgFooter: () => document.createElement('div'),
      _renderAssistantBody: text => window._linkifyEmailReferencesInHtml(markdownModule.processWithThinking(text)),
      resolveDocumentPlaceholderLinks: x => x,
      replyModelPair: () => ({ actualModel: 'test', requestedModel: 'test' }),
      modelRouteLabel: () => 'test', sameModelName: () => true, applyModelColor: noop,
      roleTimestamp: () => document.createElement('span'),
      createMsgFooter: () => { const node = document.createElement('div'); node.className = 'msg-footer'; node.textContent = 'Copy'; return node; },
      displayMetrics: (node, metrics) => { node.dataset.metricsOwner = metrics.render_owner || ''; },
      _suppressRawToolOutput: () => false, safeToolScreenshotSrc: () => '', _isPrivateBrowserTool: () => false, _isWebFetchTool: () => false,
      toolDisplayInfo: () => ({}), renderToolIcon: () => '', _emailSearchResults: () => [],
      buildSourcesBox: () => '<div class="sources-section">Sources</div>',
      buildFindingsBox: () => '<div class="sources-section">Findings</div>',
      buildRagSourcesBox: () => '<details class="rag-sources"><summary>Documents</summary></details>',
      API_BASE: '', hasActiveStream: () => false,
      _streamRunIds: new Map(), _resumingStreams: new Map(), _backgroundStreams: new Map(),
      updateSubmitButton: noop, _shortModel: x => x, _applyModelColor: noop,
      _streamDisplayText: x => x, createTerminalStreamError: x => Error(x.message || 'Stream error'),
      _finishDocumentWritingStatus: noop,
      spinnerModule: { create: () => { const node = document.createElement('span'); return { createElement: () => node, start: noop, destroy: () => node.remove() }; } },
      reloads: 0, currentSession: 's', savedHistory: [], labels: [], toasts: [],
      _setRoleModelLabel: (role, requested, actual) => { window.labels.push({ requested, actual }); role.textContent = requested + ' -> ' + actual; },
      _metricsCostRecordId: () => 'test-run',
      sessionModule: { getCurrentSessionId: () => window.currentSession, getSessions: () => [{ id: 's', model: 'test' }], markStreaming: noop, clearStreaming: noop, selectSession: () => { window.reloads++; }, loadSessions: () => { window.reloads++; } },
    });
    window.markdownModule = (await import('/static/js/markdown.js')).default;
    markdownModule.renderMermaid = undefined;
    window.createTurnRendering = (await import('/static/js/turnRendering.js')).createTurnRendering;
    window.startsContinuationRound = (await import('/static/js/turnRendering.js')).startsContinuationRound;
    window.applyModelRouteEventState = (await import('/static/js/chatModelProvenance.js')).applyModelRouteEventState;
    window.createTerminalStreamError = (await import('/static/js/chatStreamErrors.js')).createTerminalStreamError;
    window.generatedImageResult = (await import('/static/js/generatedImageResult.js')).generatedImageResult;
    window.svgifyEmoji = text => text;
    (0, eval)(cards);
    window._linkifyEmailReferencesInHtml = (0, eval)('(' + linkifyEmail + ')');
    window._toolHasEmailResults = (0, eval)('(' + toolHasEmail + ')');
    window.buildFollowups = (0, eval)('(' + buildFollowups + ')');
    window.addMessage = (0, eval)('(' + addMessage + ')');
    window.resumeStream = (0, eval)('(' + resume + ')');
    window.chatRenderer = { toolPresentation, renderAskUserCard, addMessage: window.addMessage, buildFollowups: window.buildFollowups, recordSessionMetricsCost: noop, buildSourcesBox, buildFindingsBox, buildRagSourcesBox };
    let controller;
    const stream = new ReadableStream({ start(value) { controller = value; } });
    window.send = event => controller.enqueue(new TextEncoder().encode('data: ' + (typeof event === 'string' ? event : JSON.stringify(event)) + '\n\n'));
    window.sendError = event => controller.enqueue(new TextEncoder().encode('event: error\ndata: ' + JSON.stringify(event) + '\n\n'));
    window.fetch = async url => String(url).includes('/api/chat/resume/')
      ? new Response(stream, { headers: { 'X-Odysseus-Run-Id': 'run-1' } })
      : new Response(JSON.stringify({ history: window.savedHistory }));
  }, { addMessage, resume, cards, linkifyEmail, toolHasEmail, buildFollowups });
  return page;
}

test('history scoped ownership omits drafts for both owners, retains reasoning and tools, places answer last', async () => {
  const page = await setup();
  try {
    for (const render_owner of ['structured', 'streamed']) {
      const result = await page.evaluate(render_owner => {
        document.querySelector('#chat-history').replaceChildren();
        const metadata = { _fromHistory: true, _db_id: 42, render_owner, replacement_scope: 'turn', round_texts: ['<think>Lookup reasoning</think>Draft notes', 'Outdated answer'], tool_events: [{ round: 1, tool: 'manage_notes', output: 'Tool evidence', exit_code: 0 }] };
        const original = JSON.stringify(metadata);
        addMessage('assistant', '[Canonical note](#note-42)', 'test', metadata);
        const root = document.querySelector('#chat-history');
        return { text: root.textContent, link: root.querySelector('.body a')?.getAttribute('href'), unchanged: original === JSON.stringify(metadata), order: [...root.children].map(x => x.className), finalRaw: root.lastElementChild.dataset.raw };
      }, render_owner);
      assert.doesNotMatch(result.text, /Draft notes|Outdated answer/);
      assert.match(result.text, /Lookup reasoning[\s\S]*Tool evidence[\s\S]*Canonical note/);
      assert.equal(result.link, '#note-42');
      assert.equal(result.unchanged, true);
      assert.match(result.order.at(-1), /msg-ai/);
      assert.equal(result.finalRaw, '[Canonical note](#note-42)');
    }
  } finally { await page.close(); }
});

test('saved streamed answer survives untagged reasoning-shaped opener and keeps thinking separate', async () => {
  const page = await setup();
  try {
    const result = await page.evaluate(() => {
      const answer = "I'll open Google Maps and look up the best sushi near you in Tokyo.Maps loaded a short Tokyo list.\n\n| Place | Rating |\n|---|---|\n| Sushi | 4.9 |\n\n[Open the same search](https://www.google.com/maps/search/best+sushi+Tokyo)";
      const metadata = {
        _fromHistory: true,
        _db_id: '919f0104-2a10-44df-b584-8509032a130c',
        render_owner: 'streamed',
        round_texts: ['', 'Intermediate browser note', '', answer],
        tool_events: [
          { round: 1, tool: 'private_browser', output: 'page one', exit_code: 0 },
          { round: 2, tool: 'private_browser', output: 'page two', exit_code: 0 },
          { round: 3, tool: 'private_browser', output: 'page three', exit_code: 0 },
        ],
        thinking: 'Searching Google Maps for the best sushi.\n\nUsing private browser for Google Maps.',
      };
      const original = JSON.stringify(metadata);
      addMessage('assistant', answer, 'test', metadata);
      const root = document.querySelector('#chat-history');
      const thinking = root.querySelector('.thinking-content');
      const link = root.querySelector('.body a[href="https://www.google.com/maps/search/best+sushi+Tokyo"]');
      return {
        text: root.innerText,
        thinkingText: thinking?.textContent || '',
        thinkingCollapsed: !!thinking && !thinking.closest('.thinking-section')?.querySelector('.expanded'),
        linkText: link?.textContent || '',
        answerHolder: link?.closest('.msg-ai')?.className || '',
        unchanged: original === JSON.stringify(metadata),
      };
    });
    assert.match(result.text, /I'll open Google Maps/);
    assert.match(result.text, /Sushi[\s\S]*4\.9/);
    assert.equal(result.linkText, 'Open the same search');
    assert.match(result.answerHolder, /msg-ai/);
    assert.match(result.thinkingText, /Searching Google Maps/);
    assert.doesNotMatch(result.thinkingText, /I'll open Google Maps/);
    assert.equal(result.thinkingCollapsed, true);
    assert.equal(result.unchanged, true);
  } finally { await page.close(); }
});

test('user prose that looks like model reasoning is never folded into a thinking section', async () => {
  const page = await setup();
  try {
    const prompts = [
      'I need a **short** summary of this file.',
      'We need to fix the login page.\n\nHere is the error I get.',
      'Let me check one thing: does this run on Linux?',
      'The user list is empty after a restart. Yes, every time.',
      'Thinking: should we ship on Friday?',
      'Why does <think>this tag</think> disappear?',
    ];
    for (const fromHistory of [false, true]) {
      const results = await page.evaluate(({ prompts, fromHistory }) => prompts.map(prompt => {
        document.querySelector('#chat-history').replaceChildren();
        addMessage('user', prompt, null, fromHistory ? { _fromHistory: true } : undefined);
        const body = document.querySelector('.msg-user .body');
        return { text: body.textContent, sections: body.querySelectorAll('.thinking-section').length, bold: body.querySelector('strong')?.textContent || '' };
      }), { prompts, fromHistory });
      const words = value => value.replaceAll('**', '').replace(/\s+/g, ' ').trim();
      results.forEach((result, index) => {
        assert.equal(result.sections, 0, prompts[index]);
        assert.equal(words(result.text), words(prompts[index]));
      });
      assert.equal(results[0].bold, 'short');
    }
  } finally { await page.close(); }
});

test('document edit instruction that looks like model reasoning stays visible', async () => {
  const page = await setup();
  try {
    const result = await page.evaluate(() => {
      addMessage('user', 'In the document, edit this specific text (line 3):\n```\nold text\n```\n\nInstruction: I need this to sound friendlier.');
      const body = document.querySelector('.msg-user .body');
      return { text: body.textContent, sections: body.querySelectorAll('.thinking-section').length };
    });
    assert.equal(result.sections, 0);
    assert.match(result.text, /Doc edit: line 3\s+I need this to sound friendlier\./);
  } finally { await page.close(); }
});

test('assistant reasoning is still folded, tagged or not', async () => {
  const page = await setup();
  try {
    const results = await page.evaluate(() => ['<think>Checking the file.</think>It is valid.', 'The user wants a short answer.\n\nSure, it is valid.'].map(reply => {
      document.querySelector('#chat-history').replaceChildren();
      addMessage('assistant', reply, 'test');
      const body = document.querySelector('.msg-ai .body');
      return { sections: body.querySelectorAll('.thinking-section').length, text: body.textContent };
    }));
    for (const result of results) {
      assert.equal(result.sections, 1);
      assert.match(result.text, /it is valid\./i);
    }
  } finally { await page.close(); }
});

test('legacy history keeps round prose without explicit replacement scope', async () => {
  const page = await setup();
  try {
    const text = await page.evaluate(() => {
      addMessage('assistant', 'Canonical', 'test', { _fromHistory: true, round_texts: ['Preamble', 'Old answer'], tool_events: [{ round: 1, tool: 'manage_notes' }] });
      return document.querySelector('#chat-history').textContent;
    });
    assert.match(text, /Preamble[\s\S]*Canonical/);
  } finally { await page.close(); }
});

test('history without round_texts places the saved answer after the final tool round', async () => {
  const page = await setup();
  try {
    const result = await page.evaluate(() => {
      addMessage('assistant', 'Saved final answer', 'test', {
        _fromHistory: true,
        render_owner: 'streamed',
        agent_rounds: 2,
        tool_events: [{ round: 1, tool: 'web_search' }, { round: 1, tool: 'web_search' }],
      });
      const root = document.querySelector('#chat-history');
      return {
        order: [...root.children].map(node => node.className),
        text: root.innerText,
      };
    });
    assert.match(result.order[0], /agent-thread/);
    assert.match(result.order.at(-1), /msg-ai/);
    assert.match(result.text, /Saved final answer/);
  } finally { await page.close(); }
});

async function startReplay(page) {
  await page.evaluate(() => { window.running = resumeStream('s'); });
  await page.waitForSelector('.msg-ai');
}

test('live canonical completion renders conversational answer instead of thinking', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      const answer = "I'll open Google Maps and look up the best sushi near you in Tokyo.Maps loaded a short Tokyo list.\n\n[Open the same search](https://www.google.com/maps/search/best+sushi+Tokyo)";
      const metadata = {
        _db_id: 'saved-1',
        render_owner: 'streamed',
        round_texts: ['', 'Intermediate browser note', '', answer],
        tool_events: [{ round: 1, tool: 'private_browser', output: 'page', exit_code: 0 }],
        thinking: 'Searching Google Maps for the best sushi.',
      };
      send({ type: 'tool_start', tool: 'private_browser', command: '{"action":"open"}' });
      send({ type: 'tool_output', tool: 'private_browser', output: 'page', exit_code: 0 });
      send({ delta: answer, render_owner: 'streamed' });
      send({ type: 'message_saved', id: 'saved-1' });
      window.savedHistory = [{ role: 'assistant', content: answer, metadata }];
      send('[DONE]');
      await running;
      const root = document.querySelector('#chat-history');
      const link = root.querySelector('.body a[href="https://www.google.com/maps/search/best+sushi+Tokyo"]');
      return {
        text: root.innerText,
        linkText: link?.textContent || '',
        id: link?.closest('.msg-ai')?.dataset.dbId || '',
        thread: !!root.querySelector('.agent-thread'),
      };
    });
    assert.match(result.text, /I'll open Google Maps/);
    assert.equal(result.linkText, 'Open the same search');
    assert.equal(result.id, 'saved-1');
    assert.equal(result.thread, true);
  } finally { await page.close(); }
});

test('resume tool-only final is visible, scoped, and keeps the open timeline at completion', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    await page.evaluate(() => {
      send({ type: 'tool_start', tool: 'manage_notes', command: '{}' });
      send({ type: 'tool_output', tool: 'manage_notes', output: 'Evidence', exit_code: 0 });
    });
    await page.waitForSelector('.agent-thread-node:not(.running)');
    await page.evaluate(() => {
      window.thread = document.querySelector('.agent-thread');
      thread.querySelector('.agent-thread-node').classList.add('open');
      send({ type: 'final_response', content: '[Canonical](#note-42)', render_owner: 'structured', replacement_scope: 'turn' });
    });
    await page.waitForSelector('.body a[href="#note-42"]', { state: 'visible' });
    const result = await page.evaluate(async () => {
      window.link = document.querySelector('.body a');
      window.savedHistory = [{ role: 'assistant', content: '[Canonical](#note-42)', metadata: { _db_id: 42, render_owner: 'structured', replacement_scope: 'turn', round_texts: ['Stale draft', 'Canonical'], tool_events: [{ tool: 'manage_notes' }] } }];
      send({ type: 'message_saved', id: 42, render_owner: 'structured' });
      send('[DONE]');
      await running;
      return { sameThread: thread === document.querySelector('.agent-thread'), sameLink: link === document.querySelector('.body a'), open: thread.querySelector('.agent-thread-node').classList.contains('open'), reloads, count: document.querySelectorAll('.body a').length, id: link.closest('.msg-ai').dataset.dbId, text: document.querySelector('#chat-history').innerText };
    });
    assert.deepEqual({ ...result, text: undefined }, { sameThread: true, sameLink: true, open: true, reloads: 0, count: 1, id: '42', text: undefined });
    assert.doesNotMatch(result.text, /Stale draft/);
  } finally { await page.close(); }
});

test('resume preserves legitimate scoped synthesis and rejects unscoped conflicting prose', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      send({ delta: 'Earlier draft', render_owner: 'streamed' });
      send({ type: 'agent_step', round: 2 });
      send({ type: 'final_response', content: 'Intermediate notes', render_owner: 'structured', replacement_scope: 'turn' });
      send({ delta: 'Unscoped conflict', render_owner: 'streamed' });
      send({ delta: 'Reasoning', thinking: true, render_owner: 'structured' });
      send({ delta: 'Legitimate ', render_owner: 'streamed', replacement_scope: 'turn' });
      send({ delta: 'synthesis', render_owner: 'streamed' });
      send('[DONE]');
      await running;
      return { text: document.querySelector('#chat-history').innerText, reloads };
    });
    assert.match(result.text, /Legitimate synthesis/);
    assert.doesNotMatch(result.text, /Earlier draft|Intermediate notes|Unscoped conflict|Reasoning/);
    assert.equal(result.reloads, 0);
  } finally { await page.close(); }
});

test('resume fallback and provider alias remain visible without a history reload', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      send({ type: 'fallback', selected_model: 'selected-model', answered_by: 'fallback-model', reason: '429' });
      send({ type: 'model_actual', model: 'provider/fallback-alias' });
      send({ delta: 'hello' });
      send('[DONE]');
      await running;
      return { labels, toasts, reloads, holders: document.querySelectorAll('.msg-ai').length, role: document.querySelector('.role').textContent, text: document.querySelector('.body').innerText };
    });
    assert.deepEqual(result.labels, [{ requested: 'selected-model', actual: 'fallback-model' }, { requested: 'selected-model', actual: 'provider/fallback-alias' }]);
    assert.deepEqual(result.toasts, ['Fallback: selected-model failed — answered by fallback-model']);
    assert.equal(result.reloads, 0);
    assert.equal(result.holders, 1);
    assert.equal(result.text, 'hello');
    assert.match(result.role, /provider\/fallback-alias/);
  } finally { await page.close(); }
});

test('resume preoutput provider error stays visible as escaped text without reload', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      sendError({ status: 401, error: 'invalid key <img src=x>' });
      send('[DONE]');
      await running;
      return { text: document.querySelector('.body').innerText, images: document.querySelectorAll('img').length, reloads };
    });
    assert.deepEqual(result, { text: '[Error: invalid key <img src=x>]', images: 0, reloads: 0 });
  } finally { await page.close(); }
});

test('resume terminal failure reconciles exact saved partial without reloading tool timeline', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      window.savedHistory = [
        { role: 'assistant', content: 'Correct partial [Agent stopped]', metadata: { _db_id: 42, render_owner: 'structured', replacement_scope: 'turn' } },
        { role: 'assistant', content: 'Wrong later answer', metadata: { _db_id: 43 } },
      ];
      send({ delta: 'Partial' });
      send({ type: 'message_saved', id: 42 });
      send({ type: 'agent_terminal', data: { failure: { status: 429 } } });
      sendError({ status: 429, error: 'Rate limited' });
      send('[DONE]');
      await running;
      return { text: document.querySelector('.body').innerText, id: document.querySelector('.msg-ai').dataset.dbId, reloads };
    });
    assert.deepEqual(result, { text: 'Correct partial [Agent stopped]', id: '42', reloads: 0 });
  } finally { await page.close(); }
});

test('resume stable and complete events clear all round markers while preserving streamed prose and tools', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    await page.evaluate(() => {
      send({ delta: 'First streamed round' });
      send({ type: 'tool_start', tool: 'manage_notes' });
      send({ type: 'tool_output', tool: 'manage_notes', output: 'Evidence', exit_code: 0 });
      send({ type: 'agent_step', round: 2 });
      send({ delta: 'Final streamed round' });
    });
    await page.waitForFunction(() => document.querySelector('#chat-history').innerText.includes('Final streamed round'));
    await page.evaluate(() => {
      window.prose = [...document.querySelectorAll('.body p')];
      window.thread = document.querySelector('.agent-thread');
      send({ type: 'stable' });
    });
    await page.waitForFunction(() => !document.querySelector('#chat-history .streaming'));
    const result = await page.evaluate(async () => {
      thread.classList.add('streaming');
      send({ type: 'complete' });
      send('[DONE]');
      await running;
      return { sameProse: prose.every(p => p.isConnected), sameThread: thread === document.querySelector('.agent-thread'), markers: document.querySelectorAll('#chat-history .streaming').length, reloads };
    });
    assert.deepEqual(result, { sameProse: true, sameThread: true, markers: 0, reloads: 0 });
  } finally { await page.close(); }
});

test('resume structured final and completion remove all transient round bubbles and streaming markers', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    await page.evaluate(() => {
      send({ delta: 'Transient draft' });
      send({ type: 'agent_step', round: 2 });
      send({ delta: 'Another transient draft' });
      send({ type: 'final_response', content: '[Canonical](#note-42)', render_owner: 'structured', replacement_scope: 'turn' });
    });
    await page.waitForSelector('.body a[href="#note-42"]', { state: 'visible' });
    const result = await page.evaluate(async () => {
      const stableMarkers = document.querySelectorAll('#chat-history .streaming').length;
      const link = document.querySelector('.body a');
      send('[DONE]');
      await running;
      return { stableMarkers, markers: document.querySelectorAll('#chat-history .streaming').length, bodies: document.querySelectorAll('.msg-ai .body').length, same: link === document.querySelector('.body a'), text: document.querySelector('#chat-history').innerText };
    });
    assert.equal(result.stableMarkers, 0);
    assert.equal(result.markers, 0);
    assert.equal(result.bodies, 1);
    assert.equal(result.same, true);
    assert.doesNotMatch(result.text, /Transient|transient/);
  } finally { await page.close(); }
});

test('resume error clears earlier and current streaming markers without dropping partial prose', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      send({ delta: 'First partial' });
      send({ type: 'agent_step', round: 2 });
      send({ delta: 'Second partial' });
      sendError({ status: 500, error: 'Provider failure' });
      send('[DONE]');
      await running;
      return { markers: document.querySelectorAll('#chat-history .streaming').length, text: document.querySelector('#chat-history').innerText, reloads };
    });
    assert.equal(result.markers, 0);
    assert.equal(result.reloads, 0);
    assert.match(result.text, /First partial[\s\S]*Second partial[\s\S]*Provider failure/);
  } finally { await page.close(); }
});

test('resume keeps the same initial bubble through preparation and round-one status', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    await page.evaluate(() => {
      window.initialBubble = document.querySelector('.msg-ai');
      send({type: 'agent_step', stage: 'email_task_scope'});
      send({type: 'agent_step', round: 1});
      send({delta: 'Hello'});
    });
    await page.waitForFunction(() => document.querySelector('#chat-history').textContent.includes('Hello'));
    const result = await page.evaluate(async () => {
      const same = initialBubble === document.querySelector('.msg-ai');
      const count = document.querySelectorAll('.msg-ai').length;
      send('[DONE]');
      await running;
      return {same, count};
    });
    assert.deepEqual(result, {same: true, count: 1});
  } finally { await page.close(); }
});

test('resume reuses an already saved answer and attaches followups once', async () => {
  const page = await setup();
  try {
    await page.evaluate(() => {
      addMessage('assistant', 'Ajax answer', 'test', { _fromHistory: true, _db_id: 'saved-ajax' });
      window.originalAnswer = document.querySelector('.msg-ai');
      window.states = [];
      window.updateSubmitButton = state => states.push(state);
    });
    await page.evaluate(() => { window.running = resumeStream('s'); });
    await page.waitForFunction(() => document.querySelectorAll('.msg-ai').length > 1);
    const result = await page.evaluate(async () => {
      send({ delta: 'Ajax answer', render_owner: 'streamed' });
      send({ type: 'message_saved', id: 'saved-ajax' });
      send({ type: 'followups', data: ['More about <Ajax>', { text: 'Verify', action: 'browser' }] });
      send('[DONE]');
      await running;
      const root = document.querySelector('#chat-history');
      return {
        saved: root.querySelectorAll('.msg-ai[data-db-id="saved-ajax"]').length,
        answers: [...root.querySelectorAll('.msg-ai .body')].filter(body => body.innerText.includes('Ajax answer')).length,
        same: originalAnswer.isConnected,
        containers: root.querySelectorAll('.followup-suggestions').length,
        followups: [...root.querySelectorAll('.followup-chip')].map(c => c.textContent),
        state: states.at(-1),
      };
    });
    assert.deepEqual(result, {
      saved: 1, answers: 1, same: true, containers: 1,
      followups: ['More about <Ajax>', 'Verify'], state: 'idle',
    });
  } finally { await page.close(); }
});

test('resume does not duplicate followups already rendered on a saved answer', async () => {
  const page = await setup();
  try {
    await page.evaluate(() => {
      addMessage('assistant', 'Ajax answer', 'test', {
        _fromHistory: true, _db_id: 'saved-ajax', followups: ['Saved chip'],
      });
      window.running = resumeStream('s');
    });
    await page.waitForFunction(() => document.querySelectorAll('.msg-ai').length > 1);
    const result = await page.evaluate(async () => {
      send({ delta: 'Ajax answer', render_owner: 'streamed' });
      send({ type: 'message_saved', id: 'saved-ajax' });
      send({ type: 'followups', data: ['Duplicate followup'] });
      send('[DONE]');
      await running;
      const root = document.querySelector('#chat-history');
      return {
        containers: root.querySelectorAll('.followup-suggestions').length,
        followups: [...root.querySelectorAll('.followup-chip')].map(c => c.textContent),
      };
    });
    assert.deepEqual(result, { containers: 1, followups: ['Saved chip'] });
  } finally { await page.close(); }
});

test('concurrent resumes reserve the session before the first fetch resolves', async () => {
  const page = await setup();
  try {
    const result = await page.evaluate(async () => {
      const pending = [];
      window.fetch = () => new Promise(resolve => pending.push(resolve));
      const first = resumeStream('s');
      const second = resumeStream('s');
      await Promise.resolve();
      const requestsBeforeResolve = pending.length;
      for (const resolveFetch of pending) resolveFetch(new Response(null, { status: 404 }));
      const values = await Promise.all([first, second]);
      return { requestsBeforeResolve, values };
    });
    assert.deepEqual(result, { requestsBeforeResolve: 1, values: [false, false] });
  } finally { await page.close(); }
});

test('a delayed resume response cannot alter a newly selected session', async () => {
  const page = await setup();
  try {
    const result = await page.evaluate(async () => {
      let resolveFetch;
      let cancelled = false;
      const stream = new ReadableStream({ cancel() { cancelled = true; } });
      window.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
      window.states = [];
      window.updateSubmitButton = state => states.push(state);
      window.clearCalls = [];
      sessionModule.clearStreaming = id => clearCalls.push(id);
      const running = resumeStream('s');
      currentSession = 'other';
      document.querySelector('#chat-history').innerHTML = '<div class="msg-user">Other session</div>';
      resolveFetch(new Response(stream));
      const resumed = await running;
      return { resumed, cancelled, text: document.querySelector('#chat-history').innerText, bubbles: document.querySelectorAll('.msg-ai').length, states, clearCalls };
    });
    assert.deepEqual(result, { resumed: false, cancelled: true, text: 'Other session', bubbles: 0, states: [], clearCalls: [] });
  } finally { await page.close(); }
});

test('leaving a replay resets Send and an old reader cannot clear its replacement', async () => {
  const page = await setup();
  try {
    await page.evaluate(source => {
      (0, eval)(source);
      window.states = [];
      window.updateSubmitButton = state => states.push(state);
      window._syncForegroundStreamGlobals = () => null;
      window._sendInFlight = false;
    }, detach);
    await startReplay(page);
    const result = await page.evaluate(async () => {
      detachCurrentStream('s');
      let resolveFetch;
      window.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
      const replacement = resumeStream('s');
      await running;
      const reserved = _resumingStreams.has('s');
      resolveFetch(new Response(null, { status: 404 }));
      await replacement;
      return { states, reserved, released: !_resumingStreams.has('s') };
    });
    assert.deepEqual(result, { states: ['streaming', 'idle'], reserved: true, released: true });
  } finally { await page.close(); }
});

test('a saved student answer does not swallow the following teacher response', async () => {
  const page = await setup();
  try {
    await page.evaluate(() => {
      chatRenderer.takeoverNote = () => document.createElement('aside');
      addMessage('assistant', 'Student answer', 'test', { _fromHistory: true, _db_id: 'student' });
      window.running = resumeStream('s');
    });
    await page.waitForFunction(() => document.querySelectorAll('.msg-ai').length > 1);
    const result = await page.evaluate(async () => {
      window.seenMetrics = [];
      window.displayMetrics = (node, data) => window.seenMetrics.push({ dbId: node.dataset.dbId, model: data?.model });
      send({ delta: 'Student answer' });
      send({ type: 'metrics', data: { model: 'student-model' } });
      send({ type: 'message_saved', id: 'student' });
      send({ type: 'teacher_takeover' });
      send({ delta: 'Teacher answer' });
      send({ type: 'message_saved', id: 'teacher' });
      send('[DONE]');
      await running;
      return {
        msgs: [...document.querySelectorAll('.msg-ai')].map(node => [node.dataset.dbId, node.querySelector('.body').innerText.trim()]),
        leakedStudentMetrics: window.seenMetrics.some(m => m.model === 'student-model'),
      };
    });
    assert.deepEqual(result, { msgs: [['student', 'Student answer'], ['teacher', 'Teacher answer']], leakedStudentMetrics: false });
  } finally { await page.close(); }
});

test('canonical history places a sealed decision between proposal and execution', async () => {
  const page = await setup();
  try {
    const history = await page.evaluate(() => {
      const question = 'Allow this exact operation?';
      const card = { question, kind: 'tool_approval', approval_id: 'p', resolved: 'approve_task',
        action: { tool: 'manage_notes', digest: 'abc' },
        options: [{ label: 'Allow once', value: 'approve_task' }, { label: 'Deny', value: 'deny' }] };
      const meta = { _fromHistory: true, canonical_engine_candidate: true };
      addMessage('assistant', question, 'test', { ...meta, round_texts: [question],
        tool_events: [{ round: 1, tool: 'manage_notes', ask_user: card, exit_code: 0 }] });
      addMessage('assistant', 'Saved', 'test', { ...meta, round_texts: ['Saved'],
        tool_events: [{ round: 1, tool: 'manage_notes', operation_succeeded: true }] });
      return [...document.querySelector('#chat-history').children].map(el => [
        el.classList[0], el.querySelector('.agent-thread-status, .ask-user-answer-value, .body')?.innerText.trim(),
      ]);
    });
    assert.deepEqual(history, [['agent-thread', 'approval requested'], ['ask-user-card', 'Allow once'],
      ['agent-thread', 'done'], ['msg', 'Saved']]);
  } finally { await page.close(); }
});


test('saved followups appear once on the final answer for ordinary and tool-backed history', async () => {
  const page = await setup();
  try {
    for (const toolBacked of [false, true]) {
      const result = await page.evaluate(toolBacked => {
        const root = document.querySelector('#chat-history');
        root.replaceChildren();
        const suggestion = 'Explain <img src=x> & \"Ajax\"';
        const metadata = {
          _fromHistory: true, _db_id: 'saved-ajax',
          followups: [suggestion, { text: 'Verify <this>', action: 'browser' }],
          ...(toolBacked ? { round_texts: ['Searching', 'Ajax answer'], tool_events: [{ round: 1, tool: 'web_search', output: 'Evidence', exit_code: 0 }] } : {}),
        };
        const original = JSON.stringify(metadata);
        addMessage('assistant', 'Ajax answer', 'test', metadata);
        const chips = [...root.querySelectorAll('.followup-chip')];
        return {
          containers: root.querySelectorAll('.followup-suggestions').length,
          texts: chips.map(chip => chip.textContent),
          prompts: chips.map(chip => chip.dataset.followup),
          inFinalAnswer: chips.every(chip => chip.closest('.msg-ai')?.dataset.raw === 'Ajax answer'),
          images: root.querySelectorAll('img').length,
          unchanged: JSON.stringify(metadata) === original,
          tool: !!root.querySelector('.agent-thread'),
        };
      }, toolBacked);
      assert.deepEqual(result, {
        containers: 1,
        texts: ['Explain <img src=x> & \"Ajax\"', 'Verify <this>'],
        prompts: ['Explain <img src=x> & \"Ajax\"', 'Can you use the browser to verify this?'],
        inFinalAnswer: true, images: 0, unchanged: true, tool: toolBacked,
      });
    }
    const extra = await page.evaluate(() => {
      const root = document.querySelector('#chat-history');
      root.replaceChildren();
      addMessage('assistant', 'Quick reply', 'test', { _fromHistory: true, quick_lookup: true, followups: ['Hidden'] });
      addMessage('assistant', 'Slash reply', 'test', { _fromHistory: true, source: 'slash', followups: ['Also hidden'] });
      const suppressed = root.querySelectorAll('.followup-suggestions').length;
      root.replaceChildren();
      addMessage('assistant', 'Search reply', 'test', { _fromHistory: true, followups: [{ text: 'Check latest', action: 'search' }] });
      const chip = root.querySelector('.followup-chip');
      return { suppressed, searchText: chip?.textContent, searchPrompt: chip?.dataset.followup };
    });
    assert.deepEqual(extra, {
      suppressed: 0,
      searchText: 'Check latest',
      searchPrompt: 'Search the web for more information about this.',
    });
  } finally { await page.close(); }
});


test('detached error after a tool call unhides the replay bubble so the error is visible', async () => {
  const page = await setup();
  try {
    await startReplay(page);
    const result = await page.evaluate(async () => {
      send({ type: 'tool_start', tool: 'web_search', args: { query: 'test' } });
      send({ type: 'tool_output', tool: 'web_search', output: 'ok', exit_code: 0 });
      send({ type: 'message_saved', id: 'failed-after-tool' });
      sendError({ status: 504, error: 'The selected model provider timed out.' });
      send('[DONE]');
      await running;
      const bubbles = [...document.querySelectorAll('.msg-ai')];
      const errBubble = bubbles.find(node => node.innerText.includes('timed out'));
      return {
        visible: !!errBubble && errBubble.style.display !== 'none',
        dbId: errBubble?.dataset.dbId || '',
      };
    });
    assert.deepEqual(result, { visible: true, dbId: 'failed-after-tool' });
  } finally { await page.close(); }
});


test('teacher takeover after a structured student final_response renders streamed teacher deltas', async () => {
  const page = await setup();
  try {
    await page.evaluate(() => {
      chatRenderer.takeoverNote = () => document.createElement('aside');
    });
    await startReplay(page);
    const result = await page.evaluate(async () => {
      send({ type: 'final_response', content: 'Structured student', render_owner: 'structured' });
      send({ type: 'teacher_takeover' });
      send({ delta: 'Streamed teacher reply', render_owner: 'streamed' });
      send({ type: 'message_saved', id: 'teacher-after-structured' });
      send('[DONE]');
      await running;
      const markers = [...document.querySelector('#chat-history').childNodes]
        .filter(node => node.nodeType === Node.COMMENT_NODE && node.data === 'live-stream-turn').length;
      return {
        msgs: [...document.querySelectorAll('.msg-ai')].map(node => [
          node.dataset.dbId || '',
          node.querySelector('.body').innerText.trim(),
        ]),
        markers,
      };
    });
    assert.deepEqual(result, {
      msgs: [
        ['', 'Structured student'],
        ['teacher-after-structured', 'Streamed teacher reply'],
      ],
      markers: 0,
    });
  } finally { await page.close(); }
});
