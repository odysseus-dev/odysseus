from datetime import UTC, datetime

import src.user_time
from src import tool_result_summaries


class WindowsDatetime(datetime):
    def strftime(self, fmt):
        if "%-" in fmt:
            raise ValueError("Invalid format string")
        return super().strftime(fmt)


def test_calendar_summary_uses_portable_time_labels(monkeypatch):
    monkeypatch.setattr(src.user_time, "user_timezone", lambda: UTC)
    monkeypatch.setattr(tool_result_summaries, "datetime", WindowsDatetime)
    raw = (
        "AI: Found 1 event(s) between 2026-09-04 and 2026-09-05:\n"
        "- 2026-09-04T09:05:00Z -> 2026-09-04T10:30:00Z: "
        "[Standup](#event-standup) #work"
    )

    summary = tool_result_summaries._calendar_list_summary_from_tool_output(raw)

    assert "[Standup](#event-standup) — Sep 4, 9:05 AM–10:30 AM" in summary
    assert "2026-09-04T09:05" not in summary
