"""One click can allow several tasks, so it first shows what each of them does."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")

CLICK = """
const asked = [], allowed = [];
let clicked = null;
const uiModule = { styledConfirm: async (...args) => { asked.push(args); return ANSWER; } };
const _tasks = TASKS;
const element = () => ({ dataset: {}, style: {}, append() {}, appendChild() {}, replaceChildren() {}, setAttribute() {},
                         addEventListener(_name, run) { clicked = run; } });
const document = { createElement: element, createTextNode: element, getElementById: element, querySelector: element };
async function _doAllow(ids) { allowed.push(...ids); }
SOURCE
_renderPermissionNote(element());
await clicked();
console.log(JSON.stringify({ asked, allowed }));
"""


def _click(tasks, answer):
    source = (ROOT / "static/js/tasks.js").read_text(encoding="utf-8")
    code = source[source.index("const _needsPermission"):source.index("async function _doAllow(")]
    script = CLICK.replace("ANSWER", json.dumps(answer)).replace("TASKS", json.dumps(tasks)).replace("SOURCE", code)
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _task(number, **fields):
    return {"id": str(number), "name": f"Task {number}", "needs_permission": True, **fields}


TWO = [_task(1, prompt="Summarize\n my mail"), _task(2, action="daily_brief"), {"id": "3", "needs_permission": False}]


def test_every_task_is_listed_before_all_are_allowed():
    result = _click(TWO, True)
    (message, options), = result["asked"]
    assert "Task 1: Summarize my mail" in message and "Task 2: daily_brief" in message
    assert options["title"] == "Allow 2 tasks?" and result["allowed"] == ["1", "2"]


def test_cancel_allows_nothing_and_one_task_needs_no_list():
    assert _click(TWO, False)["allowed"] == []
    one = _click(TWO[:1], False)
    assert one == {"asked": [], "allowed": ["1"]}


def test_a_long_instruction_is_cut_visibly():
    message = _click([_task(1, prompt="x" * 500), _task(2)], True)["asked"][0][0]
    assert re.search(r"x{160}…", message) and "x" * 161 not in message and "Task 2: no description" in message


def test_the_buttons_stay_on_the_screen_with_many_tasks():
    from tests.helpers.stylesheets import app_css

    rule = re.search(r"\.styled-confirm-box \.modal-body \{([^}]*)\}", app_css()).group(1)
    assert "max-height:60vh" in rule.replace(" ", "")
    assert re.search(r"\.modal-body \{[^}]*overflow-y:\s*auto", app_css())
