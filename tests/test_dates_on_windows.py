"""Windows refuses date codes such as %-d and %-I with "Invalid format string"."""
import re
from pathlib import Path

import pytest

from src.ajax_loop import _calendar_list_summary_from_tool_output

ROOT = Path(__file__).resolve().parents[1]


def test_no_date_code_that_windows_refuses():
    sources = [path for folder in ("core", "mcp_servers", "routes", "scripts", "services", "src")
               for path in (ROOT / folder).rglob("*.py")]
    assert sources
    assert [str(path.relative_to(ROOT)) for path in [*sources, ROOT / "app.py"]
            if re.search(r"strftime\([^)\n]*%-", path.read_text(encoding="utf-8"))] == []


@pytest.mark.parametrize("start, end, shown", [
    ("2027-03-05T15:00:00", "2027-03-05T16:30:00", "Mar 5, 3:00 PM–4:30 PM"),
    ("2027-03-05T00:05:00", "2027-03-05T12:00:00", "Mar 5, 12:05 AM–12:00 PM"),
])
def test_event_times_in_the_list(start, end, shown):
    listing = f"Found 1 event(s):\n- {start} -> {end}: [Dentist](#event-abc)"
    assert shown in _calendar_list_summary_from_tool_output(listing)
