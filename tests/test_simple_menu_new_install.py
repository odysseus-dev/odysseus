"""A new install opens with a short menu; nobody else's menu changes."""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from routes import auth_routes, prefs_routes

ROOT = Path(__file__).resolve().parents[1]


def _setup(monkeypatch, tmp_path, **body):
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "prefs.json"))
    manager = SimpleNamespace(is_configured=False, setup=lambda *_: True)
    router = auth_routes.setup_auth_routes(manager)
    endpoint = next(r.endpoint for r in router.routes if r.path.endswith("/setup") and "2fa" not in r.path)
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    result = asyncio.run(endpoint(auth_routes.SetupRequest(username="Penelope", password="long-enough-pass", **body), request))
    assert result["ok"]
    return prefs_routes._load_for_user("penelope")


def test_first_account_made_on_the_sign_up_page_gets_the_short_menu(monkeypatch, tmp_path):
    assert _setup(monkeypatch, tmp_path, simple_menu=True)["starting_menu"] == "simple"
    assert "simple_menu: true" in (ROOT / "static/login.html").read_text(encoding="utf-8")


def test_account_made_without_asking_keeps_the_full_menu(monkeypatch, tmp_path):
    assert "starting_menu" not in _setup(monkeypatch, tmp_path)


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_short_menu_hides_only_known_tools_with_a_switch():
    source = """
    const { SIMPLE_MENU_OFF, UI_VIS_MAP } = await import('./static/js/ui_visibility.js');
    console.log(JSON.stringify([SIMPLE_MENU_OFF, Object.keys(UI_VIS_MAP)]));
    """
    out = subprocess.run(["node", "--input-type=module", "-e", source], cwd=ROOT, check=True, capture_output=True, text=True)
    hidden, known = json.loads(out.stdout)
    switches = set(re.findall(r'data-ui-key="([^"]+)"', (ROOT / "static/index.html").read_text(encoding="utf-8")))
    assert hidden and set(hidden) <= set(known) & switches
    assert not {"tool-cookbook", "tool-library", "email-section"} & set(hidden)
