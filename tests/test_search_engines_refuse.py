import pytest

from services.search import core, providers


@pytest.fixture
def searxng(monkeypatch, tmp_path):
    reply = {"results": [], "unresponsive_engines": []}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return reply

    monkeypatch.setattr(providers.httpx, "get", lambda *a, **k: Response())
    monkeypatch.setattr(core, "SEARCH_CACHE_DIR", tmp_path)
    monkeypatch.setattr(core, "search_cache_index", {})
    monkeypatch.setattr(core, "_get_search_settings", lambda: {"search_provider": "searxng"})
    monkeypatch.setattr(core, "_build_provider_chain", lambda primary: ["searxng"])
    monkeypatch.setattr(core, "_augment_scholarly_results", lambda query, results, count: results)
    return reply


def test_refused_search_says_so_and_links_the_setting(searxng):
    searxng["unresponsive_engines"] = [["duckduckgo", "CAPTCHA"], ["google cse", "too many requests"],
                                       ["wikidata", "access denied"]]
    message = core.comprehensive_web_search("next eclipse")
    assert "duckduckgo: CAPTCHA, google cse: too many requests" in message
    assert "wikidata" not in message and "niche" not in message
    assert "could not check it" in message and "(#settings-search--web-search)" in message


def test_an_earlier_refusal_does_not_reach_the_next_search(searxng):
    searxng["unresponsive_engines"] = [["duckduckgo", "CAPTCHA"]]
    core.comprehensive_web_search("next eclipse")
    searxng["unresponsive_engines"] = [["wikidata", "access denied"]]
    assert "No search results found" in core.comprehensive_web_search("a rare name")
