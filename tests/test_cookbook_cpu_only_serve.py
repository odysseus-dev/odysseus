"""Regression guard for issue #1291 - CPU-only serve still emitted GPU-only flags.

The llama.cpp serve command builder (static/js/cookbook.js) added
`--flash-attn on` and exported `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` from
independent toggles, so a CPU-only config (`-ngl 0`, often with flash-attn left
on by an Auto profile) produced a command that mixes "zero GPU layers" with
CUDA/flash-attn and fails to start. The builder now drops those GPU-only flags
when ngl == 0, per the maintainer's guidance.

Run the real command builder in Chromium with controlled hardware scan results.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from routes.cookbook_helpers import _powershell_serve_statement, _validate_serve_cmd

SRC = Path(__file__).resolve().parent.parent / "static/js/cookbook.js"
SERVE_SRC = Path(__file__).resolve().parent.parent / "static/js/cookbookServe.js"
GGUF_FILES_SRC = Path(__file__).resolve().parent.parent / "static/js/cookbook/domain/serve/ggufFiles.js"
ROOT = SRC.parent.parent.parent
ROUTES_SRC = ROOT / "routes/cookbook_routes.py"

@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_llamacpp_gpu_prefix_matches_launch_target_and_mode():
    script = r'''
      import { chromium } from 'playwright';
      const browser = await chromium.launch();
      try {
        const page = await browser.newPage();
        await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
        let scanBackend = 'cuda';
        await page.route('**/api/**', route => route.fulfill({
          json: { system: { backend: scanBackend }, models: [] },
        }));
        const build = async (scanHost, targetHost, localPlatform, llamaMode) => page.evaluate(
          async ({ scanHost, targetHost, localPlatform, llamaMode }) => {
            document.body.innerHTML = '<div id="hwfit-list"></div><input id="hwfit-usecase" value="image_gen">';
            const { _buildServeCmd, _envState } = await import('/static/js/cookbook.js');
            const { _hwfitFetch, _hwfitCache: previous } = await import('/static/js/cookbook-hwfit.js');
            Object.assign(_envState, {
              remoteHost: scanHost, hostPlatform: localPlatform,
              servers: [{ host: 'winbox', platform: 'windows' }, { host: 'other', platform: 'windows' }],
            });
            await _hwfitFetch(true);
            const { _hwfitCache: current } = await import('/static/js/cookbook-hwfit.js');
            if (!current || previous === current || current._scannedHost !== scanHost) {
              throw new Error('test scan did not populate hardware state');
            }
            return _buildServeCmd({
              host: targetHost, gpus: '0,2', llama_mode: llamaMode, flash_attn: true,
              _gguf_path: targetHost || localPlatform === 'windows' ? 'C:/Models/m.gguf' : '/models/m.gguf',
            }, 'example/model', 'llamacpp');
          }, { scanHost, targetHost, localPlatform, llamaMode }
        );
        const commands = {
          cuda: await build('winbox', 'winbox', '', 'gpu'),
          unified: await build('winbox', 'winbox', '', 'unified'),
          cpu: await build('winbox', 'winbox', '', 'cpu'),
          stale: await build('winbox', 'other', '', 'unified'),
          linux: await build('', '', '', 'unified'),
          linuxGpu: await build('', '', '', 'gpu'),
          linuxCpu: await build('', '', '', 'cpu'),
          localWin: await build('', '', 'windows', 'unified'),
        };
        scanBackend = 'rocm';
        commands.rocm = await build('winbox', 'winbox', '', 'unified');
        scanBackend = 'vulkan';
        commands.vulkan = await build('winbox', 'winbox', '', 'unified');
        console.log(JSON.stringify(commands));
      } finally { await browser.close(); }
    '''
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cmds = json.loads(result.stdout)
    remote = 'llama-server --model "C:/Models/m.gguf"'
    assert cmds["cuda"].startswith(f"CUDA_VISIBLE_DEVICES=0,2 {remote} ")
    assert cmds["unified"].startswith(f"GGML_CUDA_ENABLE_UNIFIED_MEMORY=1 CUDA_VISIBLE_DEVICES=0,2 {remote} ")
    assert cmds["rocm"].startswith(f"HIP_VISIBLE_DEVICES=0,2 {remote} ")
    for mode in ("cpu", "stale", "vulkan"):
        assert cmds[mode].startswith(f"{remote} ")
    assert " -ngl 0 " in cmds["cpu"]
    assert " --flash-attn" not in cmds["cpu"] and " --flash_attn" not in cmds["cpu"]
    for mode in ("linux", "localWin"):
        assert cmds[mode].startswith("GGML_CUDA_ENABLE_UNIFIED_MEMORY=1 CUDA_VISIBLE_DEVICES=0,2 llama-server ")
        assert _validate_serve_cmd(cmds[mode])
        assert " -ngl 99 " in cmds[mode]
    # llama.cpp fits the layers to the GPU, but only when no number is given.
    assert " -ngl" not in cmds["linuxGpu"] and _validate_serve_cmd(cmds["linuxGpu"])
    assert " -ngl 0 " in cmds["linuxCpu"]
    assert _powershell_serve_statement(_validate_serve_cmd(cmds["unified"])).startswith(
        "$env:GGML_CUDA_ENABLE_UNIFIED_MEMORY = '1'; $env:CUDA_VISIBLE_DEVICES = '0,2'; "
        "& 'llama-server' '--model' 'C:/Models/m.gguf' "
    )
    # Only a server on another host has to accept connections from outside it.
    for mode, cmd in cmds.items():
        local = mode in ("linux", "linuxGpu", "linuxCpu", "localWin")
        assert f" --host {'127.0.0.1' if local else '0.0.0.0'} " in cmd, mode


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_every_backend_listens_on_this_computer_only_unless_a_host_is_chosen():
    script = r'''
      import { chromium } from 'playwright';
      const browser = await chromium.launch();
      try {
        const page = await browser.newPage();
        await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
        await page.route('**/api/**', route => route.fulfill({ json: {} }));
        console.log(JSON.stringify(await page.evaluate(async () => {
          const { _buildServeCmd } = await import('/static/js/cookbook.js');
          const made = {};
          for (const backend of ['vllm', 'sglang', 'llamacpp', 'diffusers', 'mlx', 'mlx_image']) {
            made[backend] = ['', 'me@gpu-box'].map(host => _buildServeCmd({ host, _gguf_path: '/m.gguf' }, 'org/model', backend));
          }
          made.ollama = ['', 'me@gpu-box'].map(host => _buildServeCmd({ host, port: '11500' }, '', 'ollama'));
          return made;
        })));
      } finally { await browser.close(); }
    '''
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for backend, (local, remote) in json.loads(result.stdout).items():
        flag = "OLLAMA_HOST=" if backend == "ollama" else "--host "
        assert f"{flag}127.0.0.1" in local and "0.0.0.0" not in local, backend
        assert f"{flag}0.0.0.0" in remote, backend


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_the_model_list_downloads_for_the_selected_server_profile():
    script = r'''
      import { chromium } from 'playwright';
      const browser = await chromium.launch();
      try {
        const page = await browser.newPage();
        const errors = [], started = [];
        page.on('pageerror', error => errors.push(String(error)));
        await page.goto(process.env.ODYSSEUS_TEST_STATIC_ORIGIN + '/static/js/cookbook.js');
        await page.route('**/api/**', route => {
          if (route.request().url().endsWith('/api/model/download')) started.push(route.request().postDataJSON());
          return route.fulfill({ json: { ok: true, session_id: 'cookbook-1' } });
        });
        await page.evaluate(async () => {
          const { _envState, _serverKey } = await import('/static/js/cookbook.js');
          _envState.servers = [
            { name: 'Local', host: '', downloadDir: '/models' },
            { name: 'first', host: 'me@gpu-box', port: '22', downloadDir: '/first' },
            { name: 'second', host: 'me@gpu-box', port: '2222', downloadDir: '/second' },
          ];
          const key = _serverKey(_envState.servers[2]);
          document.body.innerHTML = '<div id="toast"></div><div class="hwfit-list"><div class="hwfit-row"></div></div>'
            + '<select id="hwfit-server-select"><option value="local"><option></select>';
          document.querySelector('option:last-child').value = key;
          const { _expandModelRow } = await import('/static/js/cookbook-hwfit.js');
          _expandModelRow(document.querySelector('.hwfit-row'), { name: 'qwen2.5:7b' });
        });
        for (const option of [0, 1]) {
          await page.selectOption('#hwfit-server-select', { index: option });
          await page.click('.hwfit-dl-btn');
          await page.waitForTimeout(300);
        }
        console.log(JSON.stringify({ errors, started }));
      } finally { await browser.close(); }
    '''
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", script], cwd=ROOT, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    seen = json.loads(result.stdout)
    assert seen["errors"] == []
    local, remote = seen["started"]
    assert local == {"repo_id": "qwen2.5:7b", "backend": "ollama", "local_dir": "/models"}
    assert (remote["remote_host"], remote["remote_server_name"]) == ("me@gpu-box", "second")
    assert (remote["ssh_port"], remote["local_dir"]) == ("2222", "/second")


def test_diffusers_is_not_blocked_on_windows_dependencies_panel():
    text = SRC.read_text(encoding="utf-8")

    assert "const _winUnsupported = new Set(['vllm', 'rembg', 'gfpgan']);" in text
    assert "new Set(['diffusers'" not in text


def test_diffusers_is_available_only_on_local_windows_serve_panel():
    text = SERVE_SRC.read_text(encoding="utf-8")

    assert "function _remoteWindowsDiffusersUnsupported(target)" in text
    assert "return !!(target?.host && target?.platform === 'windows');" in text
    assert "if (_remoteWindowsDiffusersUnsupported(target)) return [['llamacpp','llama.cpp']];" in text
    assert "return [['llamacpp','llama.cpp'],['diffusers','Diffusers']];" in text
    assert "Diffusers serving is not supported on remote Windows servers yet." in text


def test_windows_diffusers_uses_python_not_python3():
    text = SRC.read_text(encoding="utf-8")

    assert "const diffusersPy = _isWindows() ? 'python' : _py3Bin;" in text
    assert "cmd += `${diffusersPy} scripts/diffusion_server.py" in text
    assert "cmd += `python3 scripts/diffusion_server.py" not in text


def test_vllm_blank_swap_omits_swap_space_flag():
    text = SRC.read_text(encoding="utf-8")

    assert "const _swapRaw = (f.swap ?? '').toString().trim().toLowerCase();" in text
    assert "['0', 'off', 'none', 'false'].includes(_swapRaw)" in text
    assert "if (_swapRaw && !['0', 'off', 'none', 'false'].includes(_swapRaw)) cmd += ` --swap-space ${_swapRaw}`;" in text


def test_serve_preflight_uses_selected_server_not_stale_env_host():
    text = SERVE_SRC.read_text(encoding="utf-8")

    assert "function _selectedServeTarget(panel) {" in text
    assert "const _hostStr = launchTarget.host || '';" in text
    assert "(t.remoteHost || '') === _hostStr" in text
    assert "const _probeHost = (launchTarget.host || '').trim();" in text
    assert "const _portHost = (launchTarget.host || '').trim();" in text


def test_vllm_route_strips_swap_space_when_runtime_rejects_it():
    text = ROUTES_SRC.read_text(encoding="utf-8")

    assert "Setting vLLM --swap-space 0 so the runtime does not reserve CPU swap per GPU." in text
    assert "vLLM serve does not expose --swap-space; removing the flag and patching the runtime default to 0." in text
    assert "ODYSSEUS_VLLM_HELP_CMD" in text
    assert "print(shlex.join(parts[:serve_i + 1] + [\"--help\"]))" in text
    assert "eval \"$ODYSSEUS_VLLM_HELP_CMD\" 2>&1 | grep -q -- \"--swap-space\"" in text
    assert "eval \"$ODYSSEUS_SERVE_CMD\"" in text


def test_local_windows_platform_comes_from_backend_host_state():
    text = SRC.read_text(encoding="utf-8")
    routes = ROUTES_SRC.read_text(encoding="utf-8")
    running = (SRC.parent / "cookbookRunning.js").read_text(encoding="utf-8")

    assert "hostPlatform" in text
    assert "navigator.platform" not in text
    assert "hostOrTask === 'local'" in text
    assert "if (hostOrTask === 'local') return _envState.hostPlatform || '';" in text
    assert "return _envState.hostPlatform || _envState.platform || ''" not in text
    assert "s.platform = _envState.hostPlatform || '';" in text
    assert "platform: _envState.hostPlatform || ''" in text
    assert "s.platform = _envState.hostPlatform || _envState.platform || '';" not in text
    assert "platform: _envState.hostPlatform || _envState.platform || ''" not in text
    assert 'return "windows" if IS_WINDOWS else ""' in routes
    assert 'env["hostPlatform"] = _client_host_platform()' in routes
    assert "client_state = _state_for_client({})" in routes
    assert 'env.pop("hostPlatform", None)' in routes
    assert "delete env.hostPlatform;" in running


def test_local_serve_payload_ignores_stale_env_platform():
    serve = SERVE_SRC.read_text(encoding="utf-8")
    running = (SRC.parent / "cookbookRunning.js").read_text(encoding="utf-8")

    assert "platform: host ? (server?.platform || '') : (_envState.hostPlatform || '')," in serve
    assert "platform: server?.platform || _envState.platform || ''" not in serve
    assert "const _hplatform = _host ? (_hsrv.platform || '') : (_envState.hostPlatform || '');" in running
    assert "const _hplatform = _host ? (_hsrv.platform || '') : (_envState.platform || '');" not in running


def test_local_windows_llamacpp_prefers_native_llama_server():
    text = SRC.read_text(encoding="utf-8")
    helpers = (ROOT / "routes/cookbook_helpers.py").read_text(encoding="utf-8")

    assert "Object.prototype.hasOwnProperty.call(f, 'host')" in text
    assert "const _curHost = _targetHost;" in text
    assert "const _localWindows = _isWin && !_envState.remoteHost;" not in text
    assert "const gpuId = (f.gpus || f.gpu_id || '').toString().trim();" in text
    assert "const _lcServer = `${lcPrefix}llama-server --model" in text
    assert "cmd += _lcServer;" in text
    assert "-m llama_cpp.server --model" not in text
    assert '"llama-server.exe"' in helpers


def test_serve_command_preview_uses_selected_target_host():
    text = SERVE_SRC.read_text(encoding="utf-8")

    assert "const buildTarget = _selectedServeTarget(panel);" in text
    assert "f.host = buildTarget.host || '';" in text
    assert "f.platform = buildTarget.platform || '';" in text
    assert "const hostField = panel.querySelector('[data-field=\"host\"]');" in text
    assert "if (hostField) hostField.value = f.host;" in text


def test_local_windows_llama_server_skips_source_bootstrap():
    routes = ROUTES_SRC.read_text(encoding="utf-8")

    assert '_append_windows_llama_setup_lines(runner_lines, install_only=is_pip_install)' in routes
    assert 'if ("llama_cpp" in req.cmd or "llama-server" in req.cmd) and not local_windows_llama_cmd:' in routes


def test_local_windows_llama_server_path_includes_user_wrapper_and_cuda_builds():
    routes = (ROOT / "routes/cookbook_routes.py").read_text(encoding="utf-8")

    assert 'if local_windows:' in routes
    assert (
        'export PATH="$HOME/bin:$HOME/llama.cpp/build-cuda/bin/Release:'
        '$HOME/llama.cpp/build/bin/Release:$HOME/llama.cpp/build/bin/Debug:'
        '$HOME/llama.cpp/build/bin:$PATH"'
    ) in routes


def test_serve_panel_keeps_row_markup_and_launch_cmd_assignment_executable():
    text = SERVE_SRC.read_text(encoding="utf-8").replace("\r\n", "\n")

    assert '// Row 1: Engine + Server + Env      panelHtml +=' not in text
    assert "px';        panel._cmd = cmd;" not in text
    assert '// Row 1: Engine + Server + Env\n      panelHtml += `<div class="hwfit-serve-row">`;' in text
    assert "px';\n        panel._cmd = cmd;" in text


def test_llamacpp_vision_uses_scanned_projector_instead_of_runtime_find():
    text = SERVE_SRC.read_text(encoding="utf-8")
    gguf_files = GGUF_FILES_SRC.read_text(encoding="utf-8")

    assert "export function _projectorGgufFiles(model)" in gguf_files
    assert "_projectorGgufFiles, _ggufFileLabel," in text
    assert "} from './cookbook/domain/serve/ggufFiles.js';" in text
    assert "function _projectorGgufFiles(" not in text
    assert "const selectedProjector = _projectorGgufFiles(m)[0];" in text
    assert "f._mmproj_path = selectedProjector ? _selectedGgufExpr(m, repo, selectedProjector.rel_path) : '';" in text
    assert "const missingVisionProjector = backend === 'llamacpp' && !!f.vision && !f._mmproj_path;" in text
    assert "hwfit-serve-vision-warn" in text
    assert "!/(?:^|\\s)(?:--mmproj|--clip_model_path)\\b/.test(launchCmd)" in text
    assert "no mmproj projector is in the launch command" in text
    assert "find ${_vsearchdir} -iname 'mmproj*.gguf'" not in text


def test_a_downloaded_file_can_be_launched_on_a_windows_computer():
    cmd = ("llama-server --model \"$(printf %s 'C:\\Users\\My Name/.cache/a.gguf')\" "
           "--lora \"$(printf %s ${HOME}'/.cache/b.gguf')\" --port 8000")
    assert _powershell_serve_statement(_validate_serve_cmd(cmd, windows_paths=True)) == (
        "& 'llama-server' '--model' 'C:\\Users\\My Name/.cache/a.gguf' "
        "'--lora' ('' + $HOME + '/.cache/b.gguf') '--port' '8000'")
