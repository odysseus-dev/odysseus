"""Opening Cookbook before a model list was ever loaded, in a real browser."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r'''
import { chromium } from 'playwright';
const online = process.env.CASE === 'online';
const browser = await chromium.launch();
try {
  const page = await browser.newPage();
  await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
  const asked = [];
  const system = { backend: 'cuda', gpu_vram_gb: 24, gpu_count: 1 };
  await page.route('**/api/**', route => {
    const url = new URL(route.request().url());
    if (url.pathname !== '/api/hwfit/models') return route.fulfill({ json: {} });
    const refresh = url.searchParams.has('refresh_catalog');
    asked.push(refresh);
    return route.fulfill({ json: refresh && online
      ? { system, models: [{ name: 'org/Model-8B', fit_level: 'perfect', quant: 'Q4_K_M', params_b: 8, scores: {}, gguf_sources: [] }] }
      : { system, models: [], catalog_empty: true, error: 'Model catalog is empty.' } });
  });
  const text = await page.evaluate(async () => {
    document.body.innerHTML = '<div id="hwfit-list"></div>';
    await import('/static/js/cookbook.js');
    const { _hwfitFetch } = await import('/static/js/cookbook-hwfit.js');
    await _hwfitFetch(false);
    return document.getElementById('hwfit-list').textContent;
  });
  console.log(JSON.stringify({ asked, text }));
} finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("case, shown", [("online", "Model-8B"), ("offline", "No model list yet")])
def test_the_first_visit_loads_the_model_list_once(case, shown, monkeypatch):
    monkeypatch.setenv("CASE", case)
    result = subprocess.run(["node", "--input-type=module", "--eval", SCRIPT],
                            cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    seen = json.loads(result.stdout)
    assert seen["asked"] == [False, True]
    assert shown in seen["text"]
