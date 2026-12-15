"""Regression tests for the research run budget.

The panel and chat both use ResearchHandler. Two defaults were making runs
much longer than configured: every Auto run was forced through 18 rounds
before the stop model could run, and the soft round budget was fixed at
300 seconds even when the user configured a longer run timeout.
"""

import pytest

from src.research_handler import ResearchHandler


class _FakeDeepResearcher:
    captured = {}

    def __init__(self, **kwargs):
        type(self).captured = kwargs
        self.category = None
        self.findings = []

    async def research(self, query, prior_report="", prior_findings=None, prior_urls=None):
        return "Fake report"

    def get_stats(self):
        return {"Rounds": 1, "Queries": 1, "URLs": 1}


@pytest.mark.asyncio
async def test_auto_rounds_can_stop_before_the_last_round(monkeypatch):
    monkeypatch.setattr("src.deep_research.DeepResearcher", _FakeDeepResearcher)
    handler = ResearchHandler()

    async def noop_probe(*args, **kwargs):
        return None

    monkeypatch.setattr(handler, "_probe_endpoint", noop_probe)

    report = await handler.call_research_service(
        "q", "http://localhost", "model", max_rounds=20, max_time=300,
    )

    assert "Fake report" in report
    assert _FakeDeepResearcher.captured["max_rounds"] == 20
    assert _FakeDeepResearcher.captured["min_rounds"] == 2


@pytest.mark.asyncio
async def test_start_research_uses_configured_timeout_for_soft_budget(monkeypatch):
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: 1800 if key == "research_run_timeout_seconds" else default,
    )
    handler = ResearchHandler()
    captured = {}

    async def fake_call_research_service(*args, **kwargs):
        captured.update(kwargs)
        return "Report"

    monkeypatch.setattr(handler, "call_research_service", fake_call_research_service)
    monkeypatch.setattr(handler, "_save_result", lambda *args, **kwargs: None)

    session_id = "rp-test-timeout"
    handler.start_research(session_id, "q", "http://localhost", "model")
    await handler._active_tasks[session_id]["task"]

    assert captured["max_time"] == 1800
    handler._active_tasks.pop(session_id, None)
