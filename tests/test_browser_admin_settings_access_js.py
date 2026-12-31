"""Who sees adult blocking and the custom blocklist in Settings > Browser.

Runs the two init functions from settings.js against the real access resolver,
with a stub page and a stub /api/auth/status.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC_JS = ROOT / "static" / "js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")

LOGIN_OFF = {"auth_enabled": False, "is_admin": False, "can_manage_settings": True}
NORMAL_USER = {"auth_enabled": True, "is_admin": False, "can_manage_settings": False, "username": "bob"}
ADMIN = {"auth_enabled": True, "is_admin": True, "can_manage_settings": True, "username": "ann"}

HARNESS = """
import { createSettingsAccess } from './settings/access.js';

const status = %(status)s;
globalThis.window = {};
globalThis.fetch = async url => {
  if (url !== '/api/auth/status') return { ok: true, json: async () => ({}) };
  return { ok: status !== null, status: status === null ? 500 : 200, json: async () => status };
};
const node = () => ({ style: { display: 'none' }, dataset: {}, addEventListener() {} });
const adultCard = node();
const nodes = {
  'settings-block-adult': { ...node(), closest: () => adultCard },
  'settings-browser-blocklist-card': node(),
  'settings-browser-blocklist-url': node(),
  'settings-browser-blocklist-save': node(),
};
const el = id => nodes[id] || null;
const _access = createSettingsAccess({ onResolved() {} });

%(functions)s

await initAdultBlockSetting();
initRemoteBlocklistSetting();
await new Promise(done => setTimeout(done, 20));
console.log(JSON.stringify({
  adult: adultCard.style.display !== 'none',
  blocklist: nodes['settings-browser-blocklist-card'].style.display !== 'none',
}));
"""


def _function(source, start):
    """A top-level function of settings.js, up to its closing brace."""
    begin = source.index(start)
    return source[begin:source.index("\n}\n", begin) + 3]


def _visible(tmp_path, status):
    (tmp_path / "settings").mkdir()
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    shutil.copy(STATIC_JS / "authStatus.js", tmp_path / "authStatus.js")
    shutil.copy(STATIC_JS / "settings" / "access.js", tmp_path / "settings" / "access.js")
    source = (STATIC_JS / "settings.js").read_text(encoding="utf-8")
    script = tmp_path / "run.js"
    script.write_text(HARNESS % {
        "status": json.dumps(status),
        "functions": _function(source, "async function initAdultBlockSetting()")
        + _function(source, "function initRemoteBlocklistSetting()"),
    }, encoding="utf-8")
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("status, shown", [
    pytest.param(LOGIN_OFF, True, id="login-off"),
    pytest.param(NORMAL_USER, False, id="normal-user"),
    pytest.param(ADMIN, True, id="administrator"),
    pytest.param(None, False, id="status-unavailable"),
])
def test_browser_admin_settings_follow_settings_access(tmp_path, status, shown):
    assert _visible(tmp_path, status) == {"adult": shown, "blocklist": shown}
