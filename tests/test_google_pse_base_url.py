"""Google PSE endpoint is configurable (issue #7220).

The provider used to always call Google's Custom Search JSON API. An optional
`google_pse_base_url` setting (or GOOGLE_PSE_BASE_URL env var) points the same
request at another Custom Search JSON-compatible service. With neither set the
request is unchanged.
"""

import pytest

from services.search import providers


class _OK:
    status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return {"items": [{"title": "T", "link": "https://example.com", "snippet": "S"}]}


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_get(url, params=None, **_k):
        seen.append((url, params))
        return _OK()

    monkeypatch.setattr(providers, "_safesearch_for", lambda *_a, **_k: None, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "k")
    monkeypatch.setenv("GOOGLE_PSE_CX", "cx")
    monkeypatch.delenv("GOOGLE_PSE_BASE_URL", raising=False)
    monkeypatch.setattr(providers.httpx, "get", fake_get)
    return seen


def test_default_endpoint_unchanged(monkeypatch, calls):
    monkeypatch.setattr(providers, "_get_search_settings", lambda: {}, raising=False)
    results = providers.google_pse_search("hello", count=3)
    assert calls[0][0] == "https://www.googleapis.com/customsearch/v1"
    assert calls[0][1]["q"] == "hello" and calls[0][1]["cx"] == "cx"
    assert results[0]["url"] == "https://example.com"


def test_setting_overrides_endpoint(monkeypatch, calls):
    monkeypatch.setattr(
        providers, "_get_search_settings",
        lambda: {"google_pse_base_url": " https://cse.example.org/customsearch/v1 "}, raising=False,
    )
    providers.google_pse_search("hello", count=3)
    assert calls[0][0] == "https://cse.example.org/customsearch/v1"
    assert calls[0][1]["key"] == "k"


def test_env_var_overrides_endpoint(monkeypatch, calls):
    monkeypatch.setattr(providers, "_get_search_settings", lambda: {}, raising=False)
    monkeypatch.setenv("GOOGLE_PSE_BASE_URL", "https://cse.example.org/customsearch/v1")
    providers.google_pse_search("hello", count=3)
    assert calls[0][0] == "https://cse.example.org/customsearch/v1"


def test_query_in_base_url_is_kept(monkeypatch, calls):
    monkeypatch.setattr(providers, "_get_search_settings", lambda: {}, raising=False)
    monkeypatch.setenv("GOOGLE_PSE_BASE_URL", "https://cse.example.org/customsearch/v1?token=abc")
    providers.google_pse_search("hello", count=3)
    url, params = calls[0]
    assert url == "https://cse.example.org/customsearch/v1"
    assert params["token"] == "abc" and params["q"] == "hello" and params["key"] == "k"


def test_base_url_is_hidden_from_non_admins():
    from src.settings_scrub import is_secret_key
    assert is_secret_key("google_pse_base_url") is True
