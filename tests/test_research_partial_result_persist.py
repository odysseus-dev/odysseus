"""A timed-out or failed research run that keeps partial results must save a
complete report: the same stats/raw_report fields as a normal completion, so
the Research Library lists it instead of silently skipping it."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import src.research_handler as research_handler_mod
from src.deep_research import DeepResearcher
from src.research_handler import ResearchHandler


class _PartialResearcher:
    evolving_report = "<think>scratch</think>## Partial findings\nOne useful lead."
    findings = []

    def get_stats(self):
        return {"Duration": "1800s", "Rounds": 4, "Queries": 10, "URLs": 30}


@pytest.fixture
def handler(tmp_path, monkeypatch):
    monkeypatch.setattr(research_handler_mod, "RESEARCH_DATA_DIR", tmp_path)
    return ResearchHandler()


async def _run_with_failure(handler, monkeypatch, exc):
    async def fake_service(*args, _task_entry=None, **kwargs):
        _task_entry["researcher"] = _PartialResearcher()
        raise exc

    monkeypatch.setattr(handler, "call_research_service", fake_service)
    handler.start_research("rp-partial0001", "partial question", "http://llm.test", "m",
                           hard_timeout=60, owner="alice")
    await handler._active_tasks["rp-partial0001"]["task"]


@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), RuntimeError("provider failed")],
                         ids=["hard-timeout", "error"])
async def test_partial_result_is_saved_with_stats_and_raw_report(handler, monkeypatch, tmp_path, exc):
    await _run_with_failure(handler, monkeypatch, exc)

    saved = json.loads((tmp_path / "rp-partial0001.json").read_text(encoding="utf-8"))
    assert saved["status"] == "done"
    assert saved["owner"] == "alice"
    assert saved["stats"] == {"Duration": "1800s", "Rounds": 4, "Queries": 10, "URLs": 30}
    assert saved["raw_report"].startswith("## Partial findings")
    assert "<think>" not in saved["raw_report"]


async def test_partial_result_appears_in_research_library(handler, monkeypatch, tmp_path):
    from routes.research_routes import setup_research_routes

    await _run_with_failure(handler, monkeypatch, asyncio.TimeoutError())
    monkeypatch.setattr("routes.research_routes.DEEP_RESEARCH_DIR", str(tmp_path))
    router = setup_research_routes(handler)
    library = next(r.endpoint for r in router.routes
                   if getattr(r, "path", "") == "/api/research/library" and "GET" in r.methods)

    out = await library(request=SimpleNamespace(state=SimpleNamespace(current_user="alice")),
                        search=None, sort="recent", limit=50, archived=False)

    assert [item["id"] for item in out["research"]] == ["rp-partial0001"]
    assert out["research"][0]["rounds"] == 4


@pytest.mark.parametrize("prior_report", ["", "Previous report"], ids=["fresh", "continuation"])
async def test_timeout_during_first_synthesis(handler, monkeypatch, tmp_path, prior_report):
    researcher = DeepResearcher("http://llm.test", "m")
    complete = Mock()
    prior = [{"summary": "Old evidence"}] if prior_report else []

    async def wait_for_model(*args, **kwargs):
        await asyncio.Event().wait()

    slow_llm = AsyncMock(side_effect=wait_for_model)

    async def service(query, *args, _task_entry, prior_findings, **kwargs):
        _task_entry["researcher"] = researcher
        researcher.findings = [*prior_findings, {
            "url": "https://example.org", "title": "Source", "summary": "New evidence",
        }]
        return await researcher._synthesize(query, researcher.findings, "")

    monkeypatch.setattr(researcher, "_llm", slow_llm)
    monkeypatch.setattr(handler, "call_research_service", service)
    handler.start_research("partial", "question", "http://llm.test", "m", hard_timeout=0.05,
                           prior_report=prior_report, prior_findings=prior, on_complete=complete)
    entry = handler._active_tasks["partial"]
    await entry["task"]

    slow_llm.assert_awaited_once()
    assert entry["status"] == "done"
    saved = json.loads((tmp_path / "partial.json").read_text(encoding="utf-8"))
    assert saved["stats"]
    assert saved["sources"][0]["url"] == "https://example.org"
    assert "New evidence" in saved["raw_report"]
    assert "Old evidence" not in saved["raw_report"]
    assert saved["raw_report"].startswith(prior_report)
    assert "New evidence" in saved["result"]
    complete.assert_called_once()
    assert complete.call_args.args[:2] == ("partial", saved["result"])


@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), RuntimeError("service failed")],
                         ids=["timeout", "service-error"])
async def test_no_draft_or_findings_keeps_error(handler, monkeypatch, tmp_path, exc):
    monkeypatch.setattr(_PartialResearcher, "evolving_report", "")
    await _run_with_failure(handler, monkeypatch, exc)

    assert handler._active_tasks["rp-partial0001"]["status"] == "error"
    assert not (tmp_path / "rp-partial0001.json").exists()


async def test_service_error_before_draft_saves_findings(handler, monkeypatch, tmp_path):
    researcher = DeepResearcher("http://llm.test", "m")
    researcher.findings = [{"summary": "New evidence"}]

    async def failing_service(*args, _task_entry, **kwargs):
        _task_entry["researcher"] = researcher
        raise RuntimeError("service failed")

    monkeypatch.setattr(handler, "call_research_service", failing_service)
    handler.start_research("partial", "question", "http://llm.test", "m")
    await handler._active_tasks["partial"]["task"]

    saved = json.loads((tmp_path / "partial.json").read_text(encoding="utf-8"))
    assert "New evidence" in saved["raw_report"]
