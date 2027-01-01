"""Names that were missing at runtime, hidden by broad exception handlers."""
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_deleted_occurrences_reach_the_calendar_server():
    from src.caldav_writeback import build_event_ical

    event = {"uid": "weekly", "summary": "Weekly", "rrule": "FREQ=WEEKLY", "is_utc": True,
             "dtstart": datetime(2026, 7, 1, 14), "dtend": datetime(2026, 7, 1, 15),
             "recurrence_exdates": ["2026-07-08T14:00"]}
    assert "EXDATE:20260708T140000Z" in build_event_ical(event)
    event.update(all_day=True, recurrence_exdates=["2026-07-08"])
    assert re.search(r"EXDATE.*:20260708", build_event_ical(event))


def test_direct_xml_calls_are_removed_from_the_visible_answer():
    from src.tool_parsing import strip_tool_blocks

    text = 'Before <tool_a>{"x": 1}</tool_a> middle <tool_b>{"y": 2}</tool_b> after'
    assert strip_tool_blocks(text, additional_tool_names=["tool_a", "tool_b"]) == "Before  middle  after"


def test_app_can_read_the_token_reset_marker():
    """Revoked API tokens leave the cache through this file."""
    from core.auth import token_change_marker
    from src.constants import DATA_DIR

    assert token_change_marker() == Path(DATA_DIR) / "tokens.dirty"
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "marker = token_change_marker().stat().st_mtime_ns" in source
    assert re.search(r"(?m)^\s*from core\.auth import .*\btoken_change_marker$", source)
