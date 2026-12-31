"""A llama-server launch counts as ready without any HTTP access log."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from routes.cookbook_helpers import _parse_serve_phase

ROOT = Path(__file__).resolve().parents[1]
LOADING = "0.01.100.000 I srv    load_model: loading model 'model.gguf'\n0.08.198.244 I srv  server_run_i: model loaded"
CASES = {
    "loading": (LOADING, "running"),
    "listening": (LOADING + "\n0.08.198.495 I srv  server_on_li: listening on http://0.0.0.0:8000", "ready"),
    "older wording": ("main: server is listening on http://127.0.0.1:8000 - starting the main loop", "ready"),
    "idle": ("srv  update_slots: all slots are idle", "ready"),
    "startup line scrolled away": (
        "4.15.441.170 I slot print_timing: id  3 | task 133 | draft acceptance = 0.87\n"
        "4.15.441.356 I slot      release: id  3 | task 133 | stop processing",
        "ready",
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_backend_phase(name):
    log, status = CASES[name]
    assert _parse_serve_phase(log).get("status", "") == status


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_browser_phase_matches_backend():
    source = (ROOT / "static/js/cookbookRunning.js").read_text(encoding="utf-8")
    pattern = "\n".join(re.search(rf"^const {name} = .+$", source, re.M).group(0) for name in ("_LLAMA_SERVER_UP", "_MODEL_LOADING"))
    start = source.index("export function _parseServePhase")
    parser = source[start:source.index("\n}\n", start) + 2].removeprefix("export ")
    logs = {name: log for name, (log, _) in CASES.items()}
    script = f"{pattern}\n{parser}\nconst logs = {json.dumps(logs)};\nconsole.log(JSON.stringify(Object.fromEntries(Object.entries(logs).map(([k, v]) => [k, _parseServePhase(v).status || '']))));"
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15, check=True)
    assert json.loads(result.stdout) == {name: status for name, (_, status) in CASES.items()}
