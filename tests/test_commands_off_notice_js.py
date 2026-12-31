"""The chat tells an administrator when Bash and Python are off, and never turns them on."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")

_ADMIN = {"auth_enabled": True, "is_admin": True, "can_manage_settings": True}
_USER = {"auth_enabled": True, "is_admin": False, "can_manage_settings": False}
_NO_LOGIN = {"auth_enabled": False, "is_admin": False, "can_manage_settings": True}
_OFF = {"agent_sandbox_available": False, "agent_unsandboxed_commands": False}

_DOM = """
const store = new Map(Object.entries(CASE.stored || {}));
globalThis.localStorage = {
  getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
};
globalThis.sessionStorage = { getItem: () => null, removeItem() {} };
const requests = [];
globalThis.fetch = async (url, init) => {
  requests.push((init?.method || 'GET') + ' ' + url);
  return { ok: true, status: 200, json: async () => url.endsWith('/status') ? CASE.status : { ...CASE.settings } };
};
const nodes = [];
const byId = id => nodes.find(n => n.id === id) || null;
function make(tag) {
  const listeners = {};
  return {
    tag, id: '', className: '', textContent: '', children: [], attrs: {},
    setAttribute(k, v) { this.attrs[k] = v; }, appendChild(c) { this.children.push(c); },
    addEventListener(e, fn) { listeners[e] = fn; }, click(detail = 1) { listeners.click({ detail }); },
    remove() { nodes.splice(nodes.indexOf(this), 1); }, focus() { this.focused = true; },
  };
}
const agent = make('button'); agent.id = 'mode-agent-btn';
agent.on = CASE.mode !== 'chat'; agent.classList = { contains: () => agent.on };
const message = make('textarea'); message.id = 'message';
const bar = make('div'); bar.parentNode = { insertBefore: n => nodes.push(n) };
nodes.push(agent, message);
globalThis.document = { getElementById: byId, createElement: make, querySelector: () => bar };
const opened = [];
const events = {};
globalThis.window = {
  addEventListener: (e, fn) => { events[e] = fn; },
  settingsModule: { open: (...a) => opened.push(a) },
};
const { syncCommandsOffNotice, COMMANDS_SETTING_EVENT } = await import(MODULES + 'commandsOffNotice.js');
const { invalidateSettings } = await import(MODULES + 'appConfig.js');
const notice = () => byId('commands-off-notice');
const settle = () => new Promise(r => setTimeout(r, 5));
await syncCommandsOffNotice();
"""


def _run(steps, *, settings=_OFF, status=_ADMIN, **case):
    modules = (_REPO / "static/js").as_uri() + "/"
    script = (
        f"const MODULES = {json.dumps(modules)};\n"
        f"const CASE = {json.dumps({'settings': settings, 'status': status, **case})};\n"
        + _DOM + steps
    )
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True,
                          text=True, encoding="utf-8", timeout=20)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_SHOWN = "process.stdout.write(JSON.stringify(notice() ? notice().children.map(c => c.textContent) : null));"


def test_an_administrator_without_a_sandbox_sees_what_is_off_and_the_risk():
    text, button, dismiss = _run(_SHOWN)
    assert "Bash, Python and background commands are off" in text and "no sandbox" in text and "all your files" in text
    assert button == "Open setting" and dismiss == "\u00d7"


@pytest.mark.parametrize("case", [
    {"settings": {**_OFF, "agent_sandbox_available": True}},
    {"settings": {**_OFF, "agent_unsandboxed_commands": True}},
    {"settings": {"agent_unsandboxed_commands": False}},
    {"status": _USER},
    {"status": _NO_LOGIN},
    {"mode": "chat"},
    {"stored": {"odysseus-commands-off-dismissed": "1"}},
], ids=["linux", "turned-on", "unknown-system", "not-an-admin", "no-login", "chat-mode", "dismissed"])
def test_no_notice_when_it_does_not_apply(case):
    assert _run(_SHOWN, **case) is None


def test_the_button_only_opens_settings():
    out = _run("""
        notice().children[1].click();
        await settle();
        process.stdout.write(JSON.stringify({ opened, requests, still: !!notice() }));
    """)
    assert out["opened"] == [["tools", {"section": "agent-limits"}]]
    assert out["still"] is True
    assert all(request.startswith("GET ") for request in out["requests"])


@pytest.mark.parametrize("detail, focused", [(0, True), (1, False)], ids=["keyboard", "pointer"])
def test_dismissing_lasts_and_keeps_keyboard_users_in_the_composer(detail, focused):
    out = _run(f"""
        notice().children[2].click({detail});
        const gone = !notice();
        await syncCommandsOffNotice();
        process.stdout.write(JSON.stringify({{ gone, after: !!notice(), focused: !!message.focused }}));
    """)
    assert out == {"gone": True, "after": False, "focused": focused}


def test_it_follows_the_setting_and_the_mode_without_duplicates():
    out = _run("""
        const seen = [];
        const count = () => nodes.filter(n => n.id === 'commands-off-notice').length;
        const change = async on => {
          CASE.settings.agent_unsandboxed_commands = on; invalidateSettings();
          events[COMMANDS_SETTING_EVENT](); await settle(); seen.push(count());
        };
        await Promise.all([syncCommandsOffNotice(), syncCommandsOffNotice()]); seen.push(count());
        await change(true); await change(false);
        agent.on = false; await syncCommandsOffNotice(); seen.push(count());
        process.stdout.write(JSON.stringify(seen));
    """)
    assert out == [1, 0, 1, 0]


def test_settings_announces_the_change_to_the_chat():
    agent = (_REPO / "static/js/settings/agent.js").read_text(encoding="utf-8")
    notice = (_REPO / "static/js/commandsOffNotice.js").read_text(encoding="utf-8")
    assert "new CustomEvent('odysseus:commands-setting-changed')" in agent
    assert "COMMANDS_SETTING_EVENT = 'odysseus:commands-setting-changed'" in notice
