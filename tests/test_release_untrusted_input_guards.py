"""Mail and invite data must not break out of attributes or stall the calendar."""
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ESCAPERS = [
    "static/js/emailLibrary/utils.js",
    "static/js/emailLibrary/signatureFold.js",
    "static/js/research/panel.js",
    "static/js/tasks.js",
]


@pytest.mark.parametrize("path", ESCAPERS)
def test_esc_is_safe_inside_quoted_attributes(path):
    source = (ROOT / path).read_text(encoding="utf-8")
    body = re.search(r"function _esc\(\w+\) \{.*?\n\}", source, re.S).group(0)
    script = """
const document = { createElement: () => ({
  set textContent(v) { this.t = String(v ?? ''); },
  get innerHTML() { return this.t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); },
}) };
""" + body + """
process.stdout.write(_esc(`x" onmouseover='a' <b>&.pdf`));
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert out == "x&quot; onmouseover=&#39;a&#39; &lt;b&gt;&amp;.pdf"


def test_the_inbox_module_builds_no_html_from_mail():
    # It has no escaper of its own, so it must not write markup either.
    source = (ROOT / "static/js/emailInbox.js").read_text(encoding="utf-8")
    assert not re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write|createContextualFragment)\b", source)


def _expand(rule, start="1970, 1, 1", timeout=20):
    # A separate process, because a regression here would never return.
    code = textwrap.dedent(f"""
        from datetime import datetime
        from types import SimpleNamespace
        import routes.calendar_routes as c
        c._event_to_dict = lambda ev, **k: {{"uid": ev.uid}}
        c._recurrence_exdates = lambda ev: []
        ev = SimpleNamespace(uid="u", rrule={rule!r}, dtstart=datetime({start}), dtend=datetime({start}, 1),
                             all_day=False, is_utc=True, tzid=None)
        print("COUNT", len(c._expand_rrule(ev, datetime(2026, 12, 1), datetime(2026, 12, 8))))
    """)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    assert done.returncode == 0, done.stderr[-2000:]
    return int(re.search(r"COUNT (\d+)", done.stdout).group(1))


@pytest.mark.parametrize("rule", [
    "FREQ=SECONDLY",
    "RRULE:FREQ=MINUTELY;INTERVAL=1",
    "freq=secondly;BYMONTH=2;BYMONTHDAY=30",
    "FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=30",
])
def test_expensive_invite_rules_do_not_stall(rule):
    assert _expand(rule) == 0


def test_ordinary_rules_still_expand():
    assert _expand("FREQ=DAILY", "2026, 11, 1") == 7
    assert _expand("FREQ=HOURLY;INTERVAL=12", "2026, 11, 1") == 14
