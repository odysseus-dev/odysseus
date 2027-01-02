"""Cookbook lists model servers it did not start itself."""

import asyncio
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from routes.cookbook import running_models
from scripts import running_models_probe as probe

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("args, engine", [
    ("/opt/llama-server -m /m/a.gguf --port 9000", "llama.cpp"),
    ("/env/bin/python /env/bin/vllm serve org/model --port 8000", "vLLM"),
    ("python scripts/mlx_vlm_server.py --model org/model", "MLX"),
    ("/usr/local/bin/ollama serve", "Ollama"),
    ("/s/python/bin/python3 -m serve.server --engine strata --config /s/compact.json --port 8080", "Strata"),
    (r'"C:\s\python\python.exe" C:\s\serve\server.py --engine strata --config C:\s\compact.json', "Strata"),
    ("/s/bin/strata launch --family qwen --port 8080", ""),
    ("ssh host vllm serve org/model --port 8000", ""),
    ("-zsh -c vllm serve org/model", ""),
    ("VLLM::EngineCore", ""),
    ("python -m mlx_audio.server", ""),
    ("python -m http.server 8000", ""),
])
def test_only_model_servers_are_recognised(args, engine):
    assert probe.engine_of(args) == engine


def test_listeners_are_read_from_ss_and_lsof():
    ss = ('LISTEN 0 128 127.0.0.1:8000 0.0.0.0:* users:(("vllm",pid=12,fd=5))\n'
          "LISTEN 0 128 [::]:8080 [::]:*\n")
    assert list(probe.parse_ss(ss)) == [("127.0.0.1", 8000, 12), ("::", 8080, 0)]
    assert list(probe.parse_lsof("p34\nf9\nn*:8001\nf10\nn[::1]:8002\n")) == [("*", 8001, 34), ("::1", 8002, 34)]


def test_an_adapter_is_named_instead_of_its_base_model():
    rows = {"data": [{"id": "base", "parent": None}, {"id": "Adapter", "parent": "base"}]}
    assert probe.model_names(rows) == ["Adapter"]


def test_names_come_from_the_command_without_other_arguments():
    assert probe.started_as("llama-server -m /m/a.gguf --alias Mine --api-key secret") == "Mine"
    assert probe.started_as("llama-server -m model.gguf --api-key secret") == "model.gguf"
    assert probe.started_as("vllm serve --api-key secret") == ""
    assert probe.started_as("python -m vllm.entrypoints.openai.api_server --model org/Model-8B --api-key secret") == "Model-8B"
    assert probe.started_as("python3 -m serve.server --engine strata --config /s/compact.json") == ""


@pytest.mark.parametrize("status, engine, state", [
    (200, "vLLM", "ready"), (401, "vLLM", "locked"), (503, "llama.cpp", "loading"), (401, "", ""), (404, "vLLM", ""),
])
def test_server_state(status, engine, state):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b'{"data": [{"id": "m"}]}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert probe.ask("127.0.0.1", server.server_port, engine)[0] == state
    finally:
        server.shutdown()
        server.server_close()


def _model(port, address="0.0.0.0", state="ready"):
    return {"port": port, "address": address, "engine": "vLLM", "state": state, "models": ["m"]}


def _find(monkeypatch, servers, reports, saved=()):
    async def fake_probe(host, ssh_port, windows=False):
        report = reports[host]
        if isinstance(report, Exception):
            raise report
        return report

    async def reachable(host, port):
        return True

    monkeypatch.setattr(running_models, "_probe", fake_probe)
    monkeypatch.setattr(running_models, "_reachable", reachable)
    monkeypatch.setattr(running_models, "_saved_endpoints", lambda: dict(saved))
    monkeypatch.setattr(running_models, "_lock", asyncio.Lock())
    return asyncio.run(running_models.find_running_models(servers, refresh=True))["servers"]


def test_every_machine_is_listed_once_with_usable_addresses(monkeypatch):
    remote = {"host": "gpu", "addresses": ["10.0.0.2", "100.64.0.2"],
              "models": [_model(8000), _model(8001, "127.0.0.1"), _model(8002, "100.64.0.2", "locked")]}
    servers = _find(monkeypatch, [
        {"name": "GPU", "host": "me@10.0.0.2"}, {"name": "Same GPU", "host": "me@100.64.0.2"},
        {"name": "Off", "host": "me@10.0.0.9"},
    ], {"": {"host": "here", "addresses": [], "models": [_model(8000, "127.0.0.1")]},
        "me@10.0.0.2": remote, "me@100.64.0.2": remote, "me@10.0.0.9": OSError("down")}, saved={("100.64.0.2", 8000): "ep1"})
    assert [(s["name"], s["ok"]) for s in servers] == [("Local", True), ("GPU", True), ("Off", False)]
    assert servers[0]["models"][0]["url"] == "http://127.0.0.1:8000/v1"
    shared, private, tailnet = servers[1]["models"]
    assert (shared["url"], shared["added"]) == ("http://10.0.0.2:8000/v1", True)
    assert (shared["endpoint_id"], tailnet["endpoint_id"]) == ("ep1", "")
    assert (private["url"], private["private"]) == ("", True)
    assert (tailnet["url"], tailnet["added"]) == ("http://100.64.0.2:8002/v1", False)


def test_an_unsafe_host_is_never_contacted(monkeypatch):
    servers = _find(monkeypatch, [{"name": "Bad", "host": "-oProxyCommand=x"}],
                    {"": {"host": "here", "addresses": [], "models": []}})
    assert servers[1] == {"key": "-oProxyCommand=x", "name": "Bad", "ok": False, "models": []}


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_found_models_are_shown_without_a_stop_button(tmp_path):
    module = tmp_path / "found.mjs"
    module.write_text((ROOT / "static/js/cookbookFound.js").read_text(encoding="utf-8"), encoding="utf-8")
    script = f"""
import {{ foundServers, foundSectionHtml }} from '{module.as_uri()}';
const m = (port, extra) => ({{ port, engine: 'vLLM', state: 'ready', models: ['org/<b>'], url: 'http://h/v1', ...extra }});
const all = [{{ key: 'me@h', name: 'GPU', ok: true, models: [m(1), m(2), m(3, {{ private: true, url: '' }}), m(4, {{ added: true }}), m(5, {{ state: 'locked' }})] }}];
const shown = foundServers((key, port) => port === 2, all);
const html = foundSectionHtml(shown, {{ esc: s => String(s).replaceAll('<', '&lt;'), modelLogo: () => '' }});
console.log(JSON.stringify({{ ports: shown[0].models.map(x => x.port), adds: html.split('cookbook-found-add"').length - 1, html }}));
"""
    out = json.loads(subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["ports"] == [1, 3, 4, 5]
    assert out["adds"] == 2 and out["html"].count(">Add to Odysseus</button>") == 2
    # Only a server that asks for a key gets a field for it, in its own row.
    assert out["html"].count('class="cookbook-field-input cookbook-found-key"') == 1
    assert "only reachable on that machine" in out["html"] and "In Odysseus" in out["html"]
    assert "<b>" not in out["html"] and "stop" not in out["html"].lower()


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_server_with_its_own_card_is_not_listed_as_found():
    source = (ROOT / "static/js/cookbookRunning.js").read_text(encoding="utf-8")
    start = source.index("function _foundWithoutCard")
    module = (ROOT / "static/js/cookbook/domain/running/taskPresentation.js").read_text(encoding="utf-8")
    live = module.index("function _isLiveTask")
    script = module[live:module.index("\n}\n", live) + 2] + source[start:source.index("\n}\n", start) + 2] + """
const _connectHostFromRemote = host => host || 'localhost';
const _taskPort = t => t.port;
const foundServers = hasCard => [1, 2, 3, 4].filter(port => !hasCard('', port));
const serve = (port, status) => ({ type: 'serve', port, status });
console.log(JSON.stringify(_foundWithoutCard([serve(1, 'running'), serve(2, 'ready'), serve(3, 'stopped')])));
"""
    run = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    assert json.loads(run.stdout) == [3, 4]


def test_settings_scan_uses_the_cookbook_list():
    root = Path(__file__).resolve().parents[1]
    html = (root / "static/index.html").read_text(encoding="utf-8")
    card = html[html.index('data-settings-section="local-models"'):]
    assert card.index('id="adm-epLocalScanBtn"') < card.index('id="adm-epLocalTestBtn"') < card.index('id="adm-epLocalFound"')
    for name in ("admin.js", "cookbookRunning.js"):
        source = (root / "static/js" / name).read_text(encoding="utf-8")
        assert "wireFoundModels(" in source and "renderFoundModels(" in source


def test_redraw_keeps_the_open_launch_card():
    root = Path(__file__).resolve().parents[1]
    source = (root / "static/js/cookbookServe.js").read_text(encoding="utf-8")
    redraw = source[source.index("function _rerenderCachedModels() {"):source.index("function _renderCachedModelsData(")]
    assert "const openCard = _replaceCardsAroundOpen(list, html);" in redraw
    assert "if (item === openCard) return;" in redraw
    assert "list.innerHTML = html" not in redraw


def test_a_launched_model_is_picked_once_and_only_by_the_tab_that_launched_it():
    source = (ROOT / "static/js/cookbookRunning.js").read_text(encoding="utf-8")
    pick = source[source.index("async function _pickLaunchedModel("):source.index("function _refreshModelsAfterEndpointChange(")]
    assert "!_launchesToPick().includes(sessionId)" in pick
    assert "refreshModels?.(true, { waitForRefresh: true })" in pick
    assert "--lora-modules" in pick
    assert source.count("_pickLaunchedModel(") == 5
    # Cookbook steps aside only after the pick, and never under someone typing in it.
    assert pick.index("_pickInModelPicker(") < pick.index("_minimizeCookbookWhenReady()")
    minimize = source[source.index("function _minimizeCookbookWhenReady("):source.index("async function _pickLaunchedModel(")]
    assert "document.activeElement" in minimize and "Modals.minimize('cookbook-modal')" in minimize
    picker = (ROOT / "static/js/modelPicker.js").read_text(encoding="utf-8")
    assert "if (!detail.force && ((current && current.model)" in picker


def test_a_windows_computer_is_read_too():
    server = r'"C:\Program Files\llama\llama-server.exe" --model "C:\models\a.gguf" --port 8000'
    assert probe.engine_of(server) == "llama.cpp" and probe.started_as(server) == "a.gguf"
    assert probe.engine_of(r'"C:\Program Files\Git\bin\bash.exe" -c "llama-server --port 8000"') == ""
    netstat = ("  TCP    0.0.0.0:8000   0.0.0.0:0   ABHÖREN   24\n  TCP    [::1]:9000   [::]:0   LISTENING   25\n"
               "  TCP    127.0.0.1:8000   127.0.0.1:50000   ESTABLISHED   24\n")
    assert list(probe.parse_netstat(netstat)) == [("0.0.0.0", 8000, 24), ("::1", 9000, 25)]


@pytest.mark.parametrize("platform, command", [("windows", "python -"), ("", running_models.REMOTE_PYTHON)])
def test_each_system_is_asked_with_the_python_it_has(monkeypatch, platform, command):
    asked = []

    async def ssh(host, port, remote_command, **_kwargs):
        asked.append(remote_command)
        return 0, b'{"models": []}', b""
    monkeypatch.setattr(running_models, "run_ssh_command_async", ssh)
    assert asyncio.run(running_models._scan_server({"host": "me@pc", "platform": platform}))["ok"]
    assert asked == [command]


def test_a_launch_on_a_windows_computer_outlives_the_connection():
    import base64
    from routes.cookbook_helpers import windows_launch_command
    command = windows_launch_command("serve-ab12", ".serve-ab12_run.ps1")
    script = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")
    assert "Win32_Process" in script and "Start-Process" not in script
    assert script.index("New-Item -ItemType Directory") < script.index("Invoke-CimMethod")
    assert "'serve-ab12'" in script and "'.serve-ab12_run.ps1'" in script
