"""Ajax (model GGUF + LoRA adapter GGUF + picture file) must launch correctly without manual setup."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers.database import disposable_database
from routes.cookbook_helpers import ServeRequest, _cached_model_scan_script, _validate_serve_cmd

ROOT = Path(__file__).resolve().parent.parent
FILES = ("ajax-base-Q4_K_M.gguf", "ajax-base-Q8_0.gguf", "ajax-adapter-f32.gguf", "mmproj-ajax-f16.gguf")


def _scan(folder):
    script = folder / "scan.py"
    script.write_text(_cached_model_scan_script([str(folder / "models")]), encoding="utf-8")
    home = str(folder / "home")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HF_", "HUGGINGFACE", "OLLAMA"))}
    env.update(HOME=home, USERPROFILE=home, HF_HOME=home, OLLAMA_HOST="http://127.0.0.1:9")
    proc = subprocess.run([sys.executable, str(script)], check=True, capture_output=True, text=True, env=env)
    return {m["repo_id"]: m for m in json.loads(proc.stdout)}


def _folder(tmp_path, name, files):
    target = tmp_path / "models" / name
    target.mkdir(parents=True)
    for file in files:
        (target / file).write_bytes(b"x" * 64)


def test_scan_separates_adapter_from_model(tmp_path):
    _folder(tmp_path, "Ajax-GGUF", FILES)
    _folder(tmp_path, "some-lora", ("some-lora-f16.gguf",))
    found = _scan(tmp_path)
    roles = {f["name"]: f["role"] for f in found["Ajax-GGUF"]["gguf_files"]}
    assert roles == dict(zip(FILES, ("model", "model", "adapter", "projector")))
    assert found["Ajax-GGUF"]["is_adapter"] is False
    if "some-lora" in found:
        assert found["some-lora"]["is_adapter"] is True


def _vllm_folder(tmp_path, name="Ajax-4bit", adapter=True, router=False):
    _folder(tmp_path, name, ("config.json", "model.safetensors"))
    if router:
        for part in ("ajax-router", "ajax-think-router"):
            sub = tmp_path / "models" / name / "router" / part
            sub.mkdir(parents=True)
            for file in ("adapter_config.json", "adapter_model.safetensors"):
                (sub / file).write_bytes(b"x")
    if adapter:
        sub = tmp_path / "models" / name / "ajax-adapter"
        sub.mkdir()
        for file in ("adapter_config.json", "adapter_model.safetensors"):
            (sub / file).write_bytes(b"x")


def test_scan_finds_adapter_bundled_with_a_base_model(tmp_path):
    _vllm_folder(tmp_path)
    _vllm_folder(tmp_path, "plain-model", adapter=False)
    _folder(tmp_path, "real-adapter", ("adapter_config.json", "adapter_model.safetensors"))
    found = _scan(tmp_path)
    assert found["Ajax-4bit"]["bundled_adapters"] == [str(tmp_path / "models" / "Ajax-4bit" / "ajax-adapter")]
    assert found["Ajax-4bit"]["is_adapter"] is False
    assert found["plain-model"]["bundled_adapters"] == []
    assert found["real-adapter"]["is_adapter"] is True


def test_scan_finds_the_router_without_taking_it_for_the_adapter(tmp_path):
    _vllm_folder(tmp_path, router=True)
    _vllm_folder(tmp_path, "plain-model", adapter=False)
    found = _scan(tmp_path)
    folder = tmp_path / "models" / "Ajax-4bit"
    assert found["Ajax-4bit"]["router_dir"] == str(folder / "router")
    assert found["Ajax-4bit"]["bundled_adapters"] == [str(folder / "ajax-adapter")]
    assert found["plain-model"]["router_dir"] == ""


PANEL = r'''
  import { chromium } from 'playwright';
  const models = JSON.parse(process.env.TEST_MODELS);
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const origin = process.env.ODYSSEUS_TEST_STATIC_ORIGIN;
    await page.goto(origin + '/static/js/cookbook.js');
    const launched = [];
    page.on('request', r => { if (r.url().endsWith('/api/model/serve')) launched.push(r.postDataJSON()); });
    const system = { backend: process.env.TEST_GPU || 'cuda', ...JSON.parse(process.env.TEST_SYSTEM || '{}') };
    await page.route('**/api/**', route => route.fulfill({
      json: route.request().url().includes('/cached') ? { models, host: 'local' }
        : route.request().url().includes('/ajax-router/check') ? { running: process.env.TEST_ROUTER === 'running' }
        : route.request().url().includes('/cookbook/packages') ? { packages: [{ name: 'vllm', installed: true, installed_version: process.env.TEST_VLLM }] }
        : route.request().url().includes('/profiles') ? { system, model_ctx_max: 262144 }
        : { system, models: [], ok: true, session_id: 'serve-test' },
    }));
    const result = await page.evaluate(async ([repos, routerMode, vllm]) => {
      document.body.innerHTML = '<div id="hwfit-list"></div><input id="hwfit-usecase" value="image_gen"><div id="serve-tags"></div><div id="hwfit-cached-list"></div><div id="toast"></div>';
      await import('/static/js/cookbook.js');
      await (await import('/static/js/cookbook-hwfit.js'))._hwfitFetch(true);
      const serve = await import('/static/js/cookbookServe.js');
      const out = {};
      const wait = ms => new Promise(r => setTimeout(r, ms));
      for (const repo of repos) {
        const opened = await serve.openServePanelForRepo(repo);
        let panel = null;
        for (let i = 0; i < 40 && !panel?._cmd; i++) {
          await wait(50);
          panel = document.querySelector(`.memory-item[data-repo="${repo}"] .hwfit-serve-panel`);
        }
        if (!panel) { out[repo] = { opened, list: document.getElementById('hwfit-cached-list').innerText }; continue; }
        const lora = panel.querySelector('[data-field="llama_lora"]');
        if (vllm) await wait(500);
        const first = panel._cmd;
        let mtpOff = '';
        const mtp = panel.querySelector('select[data-field="spec_tokens"]');
        if (vllm && mtp) { mtp.value = '0'; mtp.dispatchEvent(new Event('change', { bubbles: true })); await wait(100); mtpOff = panel._cmd; }
        if (lora) { lora.value = ''; lora.dispatchEvent(new Event('change', { bubbles: true })); await wait(100); }
        const launch = panel.querySelector('.hwfit-serve-launch');
        const router = panel.querySelector('[data-field="ajax_router"]');
        const routerOn = !!router?.checked;
        const context = panel.querySelector('[data-field="ctx"]')?.value;
        if (router && routerMode) {
          router.checked = routerMode !== 'off';
          launch.click();
          await wait(2500);
        }
        out[repo] = {
          opened, cmd: first, mtpOff, without: panel._cmd, lora: !!lora,
          router: routerOn, context, launchDisabled: !!launch?.disabled,
        };
      }
      return out;
    }, [models.map(m => m.repo_id), process.env.TEST_ROUTER || '', process.env.TEST_VLLM || '']);
    result._launched = launched;
    console.log(JSON.stringify(result));
  } finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_panel_builds_the_ajax_command(tmp_path):
    _folder(tmp_path, "Ajax-GGUF", FILES)
    _folder(tmp_path, "Other-GGUF", ("other-Q4_K_M.gguf", "other-lora-f16.gguf"))
    models = [{**m, "status": "ready", "size": "1 GB"} for m in _scan(tmp_path).values()]
    assert {m["repo_id"] for m in models} == {"Ajax-GGUF", "Other-GGUF"}
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    ajax, other = result["Ajax-GGUF"], result["Other-GGUF"]
    assert "cmd" in ajax, ajax
    cmd = ajax["cmd"]
    assert "ajax-base-Q4_K_M.gguf" in cmd.split("--lora")[0]
    assert "ajax-adapter-f32.gguf" in cmd.split("--lora", 1)[1]
    folder = cmd.split("--slot-save-path", 1)[1].split(" --")[0]
    assert "Ajax-GGUF" in folder and ".gguf" not in folder, cmd
    assert "mmproj-ajax-f16.gguf" in cmd.split("--mmproj", 1)[1]
    assert " -ngl " not in cmd  # llama.cpp decides how many layers fit
    assert " -c 65536" in cmd and ajax["context"] == "65536"
    assert "--spec-type draft-mtp" in cmd and "--spec-draft-n-max 3" in cmd
    assert "--alias Ajax" in cmd
    assert _validate_serve_cmd(cmd)
    assert "--lora" not in ajax["without"]
    # Another model keeps its previous behaviour: the adapter is offered, never forced.
    assert other["lora"] is True and "--lora" not in other["cmd"] and "--slot-save-path" not in other["cmd"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("version, on", [("0.36.0", True), ("0.22.0", False), ("", False)])
def test_mtp_follows_the_installed_vllm(tmp_path, version, on):
    _vllm_folder(tmp_path)
    models = [{**m, "status": "ready", "size": "12 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_VLLM": version},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    ajax = json.loads(proc.stdout)["Ajax-4bit"]
    assert ('"num_speculative_tokens":2' in ajax["cmd"]) is on, ajax["cmd"]
    assert "--speculative-config" not in ajax["mtpOff"]
    assert _validate_serve_cmd(ajax["cmd"])


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_panel_builds_the_ajax_vllm_command(tmp_path):
    _vllm_folder(tmp_path)
    _vllm_folder(tmp_path, "plain-model", adapter=False)
    models = [{**m, "status": "ready", "size": "12 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    cmd = result["Ajax-4bit"]["cmd"]
    adapter = tmp_path / "models" / "Ajax-4bit" / "ajax-adapter"
    for part in (
        "VLLM_USE_FLASHINFER_SAMPLER=0 ", "vllm serve", "--served-model-name ajax-without-adapter", f"--enable-lora --lora-modules 'Ajax={adapter}'",
        "--max-model-len 131072", "--gpu-memory-utilization 0.80", "--dtype bfloat16", "--max-num-seqs 8",
        "--attention-backend TRITON_ATTN", "--gdn-prefill-backend triton", "--max-lora-rank 32", "--enable-prefix-caching",
        "--enable-auto-tool-choice --tool-call-parser qwen3_coder",
    ):
        assert part in cmd, (part, cmd)
    assert "--speculative-config" not in cmd
    assert _validate_serve_cmd(cmd)
    other = result["plain-model"]["cmd"]
    assert "--lora-modules" not in other and "--speculative-config" not in other and "triton" not in other.lower()


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_panel_builds_the_ajax_mlx_command(tmp_path):
    _vllm_folder(tmp_path, "Ajax-MLX-4bit", router=True)
    _vllm_folder(tmp_path, "plain-MLX-4bit", adapter=False)
    models = [{**m, "status": "ready", "size": "6 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_GPU": "metal"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    cmd = result["Ajax-MLX-4bit"]["cmd"]
    folder = tmp_path / "models" / "Ajax-MLX-4bit"
    assert "scripts/mlx_vlm_server.py --model" in cmd and str(folder) in cmd, cmd
    assert f"{folder / 'ajax-adapter'}" in cmd.split("--adapter-path", 1)[1], cmd
    assert _validate_serve_cmd(cmd)
    assert "-m mlx_lm.server" in result["plain-MLX-4bit"]["cmd"]
    assert result["Ajax-MLX-4bit"]["router"] is True and result["plain-MLX-4bit"]["router"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("backend, on", [("cuda", True), ("rocm", True), ("vulkan", False), ("cpu_x86", False)])
def test_router_is_on_by_default_where_it_is_fast(tmp_path, backend, on):
    _vllm_folder(tmp_path, "Ajax-9B-GPTQ-Int4", router=True)
    models = [{**m, "status": "ready", "size": "12 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_GPU": backend},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["Ajax-9B-GPTQ-Int4"]["router"] is on


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("router, launched", [
    ("stopped", ["Ajax-MLX-4bit", "Ajax-Router"]), ("running", ["Ajax-MLX-4bit"]), ("off", ["Ajax-MLX-4bit"]),
])
def test_launch_starts_the_router_only_when_needed(tmp_path, router, launched):
    _vllm_folder(tmp_path, "Ajax-MLX-4bit", router=True)
    models = [{**m, "status": "ready", "size": "6 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_GPU": "metal", "TEST_ROUTER": router},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    requests = json.loads(proc.stdout)["_launched"]
    assert [r["repo_id"] for r in requests] == launched
    if router == "stopped":
        start = requests[1]["cmd"]
        assert "scripts/ajax_router_server.py --adapters" in start and str(tmp_path / "models" / "Ajax-MLX-4bit" / "router") in start
        assert "--host 127.0.0.1 --port 8765" in start and _validate_serve_cmd(start)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_context_follows_the_hardware_without_a_click(tmp_path):
    _vllm_folder(tmp_path, "Ajax-9B-GPTQ-Int4")
    models = [{**m, "status": "ready", "size": "12 GB"} for m in _scan(tmp_path).values()]
    found = []
    for vram in (12, 48):
        system = {"gpu_vram_gb": vram, "gpu_count": 1}
        proc = subprocess.run(
            ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
            env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_SYSTEM": json.dumps(system)},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        ajax = json.loads(proc.stdout)["Ajax-9B-GPTQ-Int4"]
        assert f"--max-model-len {ajax['context']} " in ajax["without"]
        assert " --kv-cache-dtype fp8 " in ajax["without"]
        found.append(int(ajax["context"]))
    assert 8192 < found[0] < found[1] <= 262144


STALE = r'''
  import { chromium } from 'playwright';
  const OLD = 'a'.repeat(40), NEW = 'b'.repeat(40), repo = 'org/Ajax-9B-GGUF';
  const files = sha => ['ajax-base-Q4_K_M.gguf', 'ajax-base-Q8_0.gguf'].map(f => ({ name: f, rel_path: `${sha}/${f}`, size_bytes: 6e9, role: 'model', quant: f.includes('Q8') ? 'Q8_0' : 'Q4_K_M' }));
  const row = (sha, lora) => ({ repo_id: repo, size: '7 GB', status: 'ready', is_gguf: true, path: '/hub', gguf_files: [...files(sha), { name: lora, rel_path: `${sha}/${lora}`, size_bytes: 3e8, role: 'adapter' }] });
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
    let asked = 0;
    await page.route('**/api/**', route => route.fulfill({
      json: route.request().url().includes('/cached') ? { models: asked++ ? [row(NEW, 'new-lora.gguf')] : [row(OLD, 'old-lora.gguf')], host: 'local' }
        : { system: { backend: 'cuda' }, models: [] },
    }));
    const cmd = await page.evaluate(async ([repo, saved]) => {
      document.body.innerHTML = '<div id="hwfit-list"></div><div id="serve-tags"></div><div id="hwfit-cached-list"></div><div id="toast"></div>';
      await import('/static/js/cookbook.js');
      const serve = await import('/static/js/cookbookServe.js');
      await serve._fetchCachedModels(true);
      await serve.openServePanelForRepo(repo, saved);
      for (let i = 0; i < 60; i++) {
        const cmd = document.querySelector('.hwfit-serve-panel')?._cmd;
        if (cmd) return cmd;
        await new Promise(r => setTimeout(r, 50));
      }
      return '';
    }, [repo, { backend: 'llamacpp', gguf_file: `${OLD}/ajax-base-Q8_0.gguf`, llama_lora: `${OLD}/old-lora.gguf` }]);
    console.log(JSON.stringify(cmd));
  } finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_launch_uses_the_current_files_after_an_update():
    proc = subprocess.run(["node", "--input-type=module", "--eval", STALE], cwd=ROOT, capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    cmd = json.loads(proc.stdout)
    assert "a" * 40 not in cmd and "b" * 40 + "/ajax-base-Q8_0.gguf" in cmd, cmd
    assert "new-lora.gguf" in cmd.split("--lora", 1)[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("line, percent", [
    ("Downloading bytes: " + "█" * 9 + " " * 32 + " | 2.73GB, 6.31MB/s", 21),
    ("Downloading bytes: " + "█" * 10 + " | 12.3GB, 90MB/s", 90),
    ("Downloading bytes: ████▌     | 1GB", 45), ("Downloading bytes:           | 0.00B", None), ("Fetching 10 files", None),
])
def test_percent_is_read_from_a_bar_without_a_number(line, percent):
    script = f"import {{ barPercent }} from './static/js/cookbookProgressSignal.js'; console.log(JSON.stringify(barPercent({json.dumps(line)})));"
    out = subprocess.run(["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert json.loads(out.stdout) == percent, out.stderr


def test_launch_name_is_the_endpoint_name(tmp_path, monkeypatch):
    import core.database as database
    import routes.model_routes as model_routes
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr(model_routes, "_probe_endpoint", lambda *a, **k: None)
        for name, shown in (("", "Ajax-GGUF"), ("Desk helper", "Desk helper"), ("Second", "Second")):
            request = ServeRequest(repo_id="org/Ajax-GGUF", cmd="llama-server --model /m/a.gguf --port 8000", launch_name=name)
            endpoint_id = _auto_register_llm_endpoint(request, None)
            with factory() as db:
                row = db.get(database.ModelEndpoint, endpoint_id)
                assert row.name == shown and json.loads(row.pinned_models) == ["org/Ajax-GGUF"]


def test_a_router_that_is_too_slow_is_left_alone(monkeypatch):
    import asyncio
    import httpx
    import src.spec_router as router

    calls = []

    class SlowClient:
        def __init__(self, **_): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
        async def post(self, *_, **__):
            calls.append(1)
            raise httpx.ReadTimeout("slow")

    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router")
    monkeypatch.setattr(router.httpx, "AsyncClient", SlowClient)
    monkeypatch.setattr(router, "_slow_answers", 0)
    monkeypatch.setattr(router, "_paused_until", 0.0)
    ask = lambda: asyncio.run(router.spec_route_tools_async("weather?", [], return_decision=True))
    for _ in range(4):
        assert ask() == (set(), False)
    assert len(calls) == 2 and router.paused()
    monkeypatch.setattr(router, "_paused_until", 0.0)
    assert router.enabled()


@pytest.fixture
def starting_router(monkeypatch, tmp_path):
    """A saved router that refuses connections until `up` is set."""
    from types import SimpleNamespace

    import httpx
    import src.settings as settings
    import src.spec_router as router

    state = SimpleNamespace(up=False, calls=0, router=router)

    def reply(request):
        state.calls += 1
        if not state.up:
            raise httpx.ConnectError("refused", request=request)
        question, = json.loads(request.content)["questions"]
        answer = {"tool": {"choice": "t1", "probabilities": {"t1": 0.9}},
                  "thinking": {"choice": "direct", "probabilities": {"direct": 0.9}}}[question]
        return httpx.Response(200, json={"answers": {question: answer}})

    client = httpx.AsyncClient
    monkeypatch.setattr(router.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw))
    for name in ("URL", "MODEL", "TIMEOUT", "MIN_CONF"):
        monkeypatch.delenv(f"ODYSSEUS_SPEC_ROUTER_{name}", raising=False)
    monkeypatch.delenv("ODYSSEUS_SPEC_THINK_ROUTER", raising=False)
    monkeypatch.setattr(router, "_slow_answers", 0)
    monkeypatch.setattr(router, "_paused_until", 0.0)
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    settings._invalidate_caches()
    settings.save_settings({**settings.load_settings(), "ajax_router_url": "http://127.0.0.1:8766"})
    yield state
    settings._invalidate_caches()


async def _ask_both_routers(router, warm_up=False):
    from src.first_prompt_warm_up import warming_up

    warming_up.set(warm_up)
    tools = [{"type": "function", "function": {"name": "web_search"}}]
    picked = await router.spec_route_tools_async("weather?", tools, return_decision=True)
    return picked, await router.route_thinking_async("weather?")


def test_a_warm_up_before_the_router_is_up_does_not_pause_it(starting_router):
    import asyncio

    for _ in range(2):
        assert asyncio.run(_ask_both_routers(starting_router.router, warm_up=True)) == ((set(), False), None)
    assert starting_router.calls == 4 and not starting_router.router.paused()
    starting_router.up = True
    picked, thinking = asyncio.run(_ask_both_routers(starting_router.router))
    assert picked == ({"web_search"}, True) and thinking["think"] is False


def test_a_message_before_the_router_is_up_pauses_it_only_until_it_answers(starting_router):
    import asyncio
    from routes.cookbook_routes import _register_ajax_router

    asyncio.run(_ask_both_routers(starting_router.router))
    assert starting_router.router.paused()
    starting_router.up = True
    _register_ajax_router(ROUTER_CMD, None)
    picked, thinking = asyncio.run(_ask_both_routers(starting_router.router))
    assert picked == ({"web_search"}, True) and thinking["think"] is False


@pytest.mark.parametrize("has_weights", [True, False])
def test_mlx_starts_without_mtp_when_the_download_has_no_mtp_weights(tmp_path, has_weights):
    import runpy
    server = runpy.run_path(str(ROOT / "scripts" / "mlx_vlm_server.py"), run_name="module")
    if has_weights:
        (tmp_path / "mtp.safetensors").write_bytes(b"")
    argv = ["x", "--model", "m", "--draft-model", str(tmp_path), "--draft-kind", "mtp", "--draft-block-size", "3", "--port", "1"]
    assert server["drop_mtp_without_weights"](argv) == (argv if has_weights else ["x", "--model", "m", "--port", "1"])


@pytest.mark.parametrize("model, sees", [("Ajax", True), ("org/Ajax-9B-GGUF", True), ("org/ajaxian-7b", False)])
def test_ajax_gets_pictures(model, sees):
    from src.chat_helpers import is_vision_model
    assert is_vision_model(model) is sees





def test_attachments_are_copied_into_the_workspace_for_one_turn(tmp_path):
    from src.turn_attachments import staged_attachments
    workspace, uploads = tmp_path / "ws", tmp_path / "up"
    workspace.mkdir()
    uploads.mkdir()
    (uploads / "a1").write_text("first")
    (uploads / "b2").write_text("second")
    files = [{"name": "../log.txt", "path": str(uploads / "a1")}, {"name": "log.txt", "path": str(uploads / "b2")},
             {"name": "gone", "path": str(uploads / "none")}]
    with staged_attachments(files, str(workspace)) as staged:
        assert [(workspace / item["path"].removeprefix("/workspace/")).read_text() for item in staged] == ["first", "second"]
        assert all(item["path"].startswith("/workspace/.tmp/attached-") and ".." not in item["path"] for item in staged)
    assert list((workspace / ".tmp").iterdir()) == []
    (workspace / ".tmp").rmdir()
    (workspace / ".tmp").symlink_to(uploads)
    with staged_attachments(files, str(workspace)) as staged:
        assert staged == []
    assert sorted(p.name for p in uploads.iterdir()) == ["a1", "b2"]



def test_auto_context_reaches_the_models_limit_when_it_fits():
    from services.hwfit.models import AJAX_MODELS
    from services.hwfit.profiles import compute_serve_profiles

    gguf = next(m for m in AJAX_MODELS if m["name"].endswith("-GGUF"))
    context = lambda vram: next(p["ctx"] for p in compute_serve_profiles({"gpu_vram_gb": vram}, gguf) if p["key"] == "balanced")
    assert context(96) == 262144 and context(12) < 262144


@pytest.mark.parametrize("health, saved, env, expected", [
    ({"status": "ready", "adapters": {"ajax-router": {}}}, "", None, {"running": True, "url": "http://127.0.0.1:8765", "configured": False}),
    ({"status": "ready", "adapters": {"other": {}}}, "", None, {"running": False, "url": "", "configured": False}),
    (None, "http://old:8765", None, {"running": False, "url": "", "configured": False}),
    (None, "", "http://mine:1", {"running": False, "url": "http://mine:1", "configured": True}),
])
def test_router_check(monkeypatch, health, saved, env, expected):
    import io

    from routes import cookbook_routes
    settings = {"ajax_router_url": saved}
    monkeypatch.setattr("src.settings.load_settings", lambda: dict(settings))
    monkeypatch.setattr("src.settings.save_settings", settings.update)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: settings.get(key, default))
    monkeypatch.delenv("ODYSSEUS_SPEC_ROUTER_MODEL", raising=False)
    monkeypatch.delenv("ODYSSEUS_SPEC_ROUTER_URL", raising=False)
    if env is not None:
        monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", env)

    def answer(url, timeout):
        if health is None:
            raise OSError("refused")
        return io.BytesIO(json.dumps(health).encode())
    monkeypatch.setattr(cookbook_routes.urllib.request, "urlopen", answer)
    assert cookbook_routes._find_ajax_router(None) == expected


def test_mlx_requests_get_their_own_seed():
    import importlib.util
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("mlx_vlm_server_test", ROOT / "scripts" / "mlx_vlm_server.py")
    before = dict(os.environ)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        os.environ.clear()
        os.environ.update(before)
    build = module.random_seed_per_request(lambda request: SimpleNamespace(seed=request.seed))
    silent = SimpleNamespace(seed=0, model_fields_set=set())
    assert len({build(silent).seed for _ in range(20)}) > 15
    assert build(SimpleNamespace(seed=7, model_fields_set={"seed"})).seed == 7


@pytest.mark.parametrize("cmd, expected", [
    ("vllm serve /m/Ajax-4bit --served-model-name ajax-without-adapter --enable-lora --lora-modules 'Ajax=/m/Ajax-4bit/ajax-adapter' --port 8000", "Ajax"),
    ("vllm serve /m/Ajax-4bit --enable-lora --lora-modules style=/m/style --port 8000", "Ajax-4bit"),
    ("llama-server --model /m/a.gguf --lora /m/b.gguf --port 8000", "Ajax-4bit"),
    ("python3 scripts/mlx_vlm_server.py --model '/m/Ajax-MLX-4bit' --adapter-path /m/Ajax-MLX-4bit/ajax-adapter --port 8080", "/m/Ajax-MLX-4bit"),
])
def test_registered_model_name_is_the_adapter(tmp_path, monkeypatch, cmd, expected):
    import core.database as database
    import routes.model_routes as model_routes
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr(model_routes, "_probe_endpoint", lambda *a, **k: None)
        endpoint_id = _auto_register_llm_endpoint(ServeRequest(repo_id="Ajax-4bit", cmd=cmd), None)
        with factory() as db:
            row = db.get(database.ModelEndpoint, endpoint_id)
            assert json.loads(row.pinned_models) == [expected]


@pytest.mark.parametrize("repo, router, expected", [
    ("org/Ajax-GGUF", "http://router", {"org/Ajax-GGUF": "spec"}),
    ("org/Ajax-GGUF", "", {"org/Ajax-GGUF": "spec"}),  # its router may start later
    ("org/other-GGUF", "http://router", None),
])
def test_ajax_is_registered_for_the_router(tmp_path, monkeypatch, repo, router, expected):
    import core.database as database
    import routes.model_routes as model_routes
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint

    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", router)
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr(model_routes, "_probe_endpoint", lambda *a, **k: None)
        request = ServeRequest(repo_id=repo, cmd="llama-server --model /m/a.gguf --port 8000")
        endpoint_id = _auto_register_llm_endpoint(request, None)
        with factory() as db:
            row = db.get(database.ModelEndpoint, endpoint_id)
            assert (json.loads(row.model_tool_modes) if row.model_tool_modes else None) == expected
            row.model_tool_modes = json.dumps({repo: "full"})
            db.commit()
        assert _auto_register_llm_endpoint(request, None) == endpoint_id
        with factory() as db:
            assert json.loads(db.get(database.ModelEndpoint, endpoint_id).model_tool_modes) == {repo: "full"}


def _runner(monkeypatch, tmp_path, repo, cmd, rc=1):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    import routes.cookbook_routes as cookbook_routes

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    copied = []

    async def scp(local_file, *args, **kwargs):
        copied.append(local_file.read_text(encoding="utf-8"))
        return rc, b"", b"fixture: copy intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    endpoint = next(
        route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    request = Request({
        "type": "http", "method": "POST", "scheme": "http",
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 7000),
        "path": "/api/model/serve", "headers": [], "state": {},
        "app": SimpleNamespace(state=SimpleNamespace(
            auth_manager=SimpleNamespace(is_configured=True, is_admin=lambda user: user == "admin")
        )),
    })
    request.state.current_user = "admin"
    asyncio.run(endpoint(request, ServeRequest(
        repo_id=repo, cmd=cmd, remote_host="alice@mac-box.local", platform="macos",
    )))
    if shutil.which("bash"):
        assert subprocess.run(["bash", "-n"], input=copied[0].encode(), capture_output=True).returncode == 0
    assert any(line.startswith((cmd, f"ODYSSEUS_SERVE_CMD='{cmd}'")) for line in copied[0].splitlines())
    return copied[0]


def test_mlx_runner_carries_the_server_helper(monkeypatch, tmp_path):
    cmd = "python3 scripts/mlx_vlm_server.py --model /m/Ajax-MLX-4bit --adapter-path /m/Ajax-MLX-4bit/a --host 0.0.0.0 --port 8080"
    runner = _runner(monkeypatch, tmp_path, "Ajax-MLX-4bit", cmd)
    assert (ROOT / "scripts" / "mlx_vlm_server.py").read_text(encoding="utf-8").rstrip() in runner
    assert "mlx-vlm is not installed" not in runner


ROUTER_CMD = "python3 scripts/ajax_router_server.py --adapters /m/ajax-router-files --host 0.0.0.0 --port 8766"


def test_router_runner_carries_its_installer(monkeypatch, tmp_path):
    assert _validate_serve_cmd(ROUTER_CMD)
    runner = _runner(monkeypatch, tmp_path, "Ajax-Router", ROUTER_CMD)
    assert (ROOT / "scripts" / "ajax_router_server.py").read_text(encoding="utf-8").rstrip() in runner


@pytest.mark.parametrize("remote, expected", [
    (None, "http://127.0.0.1:8766"), ("alice@mac-box.local", "http://mac-box.local:8766"),
])
def test_started_router_is_used_without_any_setting(monkeypatch, tmp_path, remote, expected):
    import src.settings as settings
    from routes.cookbook_routes import _register_ajax_router
    from src import spec_router

    monkeypatch.delenv("ODYSSEUS_SPEC_ROUTER_URL", raising=False)
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    settings._invalidate_caches()
    try:
        assert spec_router.enabled() is False
        _register_ajax_router(ROUTER_CMD, remote)
        assert spec_router.router_url() == expected and spec_router.think_router_enabled()
        monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://mine:1")
        assert spec_router.router_url() == "http://mine:1"
        monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "")
        assert spec_router.enabled() is False
    finally:
        settings._invalidate_caches()


@pytest.mark.parametrize("text, ok", [("uv 0.12.19 (x)", True), ("uv 0.14.0", True), ("uv 0.12.5", False), ("", False)])
def test_router_installer_checks_uv(text, ok):
    assert _router_installer().uv_is_new_enough(text) is ok


def _router_installer():
    import importlib.util

    spec = importlib.util.spec_from_file_location("ajax_router_server_test", ROOT / "scripts" / "ajax_router_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("nvidia, rocm, amd", [(False, True, True), (True, True, False), (False, False, False)])
def test_router_installs_the_amd_pytorch_only_on_amd(monkeypatch, tmp_path, nvidia, rocm, amd):
    router = _router_installer()
    commands = []
    monkeypatch.setattr(router, "find_uv", lambda home: "uv")
    monkeypatch.setattr(router, "run", lambda *cmd, cwd=None: commands.append([str(part) for part in cmd]))
    monkeypatch.setattr(router.platform, "system", lambda: "Linux")
    monkeypatch.setattr(router.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(router.shutil, "which", lambda name: name if name == "git" or nvidia else None)
    monkeypatch.setattr(router.os, "access", lambda path, mode: path == "/dev/kfd" and rocm)
    code = tmp_path / f"server-{router.SERVER_COMMIT[:8]}"
    code.mkdir()
    (code / "uv.lock").write_text(
        "".join(f'name = "{name}"\n' for name in ("numpy", "nvidia-cublas", "cuda-toolkit", "torch", "torchvision")),
        encoding="utf-8")

    router.install(tmp_path)

    sync = next(cmd for cmd in commands if cmd[:2] == ["uv", "sync"])
    skipped = [sync[i + 1] for i, part in enumerate(sync) if part == "--no-install-package"]
    torch = [cmd for cmd in commands if cmd[:3] == ["uv", "pip", "install"]]
    assert skipped == (["nvidia-cublas", "cuda-toolkit", "torch", "torchvision"] if amd else [])
    assert ("cuda" in sync) is nvidia and ("--inexact" in sync) is amd
    assert sync[sync.index("--python") + 1] == ">=3.12,<3.15"  # the pinned PyTorch has no build for a newer one
    assert len(torch) == amd
    if amd:  # never the environment Odysseus itself runs in
        assert torch[0][torch[0].index("--python") + 1].startswith(str(code))
        assert set(router.AMD_TORCH) <= set(torch[0])


def _hub_repo(tmp_path, repo, files, hub="home/hub"):
    """The layout `hf download` leaves: real files in blobs/, links in snapshots/<revision>/."""
    base = tmp_path / hub / ("models--" + repo.replace("/", "--"))
    snapshot = base / "snapshots" / "abc123"
    (base / "blobs").mkdir(parents=True)
    for number, file in enumerate(files):
        (base / "blobs" / str(number)).write_bytes(b"x" * 64)
        (snapshot / file).parent.mkdir(parents=True, exist_ok=True)
        (snapshot / file).symlink_to(base / "blobs" / str(number))
    return snapshot


ROUTER = tuple(f"router/{part}/{file}" for part in ("ajax-router", "ajax-think-router")
               for file in ("adapter_config.json", "adapter_model.safetensors"))
ADAPTER = ("ajax-adapter/adapter_config.json", "ajax-adapter/adapter_model.safetensors")


def test_downloaded_repos_have_adapter_and_router(tmp_path):
    gguf = _hub_repo(tmp_path, "org/Ajax-9B-GGUF", ("ajax-base-Q4_K_M.gguf", *FILES[2:], *ROUTER))
    folders = {name: _hub_repo(tmp_path, f"org/{name}", ("config.json", "model.safetensors", *ADAPTER, *ROUTER))
               for name in ("Ajax-9B", "Ajax-9B-GPTQ-Int4", "Ajax-9B-MLX-4bit", "Ajax-9B-MLX-8bit")}
    found = _scan(tmp_path)
    assert found["org/Ajax-9B-GGUF"]["router_dir"] == str(gguf / "router")
    assert sorted(f["role"] for f in found["org/Ajax-9B-GGUF"]["gguf_files"]) == ["adapter", "model", "projector"]
    for name, folder in folders.items():
        model = found[f"org/{name}"]
        assert model["is_adapter"] is False and model["router_dir"] == str(folder / "router")
        assert model["bundled_adapters"] == [str(folder / "ajax-adapter")]


def _node(expression):
    code = f"import * as a from '{(ROOT / 'static/js/cookbookAjax.js').as_uri()}'; console.log(JSON.stringify({expression}))"
    proc = subprocess.run(["node", "--input-type=module", "--eval", code], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_gguf_download_keeps_everything_but_the_other_size():
    from fnmatch import fnmatch
    for include, kept, dropped in (("*Q4_K_M*.gguf", FILES[0], FILES[1]), ("*Q8_0*.gguf", FILES[1], FILES[0])):
        wanted = _node(f"a.ajaxDownloadFilter('org/Ajax-9B-GGUF', '{include}')")
        assert set(wanted) == {"exclude"}
        left = [f for f in (*FILES, *ROUTER, "README.md") if not fnmatch(f, wanted["exclude"])]
        assert kept in left and dropped not in left and len(left) == len(FILES) + len(ROUTER)
    assert _node("a.ajaxDownloadFilter('org/other-GGUF', '*Q4_K_M*.gguf')") == {"include": "*Q4_K_M*.gguf"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
@pytest.mark.parametrize("system, platform, expected, on_ram", [
    ("{backend:'metal',total_ram_gb:16}", "", ["mlx-4bit", "mlx-8bit", "gguf-q4", "gguf-q8"], False),
    ("{backend:'metal',total_ram_gb:64}", "", ["mlx-8bit", "mlx-4bit", "gguf-q8", "gguf-q4"], False),
    ("{backend:'cuda',gpus:[{vram_gb:48}]}", "", ["gptq-int4", "full", "gguf-q8", "gguf-q4"], False),
    ("{backend:'cuda',gpus:[{vram_gb:48}]}", "windows", ["gguf-q8", "gguf-q4"], False),
    ("{backend:'cuda',gpus:[{vram_gb:23.9},{vram_gb:23.9}]}", "", ["gptq-int4", "gguf-q8", "gguf-q4"], False),
    ("{backend:'cuda',gpus:[{vram_gb:12}],total_ram_gb:64}", "", ["gguf-q4", "gguf-q8"], False),
    ("{backend:'rocm',gpus:[{vram_gb:96}]}", "", ["gguf-q8", "gguf-q4"], False),
    ("{backend:'cuda',gpus:[{vram_gb:6}],total_ram_gb:64}", "", ["gguf-q8", "gguf-q4"], True),
    ("{backend:'cpu_x86',total_ram_gb:16}", "", ["gguf-q4", "gguf-q8"], True),
])
def test_versions_follow_the_hardware(system, platform, expected, on_ram):
    assert _node(f"a.ajaxVersionsFor({system}, '{platform}')") == {"ids": expected, "onRam": on_ram}


def test_download_passes_the_exclude_pattern(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from routes.cookbook_helpers import ModelDownloadRequest, _validate_include
    assert ModelDownloadRequest(repo_id="org/x", exclude="*Q8_0.gguf").exclude == "*Q8_0.gguf"
    with pytest.raises(HTTPException):
        _validate_include("*'; rm -rf ~")
    source = (ROOT / "routes" / "cookbook_routes.py").read_text(encoding="utf-8")
    assert "_validate_include(req.exclude)" in source and "--exclude {shlex.quote(req.exclude)}" in source


def test_the_routers_own_repo_can_be_started(tmp_path):
    folder = _hub_repo(tmp_path, "org/Ajax-Router", tuple(f.removeprefix("router/") for f in ROUTER))
    model = _scan(tmp_path)["org/Ajax-Router"]
    assert model["is_adapter"] is True and model["router_dir"] == str(folder)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_version_is_ready_only_with_model_and_adapter():
    versions = "Object.fromEntries(a.AJAX_VERSIONS.map(v => [v.id, a.ajaxVersionReady(v, m)]))"
    def ready(model):
        return {k for k, v in _node(f"((m) => {versions})({json.dumps(model)})").items() if v}
    q4 = {"role": "model", "name": FILES[0]}
    adapter = {"role": "adapter", "name": FILES[2]}
    gguf = {"repo_id": "org/Ajax-9B-GGUF", "status": "ready"}
    assert ready({**gguf, "gguf_files": [q4, adapter]}) == {"gguf-q4"}
    assert ready({**gguf, "gguf_files": [q4]}) == ready(gguf) == set()
    assert ready({**gguf, "status": "downloading", "gguf_files": [q4, adapter]}) == set()
    assert ready({"repo_id": "org/Ajax-9B", "status": "ready", "bundled_adapters": ["/x"], "size": "18.3 GB"}) == {"full"}
    assert ready({"repo_id": "org/Ajax-9B", "status": "ready", "bundled_adapters": ["/x"], "size": "351 MB"}) == set()
    assert ready({"repo_id": "org/Ajax-9B", "status": "ready"}) == set()


def test_two_machines_checked_at_once_keep_their_own_hardware(monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from services.hwfit import hardware
    def slow_ram():
        time.sleep(0.02)
        return float(hardware._scan.get().host[-1])
    monkeypatch.setattr(hardware, "_cache_by_host", {})
    monkeypatch.setattr(hardware.remote_facts, "gather", lambda host, port: {})
    monkeypatch.setattr(hardware, "_run", lambda cmd: None)
    monkeypatch.setattr(hardware, "_get_ram_gb", slow_ram)
    monkeypatch.setattr(hardware, "_get_available_ram_gb", slow_ram)
    for probe in ("_detect_apple_silicon", "_detect_nvidia", "_detect_amd"):
        monkeypatch.setattr(hardware, probe, lambda: None)
    hosts = [f"user@host{n}" for n in range(1, 5)]
    with ThreadPoolExecutor(4) as pool:
        found = list(pool.map(lambda host: hardware.detect_system(host=host, platform="linux"), hosts))
    assert [f["total_ram_gb"] for f in found] == [1.0, 2.0, 3.0, 4.0]
    assert [f["available_ram_gb"] for f in found] == [1.0, 2.0, 3.0, 4.0]


def test_downloads_in_a_chosen_folder_are_found(tmp_path):
    files = ("config.json", "model.safetensors", *ADAPTER)
    _hub_repo(tmp_path, "org/Ajax-9B-MLX-4bit", files, hub="models/hub")
    _hub_repo(tmp_path, "org/Ajax-9B", ("README.md",))
    _hub_repo(tmp_path, "org/Ajax-9B", files, hub="models/hub")
    for blob in (tmp_path / "models/hub/models--org--Ajax-9B/blobs").iterdir():
        blob.write_bytes(b"x" * 2 ** 20)
    _folder(tmp_path, "plain-model", ("config.json", "model.safetensors"))
    found = _scan(tmp_path)
    assert set(found) == {"org/Ajax-9B-MLX-4bit", "org/Ajax-9B", "plain-model"}
    hub = str(tmp_path / "models" / "hub")
    for name in ("org/Ajax-9B-MLX-4bit", "org/Ajax-9B"):
        assert found[name]["hub_dir"] == found[name]["path"] == hub and found[name]["bundled_adapters"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_launch_uses_the_folder_a_model_was_downloaded_to(tmp_path):
    files = ("config.json", "model.safetensors", *ADAPTER)
    _hub_repo(tmp_path, "org/Ajax-9B", files, hub="models/hub")
    _hub_repo(tmp_path, "org/Ajax-9B-GPTQ-Int4", files)
    models = [{**m, "status": "ready", "size": "12 GB"} for m in _scan(tmp_path).values()]
    proc = subprocess.run(
        ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
        env={**os.environ, "TEST_MODELS": json.dumps(models)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    cmd = result["org/Ajax-9B"]["cmd"]
    assert cmd.startswith("HF_HUB_CACHE=") and str(tmp_path / "models" / "hub") in cmd.split("vllm serve")[0]
    assert _validate_serve_cmd(cmd)
    assert "HF_HUB_CACHE" not in result["org/Ajax-9B-GPTQ-Int4"]["cmd"]


@pytest.mark.parametrize("system, expected", [
    ({"backend": "metal", "gpu_vram_gb": 48, "unified_memory": True}, {"-GGUF": "Q4_K_M", "-MLX-4bit": "mlx-4bit", "-MLX-8bit": "mlx-8bit"}),
    ({"backend": "rocm", "gpu_family": "rdna", "gpu_vram_gb": 96}, {"-GGUF": "Q4_K_M"}),
    ({"backend": "cuda", "gpu_vram_gb": 48}, {"": "BF16", "-GPTQ-Int4": "GPTQ-Int4", "-GGUF": "Q4_K_M"}),
    ({"backend": "cuda", "gpu_vram_gb": 192, "gpu_count": 4}, {"": "BF16", "-GPTQ-Int4": "GPTQ-Int4"}),
])
def test_scan_lists_the_ajax_versions_a_machine_can_run(monkeypatch, system, expected):
    from services.hwfit import fit, models

    monkeypatch.setattr(fit, "get_models", lambda: [dict(m) for m in models.AJAX_MODELS])
    rows = fit.rank_models({"has_gpu": True, "gpu_count": 1, "total_ram_gb": 64, "available_ram_gb": 48, **system})
    assert {r["name"].removeprefix("pewdsiepie/Ajax-9B"): r["quant"] for r in rows} == expected


def test_full_ajax_is_not_offered_as_a_small_model(monkeypatch):
    from services.hwfit import fit, models

    monkeypatch.setattr(fit, "get_models", lambda: [dict(models.AJAX_MODELS[0])])
    rows = fit.rank_models({"has_gpu": True, "gpu_count": 1, "backend": "cuda", "gpu_vram_gb": 12, "total_ram_gb": 32, "available_ram_gb": 20})
    assert rows[0]["fit_level"] == "too_tight"


@pytest.mark.parametrize("help_text, starts", [("--spec-type [none|draft-mtp]", True), ("--spec-type [none|ngram-mod]", False)])
def test_old_llama_server_is_named_as_the_problem(tmp_path, help_text, starts):
    import os
    from routes.cookbook_helpers import _append_llama_server_mtp_check_lines

    fake = tmp_path / "llama-server"
    fake.write_text(f'#!/bin/bash\n[ "$1" = --help ] && echo "{help_text}" && exit\necho started\n')
    fake.chmod(0o755)
    lines = []
    _append_llama_server_mtp_check_lines(lines)
    script = "\n".join([*lines, "llama-server --spec-type draft-mtp"]).replace("exec bash -i", "exit 1")
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert ("started" in out.stdout) is starts
    assert ("too old" in out.stdout) is not starts


def test_mac_server_keeps_the_model_and_adapter_it_was_started_with():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "scripts" / "mlx_vlm_server.py"
    spec = importlib.util.spec_from_file_location("mlx_vlm_server_script", path)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    argv = ["serve", "--model", "org/tuned", "--adapter-path=/adapter"]
    assert server.option(argv, "--model") == "org/tuned"
    assert server.option(argv, "--adapter-path") == "/adapter"
    assert server.option(argv, "--port") is None
    calls = []
    load = server.keep_started_model(lambda *a, **k: calls.append((a, k)), "org/tuned", "/adapter")
    load("org/other", None, model_kind="text_generation")
    load("org/tuned")
    load("org/voice", model_kind="audio_stt")
    assert [call[0] for call in calls] == [("org/tuned", "/adapter"), ("org/tuned", "/adapter"), ("org/voice",)]


def test_router_gets_the_start_and_end_of_a_long_message():
    from src.spec_router import _shortened
    assert _shortened("short question") == "short question"
    long = "What is in this file? " + "7,3." * 9000 + " the end"
    assert len(_shortened(long)) < 5600
    assert _shortened(long).startswith("What is in this file?") and _shortened(long).endswith("the end")



def test_the_mlx_server_passes_on_arguments_it_cannot_convert():
    import ast
    import runpy

    server = runpy.run_path(str(ROOT / "scripts" / "mlx_vlm_server.py"), run_name="module")
    read = server["keep_unreadable_arguments"](lambda value, *_: ast.literal_eval(value))
    assert read("2027-01-14T15:00", "local_start", {}) == "2027-01-14T15:00"
    assert read('{"date": "2027-01-14"}', "local_start", {}) == {"date": "2027-01-14"}


def test_mlx_server_installs_into_its_own_folder_once(monkeypatch, tmp_path):
    import runpy
    from types import SimpleNamespace

    server = runpy.run_path(str(ROOT / "scripts" / "mlx_vlm_server.py"), run_name="module")
    ran = []

    def fake_run(cmd, **_kwargs):
        ran.append(cmd)
        if "venv" in cmd:
            python = Path(cmd[-1]) / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.touch()
        return SimpleNamespace(returncode=1 if fail and "install" in cmd else 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv")
    fail = True
    with pytest.raises(SystemExit):
        server["private_python"](tmp_path)
    fail = False
    python = server["private_python"](tmp_path)
    assert python.is_file() and tmp_path in python.parents
    assert any(server["MLX_VLM"] in cmd for cmd in ran)
    count = len(ran)
    assert server["private_python"](tmp_path) == python and len(ran) == count


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_gguf_context_uses_what_ajax_really_needs(tmp_path):
    _hub_repo(tmp_path, "org/Ajax-9B-GGUF", ("ajax-base-Q8_0.gguf", *FILES[2:]))
    models = list(_scan(tmp_path).values())
    for model in models:
        model.update(status="ready", size="11 GB")
        for file in model["gguf_files"]:
            file["size_bytes"] = 9_786_000_000 if file["role"] == "model" else file["size_bytes"]
    found = []
    for vram in (13, 34):
        system = {"backend": "vulkan", "has_gpu": True, "gpu_vram_gb": vram, "gpu_count": 1, "total_ram_gb": 60, "available_ram_gb": 45}
        proc = subprocess.run(
            ["node", "--input-type=module", "--eval", PANEL], cwd=ROOT, capture_output=True, text=True, timeout=40,
            env={**os.environ, "TEST_MODELS": json.dumps(models), "TEST_SYSTEM": json.dumps(system)},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        ajax = json.loads(proc.stdout)["org/Ajax-9B-GGUF"]
        assert " -ngl " not in ajax["cmd"]
        found.append(int(re.search(r" -c (\d+) ", ajax["cmd"]).group(1)))
    assert 8192 <= found[0] < 65536 < found[1] <= 262144, found


OLD_SCAN = r'''
  import { chromium } from 'playwright';
  const repo = 'org/Ajax-9B-GGUF', sys = backend => ({ backend, has_gpu: true, gpu_vram_gb: 34, gpu_count: 1, total_ram_gb: 60, available_ram_gb: 45 });
  const row = { repo_id: repo, size: '11 GB', status: 'ready', is_gguf: true, path: '/hub', gguf_files: [{ name: 'ajax-base-Q8_0.gguf', rel_path: 'a/ajax-base-Q8_0.gguf', size_bytes: 9786000000, role: 'model', quant: 'Q8_0' }] };
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
    await page.route('**/api/**', route => {
      const url = route.request().url();
      return route.fulfill({ json: url.includes('/cached') ? { models: [row], host: 'local' } : url.includes('/hwfit/system') ? sys('vulkan') : { system: sys('cpu_x86'), models: [] } });
    });
    const out = await page.evaluate(async ([repo, picks]) => {
      const cmds = [];
      document.body.innerHTML = '<div id="hwfit-list"></div><input id="hwfit-usecase"><div id="serve-tags"></div><div id="hwfit-cached-list"></div><div id="toast"></div>';
      await import('/static/js/cookbook.js');
      const hw = await import('/static/js/cookbook-hwfit.js');
      const serve = await import('/static/js/cookbookServe.js');
      await hw._hwfitFetch(true);
      hw._hwfitCache._saved = true;
      await serve._fetchCachedModels(true);
      for (const saved of picks) {
        document.querySelector('.hwfit-serve-panel')?.remove();
        await serve.openServePanelForRepo(repo, { backend: 'llamacpp', ...saved });
        let cmd = '';
        for (let i = 0; i < 80 && !cmd; i++) { cmd = document.querySelector('.hwfit-serve-panel')?._cmd || ''; await new Promise(r => setTimeout(r, 50)); }
        cmds.push(cmd);
      }
      return cmds;
    }, [repo, [{ llama_mode: 'cpu' }, { llama_mode: 'cpu', llama_mode_picked: '1' }]]);
    console.log(JSON.stringify(out));
  } finally { await browser.close(); }
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_launch_checks_the_hardware_again_instead_of_trusting_an_old_scan():
    proc = subprocess.run(["node", "--input-type=module", "--eval", OLD_SCAN], cwd=ROOT, capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    unpicked, picked = json.loads(proc.stdout)
    assert " -ngl " not in unpicked, unpicked
    assert " -ngl 0 " in picked, picked


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_launch_that_installs_vllm_uses_the_newest_versions_mtp():
    source = (ROOT / "static/js/cookbookAjax.js").read_text(encoding="utf-8")
    start = source.index("export function ajaxVllmMtp")
    function = source[start:source.index("\n}\n", start) + 3].replace("export ", "")
    script = function + "console.log(ajaxVllmMtp('', true), ajaxVllmMtp(''), ajaxVllmMtp('0.35.1', false), ajaxVllmMtp('0.36.0'))"
    result = subprocess.run(["node", "--eval", script], capture_output=True, text=True, timeout=40)
    assert result.stdout.split() == ["2", "0", "0", "2"], result.stderr


def test_stop_all_includes_models_that_finished_loading():
    source = (ROOT / "static/js/cookbookRunning.js").read_text(encoding="utf-8")
    handler = source[source.index("querySelectorAll('[data-stop-server]')"):][:900]
    assert "_isLiveTask(t)" in handler
    live = (ROOT / "static/js/cookbook/domain/running/taskPresentation.js").read_text(encoding="utf-8")
    assert "['running', 'ready'," in live[live.index("function _isLiveTask("):][:200]


def test_engine_and_router_wait_for_each_others_downloads():
    from routes import cookbook_helpers
    lines = Path(cookbook_helpers.__file__).read_text(encoding="utf-8")
    router = (ROOT / "scripts/ajax_router_server.py").read_text(encoding="utf-8")
    assert lines.index("UV_LOCK_TIMEOUT") < lines.index('uv" pip install --prerelease=allow')
    assert router.index("UV_LOCK_TIMEOUT") < router.index('run(uv, "sync"')


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_this_computer_is_one_group_however_it_was_saved():
    source = (ROOT / "static/js/cookbookRunning.js").read_text(encoding="utf-8")
    start = source.index("function _taskServerKey(")
    function = source[start:source.index("\n}\n", start) + 3]
    script = function + "console.log(JSON.stringify([{}, {remoteServerKey: 'local'}, {remoteHost: 'me@box'}].map(_taskServerKey)))"
    result = subprocess.run(["node", "--eval", script], capture_output=True, text=True, timeout=40)
    assert result.stdout.strip() == '["","","me@box"]', result.stderr


@pytest.mark.parametrize("cmd", [
    "python3 -m sglang.launch_server --model-path org/model --port 8000",
    "python3 -m mlx_lm.server --model org/model --port 8000",
])
def test_a_taken_port_stops_the_launch_before_an_engine_is_installed(monkeypatch, tmp_path, cmd):
    runner = _runner(monkeypatch, tmp_path, "org/model", cmd)
    taken = runner.index("raise SystemExit(98)")
    stop = runner.index('=== Process exited with code $ODYSSEUS_PREFLIGHT_EXIT ===')
    assert taken < stop < runner.index("[odysseus] Installing ")


@pytest.mark.parametrize("log, answers, saved", [
    ({"state": "alive", "output": "=== Process exited with code 1 ==="}, False, False),
    ({"state": "gone", "output": ""}, False, False),
    ({"state": "alive", "output": "Router ready"}, True, True),
])
def test_only_a_router_that_answers_replaces_the_saved_one(monkeypatch, log, answers, saved):
    import asyncio
    from routes import cookbook_routes

    async def no_wait(seconds):
        return None

    registered = []
    monkeypatch.setattr(cookbook_routes, "task_log", lambda tasks, session_id: log)
    monkeypatch.setattr(cookbook_routes, "_ajax_router_alive", lambda url, adapter: answers)
    monkeypatch.setattr(cookbook_routes, "_register_ajax_router", lambda cmd, remote: registered.append(remote))
    serve = next(route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
                 if route.path == "/api/model/serve" and "POST" in route.methods)
    save = dict(zip(serve.__code__.co_freevars, serve.__closure__))["_save_ajax_router_when_ready"].cell_contents
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    asyncio.run(save(ROUTER_CMD, "serve-router", "gpu-box", None, False))
    assert registered == (["gpu-box"] if saved else [])
