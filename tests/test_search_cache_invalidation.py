"""Regression test for invalidate_search_cache key construction.

The write path (`searxng_search_results`) stores a cache entry under
``_search_cache_key(query, count, time_filter)`` where ``count`` is the
admin-configured result count (``_get_result_count()``, default **5**) — it
replaces the caller's default of 10 with the configured value before building
the key.

The original ``invalidate_search_cache`` hardcoded ``f"{query}|10|None"``, so it
never matched the key the write path actually produced (``|5|None`` by default)
and silently failed to invalidate anything — a contract violation of its own
docstring ("invalidate ... just the given query"). The fix derives the count
from ``_get_result_count()`` so invalidation matches the stored default entry.
"""
import pytest

from services.search import providers
from src.search import core


def test_invalidate_uses_configured_count_not_hardcoded_10(tmp_path, monkeypatch):
    query = "python tutorial"
    result_count = 5  # documented default of _get_result_count()

    # Pin the configured count and redirect the cache dir to keep the test hermetic.
    monkeypatch.setattr(core, "_get_result_count", lambda: result_count)
    monkeypatch.setattr(core, "SEARCH_CACHE_DIR", tmp_path)

    # Reproduce exactly what searxng_search_results writes for a default search:
    # the caller's default count of 10 is replaced by result_count, time_filter=None.
    write_key = core._search_cache_key(query, result_count)
    cache_file = tmp_path / f"{write_key}.cache"
    cache_file.write_text("{}", encoding="utf-8")
    core.search_cache_index[write_key] = None

    try:
        core.invalidate_search_cache(query)

        assert not cache_file.exists(), (
            "invalidate_search_cache failed to remove the entry the write path "
            "stored under the configured result count — it used a mismatched key."
        )
        assert write_key not in core.search_cache_index
    finally:
        core.search_cache_index.pop(write_key, None)


@pytest.fixture
def ddg_search(tmp_path, monkeypatch):
    """Run real cached searches against a stubbed DuckDuckGo provider."""
    settings = {"search_provider": "duckduckgo", "search_safesearch": "off"}
    calls = []

    def fake_call_provider(name, query, count, time_filter=None):
        level = providers._safesearch_for("duckduckgo_lib")
        calls.append(level)
        return [{
            "title": "Python tutorial",
            "url": f"https://example.org/{level}",
            "snippet": "A python tutorial",
        }]

    monkeypatch.setattr(core, "_get_search_settings", lambda: settings)
    monkeypatch.setattr(providers, "_get_search_settings", lambda: settings)
    monkeypatch.setattr(core, "_get_result_count", lambda: 5)
    monkeypatch.setattr(core, "SEARCH_CACHE_DIR", tmp_path)
    monkeypatch.setattr(core, "search_cache_index", {})
    monkeypatch.setattr(core, "_build_provider_chain", lambda provider: [provider])
    monkeypatch.setattr(core, "_call_provider", fake_call_provider)
    monkeypatch.setattr(core, "_record_query", lambda *_a, **_k: None)
    return settings, calls


@pytest.mark.parametrize(
    ("before", "after", "expected_calls"),
    [("off", "strict", ["off", "on"]), ("strict", "off", ["on", "off"])],
)
def test_changing_safesearch_level_makes_a_new_search(ddg_search, before, after, expected_calls):
    settings, calls = ddg_search

    settings["search_safesearch"] = before
    first = core.searxng_search_results("python tutorial")
    # Same level: served from cache.
    assert core.searxng_search_results("python tutorial") == first
    assert calls == expected_calls[:1]

    settings["search_safesearch"] = after
    second = core.searxng_search_results("python tutorial")
    assert calls == expected_calls
    assert second[0]["url"] == f"https://example.org/{expected_calls[1]}"


@pytest.mark.parametrize("query", ["python tutorial", "latest news about python tutorial"])
def test_invalidate_removes_entry_written_by_search(ddg_search, tmp_path, query):
    core.searxng_search_results(query)
    assert list(tmp_path.glob("*.cache"))

    core.invalidate_search_cache(query)

    assert not list(tmp_path.glob("*.cache"))
    assert core.search_cache_index == {}
