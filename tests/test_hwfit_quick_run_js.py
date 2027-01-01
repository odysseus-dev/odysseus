"""Quick Run asks the server that will run the model which backend it has."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r'''
import { chromium } from 'playwright';
const browser = await chromium.launch();
const results = [];
try {
  for (const version of ['0.6.6', '0.21.0']) {
    const page = await browser.newPage();
    const sent = [];
    await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
    await page.route('**/api/**', route => {
      const request = route.request();
      const url = new URL(request.url());
      sent.push([url.pathname, Object.fromEntries(url.searchParams), request.postData() || '']);
      if (url.pathname === '/api/hwfit/models') return route.fulfill({ json: {
        system: { backend: 'cuda', has_gpu: true, gpu_vram_gb: 48, gpu_count: 1 },
        models: [{ name: 'org/DeepSeek-R1-Small-AWQ', required_gb: 9, score: 90, params_b: 8, fit_level: 'perfect',
          quant: 'AWQ-4bit', release_date: '2026-01-01', scores: {}, gguf_sources: [], context: 8192 }] } });
      if (url.pathname === '/api/cookbook/packages') return route.fulfill({ json: { packages: [
        { name: 'vllm', installed: true, details: { dists: { vllm: version } } }] } });
      if (url.pathname === '/api/model/cached') return route.fulfill({ json: { models: [{ repo_id: 'org/DeepSeek-R1-Small-AWQ' }] } });
      return route.fulfill({ json: { ok: true } });
    });
    await page.evaluate(async () => {
      document.body.innerHTML = '<select id="hwfit-sort"><option value="score" selected></option></select>'
        + '<div id="hwfit-list" class="hwfit-list"></div><div id="toast"></div>';
      const { _hwfitFetch } = await import('/static/js/cookbook-hwfit.js');
      const { _envState } = await import('/static/js/cookbook.js');
      Object.assign(_envState, { remoteHost: 'gpu-box', servers: [{ name: 'gpu-box', host: 'gpu-box', port: '2222' }] });
      await _hwfitFetch(false);
      document.querySelector('#hwfit-list .hwfit-row[data-model]').click();
      document.querySelector('.hwfit-quickrun-btn').click();
      await new Promise(resolve => setTimeout(resolve, 1200));
    });
    results.push({ messages: sent.filter(([path]) => path === '/api/tasks/notification-logs').map(([, , body]) => JSON.parse(body).body),
      asked: sent.filter(([path]) => path === '/api/cookbook/packages').map(([, query]) => query),
      shell: sent.filter(([path]) => path === '/api/shell/exec').length,
      started: sent.filter(([path]) => path === '/api/model/serve').length });
    await page.close();
  }
  console.log(JSON.stringify(results));
} finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_backend_that_is_too_old_is_named_before_the_launch():
    result = subprocess.run(["node", "--input-type=module", "--eval", SCRIPT],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    old, new = json.loads(result.stdout)
    assert "needs vllm 0.7.0 or newer, but gpu-box has 0.6.6" in " ".join(old["messages"])
    assert (old["started"], new["started"]) == (0, 1)
    for run in (old, new):
        assert (run["asked"][0]["host"], run["asked"][0]["ssh_port"]) == ("gpu-box", "2222")
        assert run["shell"] == 0
