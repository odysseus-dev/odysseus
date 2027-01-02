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
    return {"id": str(number), "name": f"Task {number}", "needs_permission": True, "permission_revision": f"rev{number}", **fields}


TWO = [_task(1, prompt="Summarize\n my mail"), _task(2, action="daily_brief"), {"id": "3", "needs_permission": False}]


def test_every_task_is_listed_before_all_are_allowed():
    result = _click(TWO, True)
    (message, options), = result["asked"]
    assert "Task 1" in message and "daily_brief" in message
    assert options["title"] == "Allow 2 tasks?" and options["details"] is True
    assert result["allowed"] == [{"id": str(i), "permission_revision": f"rev{i}"} for i in (1, 2)]


@pytest.mark.parametrize("extra", [[], [_task(2)]])
def test_review_shows_the_material_operation_before_any_approval(extra):
    task = _task(1, prompt="x" * 500, task_type="action", action="daily_brief", schedule="cron",
                 cron_expression="0 9 * * *", output_target="email:user@example.test")
    result = _click([task, *extra], False)
    assert result["allowed"] == []
    message = result["asked"][0][0]
    for part in ("x" * 500, "daily_brief", "0 9 * * *", "email:user@example.test"):
        assert part in message


def test_the_buttons_stay_on_the_screen_with_many_tasks():
    from tests.helpers.stylesheets import app_css

    rule = re.search(r"\.styled-confirm-box \.modal-body \{([^}]*)\}", app_css()).group(1)
    assert "max-height:60vh" in rule.replace(" ", "")
    assert re.search(r"\.modal-body \{[^}]*overflow-y:\s*auto", app_css())


@pytest.mark.parametrize("fields, shown", [
    ({"timezone": "Asia/Tokyo"}, "daily 09:00 Asia/Tokyo"),
    ({"timezone": None}, "daily 09:00 UTC"),
])
def test_the_time_is_shown_with_its_zone(fields, shown):
    result = _click([_task(1, schedule="daily", scheduled_time="09:00", **fields)], False)
    assert f"Trigger: {shown}" in result["asked"][0][0]


@pytest.mark.parametrize("timezone_name, expected", [
    ("America/New_York", "Cron: 0 9 * * 1 (America/New_York)"),
    (None, "Cron: 0 9 * * 1 (UTC)"),
])
def test_cron_schedule_label_includes_timezone(timezone_name, expected):
    source = (ROOT / "static/js/tasks.js").read_text(encoding="utf-8")
    code = source[source.index("function _scheduleLabel("):source.index("function _utcTimeToLocal(")]
    script = (
        "const DAYS_OF_WEEK = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];\n"
        "const ordinalSuffix = () => 'th';\n"
        "const _utcTimeToLocal = (t) => t;\n"
        f"{code}\n"
        f"console.log(JSON.stringify(_scheduleLabel({json.dumps({'schedule': 'cron', 'cron_expression': '0 9 * * 1', 'timezone': timezone_name})})));\n"
    )
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == expected


@pytest.mark.parametrize("timezone_name, expected_label", [
    ("America/New_York", "Cron expression (America/New_York)"),
    (None, "Cron expression (UTC)"),
])
def test_cron_editor_label_includes_timezone(timezone_name, expected_label):
    source = (ROOT / "static/js/tasks.js").read_text(encoding="utf-8")
    start = source.index("function updateScheduleOpts()")
    end = source.index("schedSelect.addEventListener('change', updateScheduleOpts);", start)
    code = source[start:end]
    script = (
        "const DAYS_OF_WEEK = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday'];\n"
        "const nodes = [];\n"
        "const makeEl = (tag) => { const el = { tag, className: '', textContent: '', style: {}, value: '', children: [], "
        "appendChild(c) { this.children.push(c); nodes.push(c); } }; return el; };\n"
        "const schedOpts = makeEl('div');\n"
        "const schedSelect = { value: 'cron' };\n"
        "const timeSection = { style: {} };\n"
        "const timeLabel = { textContent: '' };\n"
        "const document = { createElement: makeEl, getElementById: (id) => id === 'task-form-time-section' ? timeSection : (id === 'task-form-time-label' ? timeLabel : null) };\n"
        f"const existing = {json.dumps({'id': 't1', 'schedule': 'cron', 'cron_expression': '0 9 * * 1', 'timezone': timezone_name})};\n"
        f"{code}\n"
        "updateScheduleOpts();\n"
        "console.log(JSON.stringify(nodes.filter(n => n.tag === 'label').map(n => n.textContent)));\n"
    )
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [expected_label]
