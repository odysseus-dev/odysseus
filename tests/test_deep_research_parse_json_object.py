"""List replies caused object callers to crash (#5076) and drop research sources."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from src.deep_research import DeepResearcher
from src.research_navigator import ResearchNavigator, ResearchPage


def _dr():
    return object.__new__(DeepResearcher)


def test_single_finding_in_array():
    assert _dr()._parse_json_object('[{"summary": "ok"}]') == {"summary": "ok"}


@pytest.mark.parametrize(
    "text", ['[{"summary": "a"}, {"summary": "b"}]', '[]', '"plain text"', '42', 'true', 'null']
)
def test_non_object_reply_returns_none(text):
    assert _dr()._parse_json_object(text) is None


@pytest.mark.parametrize(
    "reply, expected_summary",
    [
        ('[{"summary": "The bridge opened in 1932."}]', "The bridge opened in 1932."),
        ('[{"summary": "a"}, {"summary": "b"}]', None),
    ],
)
def test_fetch_and_extract_keeps_source_for_list_replies(reply, expected_summary):
    url = "https://example.org/bridge"
    researcher = _dr()
    researcher.max_content_chars = 15000
    researcher.extraction_timeout = 30
    researcher.urls_fetched = set()
    researcher.analyzed_urls = [{"url": url}]
    researcher._progress = None
    researcher.navigator = ResearchNavigator()
    researcher.navigator.fetch = AsyncMock(
        return_value=ResearchPage(url=url, success=True, content="The bridge opened in 1932.")
    )
    researcher._llm = AsyncMock(return_value=reply)

    finding = asyncio.run(researcher._fetch_and_extract(url, "When did it open?", "Bridge"))

    assert finding["url"] == url
    if expected_summary is None:
        assert finding["evidence"] == reply
    else:
        assert finding["summary"] == expected_summary
