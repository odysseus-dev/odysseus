from datetime import UTC, datetime

import src.user_time
from src import agent_loop


class WindowsDatetime(datetime):
    def strftime(self, fmt):
        if "%-" in fmt:
            raise ValueError("Invalid format string")
        return super().strftime(fmt)


def _patch_windows_strftime(monkeypatch):
    monkeypatch.setattr(src.user_time, "user_timezone", lambda: UTC)
    monkeypatch.setattr(agent_loop, "datetime", WindowsDatetime)


def test_calendar_summary_uses_portable_time_labels(monkeypatch):
    _patch_windows_strftime(monkeypatch)
    raw = (
        "AI: Found 1 event(s) between 2026-09-04 and 2026-09-05:\n"
        "- 2026-09-04T09:05:00Z -> 2026-09-04T10:30:00Z: "
        "[Standup](#event-standup) #work"
    )

    summary = agent_loop._calendar_list_summary_from_tool_output(raw)

    assert "[Standup](#event-standup) — Sep 4, 9:05 AM–10:30 AM" in summary
    assert "2026-09-04T09:05" not in summary


def test_friendly_email_date_uses_portable_time_labels(monkeypatch):
    _patch_windows_strftime(monkeypatch)

    assert agent_loop._friendly_email_date("2026-09-04T09:05:00Z") == "Sep 4, 9:05 AM"
