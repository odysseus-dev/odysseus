"""The Telegram card in Settings: what each person sees, and the one-time link."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")

HARNESS = """
const nodes = {};
for (const id of %(ids)s) nodes[id] = {
  id, style: {}, textContent: '', value: '', checked: false, disabled: false, listeners: {},
  addEventListener(type, run) { this.listeners[type] = run; },
  focus() { document.activeElement = this; },
};
globalThis.document = { activeElement: null, getElementById: id => nodes[id] || null };
globalThis.window = { styledConfirm: async () => true };
const calls = [];
const answers = %(answers)s;
globalThis.fetch = async (url, options = {}) => {
  const key = `${options.method || 'GET'} ${url}`;
  calls.push([key, options.body ? JSON.parse(options.body) : null]);
  const [status, body] = answers[key];
  return { ok: status < 400, status, json: async () => body };
};
globalThis.setTimeout = () => 0;
const settle = async () => { for (let i = 0; i < 20; i++) await null; };
const press = async id => { nodes[id].focus(); nodes[id].listeners.click(); await settle(); };
const { initTelegramSettings } = await import('./settings/telegram.js');
initTelegramSettings();
await settle();
%(steps)s
const shown = Object.fromEntries(Object.values(nodes).map(node => [node.id.replace('set-telegram', ''), {
  visible: node.style.display !== 'none', text: node.textContent, value: node.value, href: node.href, disabled: node.disabled }]));
console.log(JSON.stringify({ shown, calls, focus: document.activeElement && document.activeElement.id }));
"""
ON = {"enabled": True, "bot": "my_bot", "admin": False, "linked_as": None}


def card(tmp_path, answers, steps=""):
    (tmp_path / "settings").mkdir()
    (tmp_path / "package.json").write_text('{"type": "module"}')
    for name in ("telegram.js", "dom.js"):
        shutil.copy(ROOT / "static/js/settings" / name, tmp_path / "settings" / name)
    ids = re.findall(r'id="(set-telegram\w*)"', (ROOT / "static/index.html").read_text(encoding="utf-8"))
    script = tmp_path / "run.js"
    script.write_text(HARNESS % {"ids": json.dumps(ids), "answers": json.dumps(answers), "steps": steps}, encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_user_sees_only_their_own_link(tmp_path):
    shown = card(tmp_path, {"GET /api/telegram": [200, ON]})["shown"]
    assert not shown["Admin"]["visible"] and not shown["LinkBox"]["visible"]
    assert shown["Account"]["text"] == "Not linked." and not shown["Link"]["disabled"]


def test_linking_is_closed_while_the_bot_is_off(tmp_path):
    shown = card(tmp_path, {"GET /api/telegram": [200, {**ON, "enabled": False}]})["shown"]
    assert shown["Link"]["disabled"] and "has not turned this on" in shown["Account"]["text"]


def test_a_link_shows_the_address_and_the_command(tmp_path):
    link = {"url": "https://t.me/my_bot?start=abc", "command": "/start abc", "bot": "my_bot", "expires_at": 9e9}
    out = card(tmp_path, {"GET /api/telegram": [200, ON], "POST /api/telegram/link": [200, link]},
               "await press('set-telegramLink');")
    assert out["shown"]["LinkBox"]["visible"] and out["focus"] == "set-telegramLink"
    assert out["shown"]["Open"]["href"] == link["url"] and out["shown"]["Command"]["text"] == "/start abc"


def test_the_token_field_is_emptied_after_saving_and_errors_are_shown(tmp_path):
    admin = {**ON, "admin": True, "has_token": True, "state": "running", "error": ""}
    steps = """nodes['set-telegramToken'].value = 'a-token';
nodes['set-telegramForm'].listeners.submit({ preventDefault() {} }); await settle();"""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    out = card(tmp_path / "a", {"GET /api/telegram": [200, admin], "PUT /api/telegram": [200, admin]}, steps)
    assert out["calls"][-1] == ["PUT /api/telegram", {"token": "a-token", "enabled": True}]
    assert out["shown"]["Token"]["value"] == "" and out["shown"]["State"]["text"] == "@my_bot is running."
    out = card(tmp_path / "b", {"GET /api/telegram": [200, admin], "PUT /api/telegram": [400, {"detail": "Wrong token."}]}, steps)
    assert out["shown"]["Msg"]["text"] == "Wrong token." and out["shown"]["Token"]["value"] == "a-token"
