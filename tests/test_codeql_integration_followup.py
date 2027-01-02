"""Regression tests for the CodeQL findings on the 1.0.4 integration branch."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.path_confinement import PathEscape, confine
from tests.helpers.js_modules import js_function_source

ROOT = Path(__file__).resolve().parents[1]
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")


def _node(script: str):
    done = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# -- paths -------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows ignores case in paths")
def test_confine_uses_the_spelling_of_the_root_on_windows(tmp_path):
    root = os.path.join(os.path.realpath(tmp_path), "Missing")
    assert confine(root, os.path.join(root.upper(), "a.txt")) == os.path.join(root, "a.txt")


def test_confine_refuses_a_sibling_with_the_same_prefix(tmp_path):
    with pytest.raises(PathEscape):
        confine(tmp_path / "uploads", tmp_path / "uploads-other" / "a.txt")


@pytest.mark.parametrize("att_id", ["../../outside", "../outside"])
def test_vision_cache_never_leaves_its_folder(tmp_path, monkeypatch, att_id):
    from src import chat_handler

    uploads = tmp_path / "data" / "uploads"
    (uploads / ".vision").mkdir(parents=True)
    monkeypatch.setattr(chat_handler, "UPLOAD_DIR", str(uploads))
    outside = Path(os.path.normpath(uploads / ".vision" / f"{att_id}.txt"))
    outside.write_text("secret", encoding="utf-8")

    assert chat_handler._read_vision_cache(att_id) == ""
    chat_handler._write_vision_cache(att_id, "overwritten")
    assert outside.read_text(encoding="utf-8") == "secret"


def test_vision_cache_keeps_the_text_of_an_upload(tmp_path, monkeypatch):
    from src import chat_handler

    monkeypatch.setattr(chat_handler, "UPLOAD_DIR", str(tmp_path))
    att_id = "a" * 32 + ".png"
    assert chat_handler._read_vision_cache(att_id) == ""
    chat_handler._write_vision_cache(att_id, "a receipt\n")
    assert (tmp_path / ".vision" / f"{att_id}.txt").is_file()
    assert chat_handler._read_vision_cache(att_id) == "a receipt"


# -- error text --------------------------------------------------------------

def test_failed_local_ocr_does_not_return_the_exception(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routes.gallery.gallery_routes as gallery
    from src.agent_tools import ocr_engine

    image = tmp_path / "a.png"
    image.write_bytes(b"x")

    def broken(_path):
        raise RuntimeError(f"cannot load {tmp_path}")

    monkeypatch.setattr(ocr_engine, "extract_image_text", broken)
    row = SimpleNamespace(filename="a.png", owner="alice")
    found = SimpleNamespace(filter=lambda *_args: SimpleNamespace(first=lambda: row))
    monkeypatch.setattr(gallery, "SessionLocal", lambda: SimpleNamespace(query=lambda _table: found, close=lambda: None))
    monkeypatch.setattr(gallery, "get_current_user", lambda _request: "alice")
    monkeypatch.setattr(gallery, "_gallery_image_path", lambda _name: image)
    app = FastAPI()
    app.include_router(gallery.setup_gallery_routes())

    body = TestClient(app).post("/api/gallery/1/ocr?mode=local").json()

    assert body["ok"] is False
    assert "cannot load" not in body["error"]


# -- ssh ---------------------------------------------------------------------

def test_shared_ssh_login_keeps_the_options_before_the_host(monkeypatch):
    from core import platform_compat

    calls = []
    monkeypatch.setattr(platform_compat, "_ssh_reuse_options", lambda: ["-o", "ControlMaster=auto"])
    monkeypatch.setattr(platform_compat.subprocess, "run", lambda argv, **_kwargs: calls.append(argv))

    platform_compat.run_ssh_command("me@box", "2222", "true", timeout=1, reuse_connection=True)
    platform_compat.run_ssh_command("me@box", None, "true", timeout=1)
    for host in ("-oProxyCommand=x", "box;id", "box -v"):
        with pytest.raises(ValueError):
            platform_compat.run_ssh_command(host, None, "true", timeout=1, reuse_connection=True)

    assert calls == [
        ["ssh", "-o", "ControlMaster=auto", "-p", "2222", "me@box", "true"],
        ["ssh", "me@box", "true"],
    ]


# -- mail text ---------------------------------------------------------------

BODY_RENDER = (ROOT / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")


@needs_node
@pytest.mark.parametrize("html", [
    "<script>hidden words</script >",
    "<script>hidden words</script\n x>",
    "<style>.hidden{color:red}</style >",
])
def test_a_mail_with_only_script_or_style_has_no_visible_text(html):
    script = "\n".join([
        js_function_source("_emailBodyHasVisibleContent", BODY_RENDER),
        js_function_source("_bubbleTurnHasContent", BODY_RENDER),
        f"const html = {json.dumps(html)};",
        "console.log(JSON.stringify([_emailBodyHasVisibleContent(html), _bubbleTurnHasContent({body_html: html})]));",
    ])
    assert _node(script) == [False, False]


@needs_node
def test_signature_text_is_decoded_once():
    # The mail shows the characters "Best, &lt;br&gt; Ana", not a line break.
    script = "\n".join([
        js_function_source("_bodySignatureMine", BODY_RENDER),
        "const names = new Set(['<ana']);",
        "console.log(JSON.stringify([",
        "  _bodySignatureMine('Best, &lt;ana', names),",
        "  _bodySignatureMine('Best, &amp;lt;ana', names),",
        "]));",
    ])
    assert _node(script) == [True, False]


# -- browser panel -----------------------------------------------------------

@needs_node
def test_browser_panel_shows_copies_of_the_reply_nodes():
    source = (ROOT / "static/js/liveBrowser.js").read_text(encoding="utf-8")
    end = source.index("  const refreshAgentLastPop")
    script = """
let agentWorking = false;
const agentPreviousPrompt = null;
const nodes = [{ name: 'text' }, { name: 'link' }];
const clone = { querySelectorAll: () => [], textContent: 'hello', innerHTML: 'hello <a>x</a>', childNodes: nodes };
const row = (kind, extra = {}) => ({ classList: { contains: name => name === kind }, querySelector: () => null, ...extra });
let rows = [row('msg-user'), row('msg-ai', { querySelector: () => ({ cloneNode: () => clone }) })];
globalThis.document = { getElementById: () => ({ children: rows }) };
const shown = [];
const agentLastPop = {};
const agentStepEl = {};
const agentReplyEl = {
  replaceChildren: (...items) => shown.push(items),
  set innerHTML(_value) { throw new Error('parsed as HTML'); },
};
const AGENT_STEPS = { open: 'Opening', click: 'Clicking', snapshot: 'Reading the page' };
""" + source[source.index("  const latestTurn = () => {"):end] + """
showLastAgentReply();
const key = readLastAgentReply().key;
rows = [row('msg-user')];
showLastAgentReply();
const none = agentStepEl.textContent;
agentWorking = true;
const step = text => currentAgentStep([row('agent-thread', { querySelector: () => ({ querySelector: () => ({ textContent: text }) }) })]);
console.log(JSON.stringify({ shown, none, key, empty: readLastAgentReply().key,
  steps: [step('open: https://example.com'), step('snapshot'), currentAgentStep([])] }));
"""
    assert _node(script) == {
        "shown": [[{"name": "text"}, {"name": "link"}], []],
        "none": "No agent reply yet.",
        "key": "hello <a>x</a>",
        "empty": "",
        "steps": ["Opening https://example.com…", "Reading the page…", "Working…"],
    }
    assert "agentLastPop.innerHTML" not in source
