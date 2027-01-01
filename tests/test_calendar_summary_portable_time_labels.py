from datetime import UTC, datetime

import src.user_time
from src import ajax_loop


class WindowsDatetime(datetime):
    def strftime(self, fmt):
        if "%-" in fmt:
            raise ValueError("Invalid format string")
        return super().strftime(fmt)


def test_calendar_summary_uses_portable_time_labels(monkeypatch):
    monkeypatch.setattr(src.user_time, "user_timezone", lambda: UTC)
    monkeypatch.setattr(ajax_loop, "datetime", WindowsDatetime)
    raw = (
        "AI: Found 1 event(s) between 2026-09-04 and 2026-09-05:\n"
        "- 2026-09-04T09:05:00Z -> 2026-09-04T10:30:00Z: "
        "[Standup](#event-standup) #work"
    )

    summary = ajax_loop._calendar_list_summary_from_tool_output(raw)

    assert "[Standup](#event-standup) \u2014 Sep 4, 9:05 AM\u201310:30 AM" in summary
    assert "2026-09-04T09:05" not in summary
