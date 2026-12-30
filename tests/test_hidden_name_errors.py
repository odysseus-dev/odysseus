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
    from src.tool_parsing import _strip_spans

    text = "Before <a>1</a> middle <b>2</b> after"
    spans = [(text.index("<b>"),) * 2 + (text.index(" after"),) * 2,
             (text.index("<a>"),) * 2 + (text.index(" middle"),) * 2]
    assert _strip_spans(text, spans) == "Before  middle  after"


def test_app_can_read_the_token_reset_marker():
    """Revoked API tokens leave the cache through this file."""
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'Path(DATA_DIR) / "tokens.dirty"' in source
    assert re.search(r"(?m)^\s*from pathlib import Path$", source)
