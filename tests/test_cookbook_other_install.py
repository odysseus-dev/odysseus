"""A browser may remember models of an install that was replaced at the same address."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from routes import cookbook_routes

ROOT = Path(__file__).resolve().parents[1]
OLD_TASK = {"sessionId": "serve-0ld", "type": "serve", "status": "running", "remoteHost": "sam@gone"}


def _state_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    routes = {
        method: route.endpoint
        for route in cookbook_routes.setup_cookbook_routes().routes
        if route.path == "/api/cookbook/state" for method in route.methods
    }

    def get():
        return asyncio.run(routes["GET"](SimpleNamespace()))

    def post(body):
        async def read():
            return body
        return asyncio.run(routes["POST"](SimpleNamespace(json=read)))

    return get, post


def test_state_of_another_install_is_refused(tmp_path, monkeypatch):
    get, post = _state_routes(tmp_path, monkeypatch)
    own = get()["installId"]
    assert own and get()["installId"] == own
    for other in ("", "another-install"):
        assert post({"installId": other, "tasks": [OLD_TASK]}) == {"ok": False, "otherInstall": True}
    assert not get().get("tasks")

    assert post({"installId": own, "tasks": [OLD_TASK], "env": {"servers": [{"host": ""}]}})["ok"]
    state = get()
    assert [task["sessionId"] for task in state["tasks"]] == ["serve-0ld"]
    assert state["installId"] == own


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_browser_forgets_another_install_and_a_stopped_model():
    script = """
import { adoptInstall, serveIsReady } from './static/js/cookbookInstall.js';
const store = entries => {
  const map = new Map(Object.entries(entries));
  return { get length() { return map.size; }, key: i => [...map.keys()][i] ?? null,
    getItem: k => map.get(k) ?? null, setItem: (k, v) => map.set(k, v), removeItem: k => map.delete(k),
    keys: () => [...map.keys()].sort() };
};
const saved = { 'cookbook-tasks': '[1]', 'cookbook-presets': '[2]', cookbook_docker_note_closed_v1: '1', theme: 'dark' };
const first = store(saved);
const other = store({ ...saved, 'cookbook-install-id': 'old' });
const same = store({ ...saved, 'cookbook-install-id': 'new' });
console.log(JSON.stringify({
  first: [adoptInstall('new', first), first.keys()],
  other: [adoptInstall('new', other), other.keys()],
  same: [adoptInstall('new', same), same.keys().length],
  ready: [['ready', false], ['running', true], ['stopped', true], ['error', true]].map(a => serveIsReady(...a)),
}));
"""
    run = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result["first"] == [True, ["cookbook-install-id", "cookbook-presets", "cookbook_docker_note_closed_v1", "theme"]]
    assert result["other"] == [True, ["cookbook-install-id", "theme"]]
    assert result["same"] == [False, 5]
    assert result["ready"] == [True, True, False, False]
