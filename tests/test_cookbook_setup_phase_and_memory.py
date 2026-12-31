"""What Cookbook says while an engine is set up, and when memory runs out."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from routes.cookbook_helpers import _diagnose_serve_output, _parse_serve_phase

JS = Path(__file__).resolve().parents[1] / "static" / "js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
INSTALLING = "[odysseus] Installing vllm in ~/env. This happens once and can take several minutes.\nCollecting vllm"
LOADING = "0.01.100.000 I srv    load_model: loading model 'model.gguf'"
CASES = {
    "engine": (INSTALLING, "installing vllm"),
    "llama.cpp": ("[odysseus] Found prebuilt llama-server: https://example.test/llama.tar.gz", "installing llama.cpp"),
    "installed, now loading": (INSTALLING + "\n" + LOADING, "loading model"),
    "loading": (LOADING, "loading model"),
    "nothing yet": ("$ ", None),
}
KILLED = "run.sh: line 483:  3189 Killed    HIP_VISIBLE_DEVICES=0 llama-server --model m.gguf\n\n=== Process exited with code 137 ==="


def _node(script, data):
    run = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(data), cwd=JS.parents[1], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


@pytest.mark.parametrize("name", CASES)
def test_server_says_what_is_happening(name):
    log, phase = CASES[name]
    assert _parse_serve_phase(log).get("phase") == phase


@needs_node
def test_browser_says_the_same():
    script = """
import fs from 'node:fs';
import { _parseServePhase } from './static/js/cookbook/domain/running/servePhase.js';
const logs = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(logs.map(log => _parseServePhase(log).phase ?? null)));
"""
    assert _node(script, [log for log, _ in CASES.values()]) == [phase for _, phase in CASES.values()]


def test_running_out_of_memory_is_explained_on_both_sides():
    assert "ran out of memory" in _diagnose_serve_output(KILLED)["message"]
    assert _diagnose_serve_output(LOADING) is None
    source = (JS / "cookbook-diagnosis.js").read_text(encoding="utf-8")
    assert "|exited with code 137\\b/," in source


@needs_node
def test_context_on_the_processor_fits_the_free_memory():
    source = (JS / "cookbookServe.js").read_text(encoding="utf-8")
    start = source.index("function _contextGb")
    script = """
import fs from 'node:fs';
const _hwfitCache = null;
const _modelContextMaxForServe = () => 262144;
const _modelSizeGb = () => 5.5;
const isAjaxModel = repo => /Ajax/.test(repo);
""" + source[start:source.index("\n}\n", source.index("function _estimateLlamaContextFit")) + 2] + """
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(cases.map(([repo, free]) => _estimateLlamaContextFit(
  { repo_id: repo }, { backend: 'llamacpp', llama_mode: 'cpu' }, 262144, 0, { available_ram_gb: free }).ctx)));
"""
    tight, roomy, small, unknown = _node(script, [["Ajax", 10], ["Ajax", 64], ["Ajax", 4], ["Ajax", 0]])
    assert 8192 <= tight < 32768
    assert roomy == unknown == 131072
    assert small == 8192


@needs_node
def test_launch_check_accepts_the_context_the_panel_chose():
    source = (JS / "cookbookServe.js").read_text(encoding="utf-8")
    start = source.index("function _contextGb")
    check = source.index("const _modelGb = _llamaLoadedGb(m, _fileGb);")
    script = """
const _hwfitCache = null;
const _modelContextMaxForServe = () => 262144;
const _modelSizeGb = () => 5.5;
const isAjaxModel = repo => /Ajax/.test(repo);
""" + source[start:source.index("\n}\n", source.index("function _estimateLlamaContextFit")) + 2] + """
const m = { repo_id: 'Ajax' }, serveState = {}, _fileGb = 5.5;
const _ctx = _estimateLlamaContextFit(m, { backend: 'llamacpp', llama_mode: 'gpu' }, 262144, 0, { gpu_vram_gb: 16 }).ctx;
""" + source[check:source.index("const _selStr", check)] + """
console.log(JSON.stringify([_ctx, _needGb]));
"""
    context, needed = _node(script, None)
    assert context > 131072
    assert needed <= 16


@needs_node
def test_launch_runs_the_context_chosen_in_the_memory_warning():
    source = (JS / "cookbookServe.js").read_text(encoding="utf-8")
    start = source.index("function _replaceServeCmdPort")
    script = """
import fs from 'node:fs';
""" + source[start:source.index("function _nextServeLaunchPort", start)] + """
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(cases.map(([edited, ctx]) => _commandAfterFitChoice({
  edited, ctx, port: '8001', command: 'llama-server --port 8001 -c 9000 --mine', rebuild: () => 'llama-server --port 8000 -c 4096' }))));
"""
    assert _node(script, [[False, 4096], [True, 4096], [True, 0]]) == [
        "llama-server --port 8001 -c 4096",
        "llama-server --port 8001 -c 4096 --mine",
        "llama-server --port 8001 -c 9000 --mine",
    ]
    assert "launchCmd = _commandAfterFitChoice(" in source


@needs_node
def test_ajax_without_its_router_always_gets_room_for_the_tools():
    source = (JS / "cookbookServe.js").read_text(encoding="utf-8")
    start = source.index("const AJAX_MIN_CTX")
    script = """
import fs from 'node:fs';
const isAjaxModel = repo => /Ajax/.test(repo);
""" + source[start:source.index("\n}\n", start) + 2] + """
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(cases.map(([repo, router, ctx]) => _withRoomForAjaxTools({ repo_id: repo }, { ajax_router: router }, { ctx }).ctx)));
"""
    cases = [["Ajax", False, 10240], ["Ajax", False, 65536], ["Ajax", True, 10240], ["Other", False, 10240]]
    assert _node(script, cases) == [32768, 65536, 10240, 10240]


def test_a_too_small_llama_cpp_context_is_understood():
    from src.generation_budget import parse_context_error
    found = parse_context_error("request (18033 tokens) exceeds the available context size (10240 tokens), try increasing it")
    assert (found.context_limit, found.input_tokens) == (10240, 18033)
