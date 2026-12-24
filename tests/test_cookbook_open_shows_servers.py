"""Opening Cookbook right after the page has loaded shows the servers and their real status."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r'''
import { chromium } from 'playwright';
const browser = await chromium.launch();
try {
  const page = await browser.newPage();
  await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
  const task = { id: 'serve-1', sessionId: 'serve-1', name: 'Model-8B', type: 'serve', status: 'running', ts: 1, payload: {} };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/cookbook/state') {
      await new Promise(done => setTimeout(done, 300));
      return route.fulfill({ json: { env: { servers: [] }, tasks: [task] } });
    }
    if (path === '/api/cookbook/tasks/status') return route.fulfill({ json: { tasks: [
      { session_id: 'serve-1', type: 'serve', status: 'stopped', model: 'Model-8B', output_tail: '' }] } });
    return route.fulfill({ json: {} });
  });
  await page.evaluate(async () => {
    document.body.innerHTML = '<div id="cookbook-modal" class="modal hidden"><div class="modal-content">'
      + '<div class="modal-header"></div><div class="cookbook-body"></div></div></div>';
    window.__odysseusChatBusyUntil = Date.now() + 60000;  // as in the first seconds of the app
    (await import('/static/js/cookbook.js')).default.open();
  });
  const shown = await page.waitForFunction(() => {
    const tab = document.querySelector('.cookbook-tab[data-backend="Running"]');
    const status = JSON.parse(localStorage.getItem('cookbook-tasks') || '[]')[0]?.status;
    return tab && status !== 'running' ? { tab: tab.textContent.trim(), status } : null;
  }, null, { timeout: 8000 }).then(handle => handle.jsonValue(), () => null);
  console.log(JSON.stringify(shown));
} finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_server_from_elsewhere_is_listed_with_its_status():
    result = subprocess.run(["node", "--input-type=module", "--eval", SCRIPT],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"tab": "Active", "status": "stopped"}
