"""How long a research run may search before it writes its report."""
import asyncio

import pytest

from src import research_handler as handler_module
from src.research_handler import ResearchHandler, run_time_limit, search_time_limit

CLOUD, LOCAL = "https://api.example.com/v1/chat/completions", "http://192.168.1.20:8000/v1/chat/completions"


@pytest.mark.parametrize("endpoint, run_limit, seconds", [
    (CLOUD, 1800, 300), (CLOUD, 7200, 300), (CLOUD, None, 300),
    (LOCAL, 1800, 1350), (LOCAL, 7200, 5400), (LOCAL, 60, 45), (LOCAL, None, 1800),
])
def test_a_self_hosted_model_searches_longer_and_keeps_time_for_the_report(endpoint, run_limit, seconds):
    assert search_time_limit(endpoint, run_limit) == seconds


@pytest.mark.parametrize("setting, seconds", [(1800, 1800), ("900", 900), (0, None), (5, 60), (10**9, 86400), ("x", 1800)])
def test_the_run_limit_comes_from_the_settings(monkeypatch, setting, seconds):
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: setting)
    assert run_time_limit() == seconds


@pytest.mark.parametrize("chosen, used", [(None, 5400), (90, 90)])
async def test_a_run_uses_it_unless_the_caller_chose_a_time(monkeypatch, tmp_path, chosen, used):
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: 7200)
    monkeypatch.setattr(handler_module, "DEEP_RESEARCH_DIR", str(tmp_path))
    research, seen = ResearchHandler(), []

    async def service(*args, max_time, **kwargs):
        seen.append(max_time)
        return "report"

    monkeypatch.setattr(research, "call_research_service", service)
    research.start_research("rp-limit", "question", LOCAL, "model", max_time=chosen)
    await asyncio.wait_for(research._active_tasks["rp-limit"]["task"], 5)
    assert seen == [used]
