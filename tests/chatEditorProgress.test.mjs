import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

const chat = await readFile(new URL('../static/js/chat.js', import.meta.url), 'utf8');
const finishStart = chat.indexOf('      let finishEditorButton = null;');
const finishEnd = chat.indexOf('      let roundFinalized = false;', finishStart);
assert.ok(finishStart >= 0 && finishEnd > finishStart);
const finishCode = chat.slice(finishStart, finishEnd);

test('finish action uses the exact run and keeps the agent thread visible', async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    const seen = [];
    await page.route('http://progress.test/**', async route => {
      if (new URL(route.request().url()).pathname === '/') {
        return route.fulfill({ contentType: 'text/html', body: '<main></main>' });
      }
      seen.push({ url: route.request().url(), runId: route.request().headers()['x-odysseus-run-id'] });
      return route.fulfill({ contentType: 'application/json', body: '{"accepted":true}' });
    });
    await page.goto('http://progress.test/');
    const result = await page.evaluate(async code => {
      const lastToolThread = document.createElement('div');
      lastToolThread.className = 'agent-thread';
      document.querySelector('main').appendChild(lastToolThread);
      const streamSessionId = 'editor-session';
      const _streamRunIds = new Map([[streamSessionId, 'exact-run']]);
      const API_BASE = '';
      const uiModule = { showError() { throw new Error('finish failed'); } };
      eval(code + '\nofferFinishEditorTurn();');
      const button = lastToolThread.querySelector('button');
      const agentStyle = button.classList.contains('continue-btn') && button.classList.contains('resume-btn');
      button.click();
      await new Promise(resolve => setTimeout(resolve, 60));
      return { agentStyle, text: button.textContent, threadVisible: lastToolThread.isConnected };
    }, finishCode);
    assert.deepEqual(result, { agentStyle: true, text: 'Finishing…', threadVisible: true });
    assert.equal(seen.length, 1);
    assert.equal(seen[0].runId, 'exact-run');
    assert.match(seen[0].url, /\/api\/chat\/finish\/editor-session$/);
  } finally {
    await browser.close();
  }
});
