"""Sorting the model list in a real browser."""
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
  let requests = 0;
  const row = (name, vram, score) => ({ name, required_gb: vram, score, params_b: 8, fit_level: 'perfect',
    quant: 'Q4_K_M', release_date: '2026-01-01', scores: {}, gguf_sources: [] });
  await page.route('**/api/**', route => {
    if (!route.request().url().includes('/api/hwfit/models')) return route.fulfill({ json: {} });
    requests += 1;
    return route.fulfill({ json: { system: { backend: 'cuda', gpu_vram_gb: 24, gpu_count: 1 },
      models: [row('org/Mid', 9, 90), row('org/Big', 20, 70), row('org/Small', 4, 80)] } });
  });
  const seen = await page.evaluate(async () => {
    document.body.innerHTML = '<select id="hwfit-sort"><option value="newest"></option><option value="score" selected>'
      + '</option><option value="vram"></option></select><div id="hwfit-list"></div>';
    await import('/static/js/cookbook.js');
    const { _hwfitFetch } = await import('/static/js/cookbook-hwfit.js');
    await _hwfitFetch(false);
    const order = () => (document.getElementById('hwfit-list').textContent.match(/Mid|Big|Small/g) || [])
      .filter((name, i, all) => all.indexOf(name) === i).join(' ');
    const click = key => document.querySelector(`#hwfit-list [data-sort="${key}"]`).click();
    const orders = [order()];
    for (const key of ['vram', 'vram', 'score', 'score']) { click(key); orders.push(order()); }
    return orders;
  });
  console.log(JSON.stringify({ seen, requests }));
} finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_column_click_sorts_without_asking_the_server():
    result = subprocess.run(["node", "--input-type=module", "--eval", SCRIPT],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    seen = json.loads(result.stdout)
    assert seen["seen"] == ["Mid Small Big", "Small Mid Big", "Big Mid Small", "Mid Small Big", "Big Small Mid"]
    assert seen["requests"] == 1
