"""Fast top-result lookup for navigational queries (no page fetch, no LLM)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.search import search_routes


class _FakeRequest:
    def __init__(self, payload):
        self._payload = payload
        self.query_params = {}
        self.headers = {"content-type": "application/json"}

    async def json(self):
        return self._payload


def _endpoint(path="/api/search/top", domain_store=None):
    router = search_routes.setup_search_routes(None, domain_store=domain_store)
    return next(route for route in router.routes if getattr(route, "path", "") == path)


def test_top_search_returns_provider_results_without_page_fetch(monkeypatch):
    captured = {}

    def fake_search(query, count=10):
        captured["query"] = query
        captured["count"] = count
        return [
            {
                "title": "Grok",
                "url": "https://grok.com/",
                "snippet": "Grok is xAI's chatbot.",
                "provider": "searxng",
                "engines": ["google"],
            },
            {
                "title": "Unsafe",
                "url": "javascript:alert(1)",
                "snippet": "not a web result",
            },
            {
                "title": "Grok on Wikipedia",
                "url": "https://en.wikipedia.org/wiki/Grok",
                "snippet": "Encyclopedia article.",
                "provider": "searxng",
            },
        ]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)

    payload = asyncio.run(_endpoint().endpoint(_FakeRequest({"query": "  grok.com ", "limit": 3})))

    assert captured == {"query": "grok.com", "count": 3}
    assert payload["query"] == "grok.com"
    assert payload["top"]["url"] == "https://grok.com/"
    assert [row["url"] for row in payload["results"]] == [
        "https://grok.com/",
        "https://en.wikipedia.org/wiki/Grok",
    ]
    assert all("engines" not in row for row in payload["results"])


def test_top_search_clamps_limit_and_requires_query(monkeypatch):
    calls = []
    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: calls.append((query, count)) or [],
    )
    route = _endpoint()

    empty = asyncio.run(route.endpoint(_FakeRequest({"query": "   "})))
    assert empty["error"] == "query is required"
    assert calls == []

    clamped = asyncio.run(route.endpoint(_FakeRequest({"query": "google maps", "limit": 99})))
    assert clamped["results"] == []
    assert calls == [("google maps", 10)]


def test_top_search_fails_open(monkeypatch):
    def fail(query, count=10):
        raise RuntimeError("SearXNG down")

    monkeypatch.setattr(search_routes, "searxng_search_results", fail)

    payload = asyncio.run(_endpoint().endpoint(_FakeRequest({"query": "grok.com"})))

    assert payload["results"] == []
    assert payload["top"] is None
    assert payload["error"]
    assert "SearXNG down" not in payload["error"]


def test_top_search_skip_domain_does_not_lookup_or_learn(monkeypatch):
    class Store:
        def __init__(self):
            self.lookups = []
            self.remembers = []

        def lookup(self, query):
            self.lookups.append(query)
            return {"query": "expanded", "name": "Example", "url": "https://example.com/"}

        def remember(self, *args):
            self.remembers.append(args)

    store = Store()
    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: [
            {"title": "Result", "url": "https://example.com/", "snippet": "x"},
        ],
    )

    payload = asyncio.run(
        _endpoint(domain_store=store).endpoint(
            _FakeRequest({"query": "agent search", "limit": 10, "skip_domain": True})
        )
    )

    assert store.lookups == []
    assert store.remembers == []
    assert "domain" not in payload["results"][0]
    assert payload["top"]["url"] == "https://example.com/"


def test_top_search_require_domain_skips_provider_without_rag_hit(monkeypatch):
    calls = []

    class Store:
        def lookup(self, query):
            return None

        def remember(self, *args):
            pass

    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: calls.append((query, count)) or [],
    )

    payload = asyncio.run(
        _endpoint(domain_store=Store()).endpoint(
            _FakeRequest({"query": "try again", "require_domain": True})
        )
    )

    assert calls == []
    assert payload["top"] is None
    assert payload["domain"] is None
    assert payload["skipped"] == "no_domain_match"


def test_top_search_require_domain_searches_after_rag_hit(monkeypatch):
    captured = {}

    class Store:
        def lookup(self, query):
            return {
                "query": "Try Again Aaliyah",
                "name": "Try Again",
                "url": "https://en.wikipedia.org/wiki/Try_Again_(Aaliyah_song)",
            }

        def remember(self, *args):
            pass

    def fake_search(query, count=10):
        captured["query"] = query
        captured["count"] = count
        return [
            {
                "title": "Try Again (Aaliyah song) - Wikipedia",
                "url": "https://en.wikipedia.org/wiki/Try_Again_(Aaliyah_song)",
                "snippet": "Aaliyah song.",
            },
        ]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)

    payload = asyncio.run(
        _endpoint(domain_store=Store()).endpoint(
            _FakeRequest({"query": "try again", "require_domain": True})
        )
    )

    assert captured == {"query": "Try Again Aaliyah", "count": 3}
    assert payload["domain"]["name"] == "Try Again"
    assert payload["top"]["url"] == "https://en.wikipedia.org/wiki/Try_Again_(Aaliyah_song)"


def test_top_search_parses_form_string_booleans_correctly(monkeypatch):
    calls = []

    class Store:
        def lookup(self, query, owner=None):
            return None

        def remember(self, *args, **kwargs):
            pass

    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: calls.append((query, count)) or [
            {"title": "Example", "url": "https://example.com/", "snippet": "ok"},
        ],
    )

    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace(), domain_store=Store()))
    client = TestClient(app)

    # String "false" and "0" in FormData must be parsed as False, not True.
    res = client.post(
        "/api/search/top",
        data={"query": "example", "require_domain": "false", "skip_domain": "0"},
    )
    assert res.status_code == 200
    body = res.json()
    assert "skipped" not in body
    assert body["top"]["url"] == "https://example.com/"
    assert calls == [("example", 3)]

    # String "true" in FormData must be parsed as True.
    calls.clear()
    res_true = client.post(
        "/api/search/top",
        data={"query": "example", "require_domain": "true"},
    )
    assert res_true.status_code == 200
    assert res_true.json()["skipped"] == "no_domain_match"
    assert calls == []


def test_instant_lookup_is_first_message_and_rag_gated():
    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")
    routes = Path("routes/search/search_routes.py").read_text(encoding="utf-8")

    assert "const _hasPriorUserMessage = !!document.querySelector('#chat-history .msg-user')" in chat
    assert "Number(_currentSession?.message_count || 0) > 0" in chat
    assert "if (!_hasPriorUserMessage && !approvalForSend" in chat
    assert "requireDomain: true" in slash
    assert "body.require_domain = true" in slash
    assert 'require_domain = _parse_bool(values.get("require_domain"))' in routes


def test_quick_lookup_wiring_is_present():
    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")

    assert "/api/search/top" in slash
    assert "async function _cmdGo(" in slash
    assert "const data = await _fetchSearchPayload(query, 10, 8000, { noSave: !shouldPersist });" in slash
    assert "go: {" in slash
    assert "const persistMeta = { source: 'slash' };" in slash
    assert "_persistMsg('assistant', finalText, persistMeta, originSessionId)" in slash
    assert "export async function autoQuickLookup(" in slash
    assert "function _autoLookupTarget(" in slash
    assert "function _autoLookupMatches(" in slash
    assert "result?.domain" in slash
    assert "baseLabel" not in slash
    assert "const label = domainName" not in slash
    assert "_stripSearchPreviewChrome" in slash
    assert "data-quick-lookup-more" in slash
    assert "data-quick-lookup-results" in slash
    assert "data-quick-lookup-images" in slash
    assert "data-quick-lookup-image-results" in slash
    assert "data-quick-lookup-images-more" in slash
    assert 'class="chat-image-skeleton"' in slash
    assert "<span>More Results</span>" in slash
    assert "const BATCH_SIZE = 9;" in slash
    assert "images.length + BATCH_SIZE" in slash
    assert "items.slice(0, -1)" in slash
    assert "targetCountForPage" not in slash
    assert "images.slice(start, start + PAGE_SIZE)" not in slash
    assert "/api/search/images?q=" in slash
    assert "function _imageResultMarkup(" in slash
    assert "function _imageGridMarkup(" in slash
    assert "function _wireQuickLookupImages(" in slash
    assert "const setImagesBusy = (busy) => {" in slash
    assert "const setMoreBusy = (busy) => {" in slash
    assert "data-summarize-url" in slash
    assert "function _summarizeButtonMarkup(" in slash
    assert "function _wireQuickLookupSummarize(" in slash
    assert "options.kind || 'whirlpool'" in slash
    assert "options.elapsed" in slash
    assert "Searching ${trimmed}" in slash
    assert "Searching ${query}" in slash
    assert slash.count("text-overflow:ellipsis;white-space:nowrap") >= 2
    assert slash.index("data-quick-lookup-results") < slash.index("data-quick-lookup-more")
    assert slash.index("data-quick-lookup-image-results") < slash.index("data-quick-lookup-more")
    assert "data-quick-lookup-images-label" in slash
    assert "function _imagesButtonMarkup(" in slash
    assert "Search Images" in slash
    assert "setImagesLabel('Search Images')" in slash
    assert "_scrollQuickLookupToBottom(reply)" in slash
    assert "behavior: 'smooth'" in slash
    assert "showQuickLookupCard(" in slash
    assert "_wireQuickLookupMore(reply, result.query, result.top)" in slash
    assert "_wireQuickLookupImages(reply, result.query)" in slash
    assert "_wireQuickLookupSummarize(reply)" in slash
    assert "slashCommands.autoQuickLookup(autoLookupText, {" in chat
    assert "signal: _autoQuickLookupController.signal" in chat
    assert "slashCommands.showQuickLookupCard(_pendingQuickLookup, { persist: !isIncognitoForSend, sessionId: streamSessionId })" in chat


def test_quick_lookup_respects_incognito_and_session_switch_and_search_more_controls():
    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")

    # Incognito guard in _persistMsg and chat.js callers
    assert "function _isIncognitoActive()" in slash
    assert "if (_isIncognitoActive()) return;" in slash
    assert "persist: !isIncognitoForSend, sessionId: streamSessionId" in chat

    # Session-switch guard before persisting / replacing DOM
    assert "const originSessionId = options.sessionId || sessionModule.getCurrentSessionId();" in slash
    assert "currentSessionId !== originSessionId" in slash

    # Search more uses active provider/fallback chain and never locks "Show less"
    more_block = slash.split("function _wireQuickLookupMore", 1)[1].split("export async function autoQuickLookup", 1)[0]
    assert "provider: 'auto'" in more_block
    assert "provider: 'searxng'" not in more_block
    assert "const hasLoaded = panel.dataset.loaded === 'true';" in more_block
    assert "if (hasLoaded || !exhausted)" in more_block


def test_pending_instant_lookup_is_reused_or_aborted_for_agent_search():
    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    chat = Path("static/js/chat.js").read_text(encoding="utf-8")

    assert "const externalSignal = options.signal || null;" in slash
    assert "externalSignal.addEventListener('abort', forwardAbort, { once: true });" in slash
    assert "signal: controller?.signal || externalSignal || undefined" in slash
    assert "async function _fetchTopResult(query, timeoutMs = 8000, signal = null)" in slash
    assert "_fetchTopResult(target, 5000, options.signal || null)" in slash
    assert "{ requireDomain: true, signal }" in slash

    assert "_autoQuickLookupDone = _pendingQuickLookup;" in chat
    assert "_pendingResult = await Promise.race([" in chat
    assert "setTimeout(() => resolve(null), 900)" in chat
    assert "_autoQuickLookupController?.abort()" in chat
    assert "const _reusePending = !!_pendingResult && _sameQuery" in chat
    assert "slashCommands.showInlineSearchPreview(_searchQuery" in chat


def test_quick_lookup_images_do_not_force_scroll_to_bottom():
    src = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    block = src.split("function _wireQuickLookupImages", 1)[1].split(
        "function _scrollQuickLookupToBottom", 1
    )[0]
    assert "uiModule.scrollHistory()" not in block
    assert "uiModule.setAutoScroll?.(false)" not in block


def test_saved_search_cards_do_not_render_message_action_footers():
    source = Path("static/js/chatRenderer.js").read_text(encoding="utf-8")
    assert "metadata?.quick_lookup || metadata?.source === 'slash'" in source
    assert "if (!hasSearchChrome) wrap.appendChild(createMsgFooter(wrap));" in source

    slash = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    assert "slashReply('', { persist: false, showFooter: false })" in slash


def test_quick_lookup_snippet_expand_uses_standard_spinner_and_wires_late_results():
    src = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    block = src.split("function _wireQuickLookupSnippets", 1)[1].split(
        "function _wireQuickLookupSummarize", 1
    )[0]
    assert "spinnerModule.createWhirlpool(12)" in block
    assert "btn.appendChild(spinner.element)" in block
    assert "ASCII_FRAMES" not in block
    assert "block.dataset.snippetWired" in block
    assert "setButtonBusy(btn)" in block

    more = src.split("function _wireQuickLookupMore", 1)[1].split(
        "function _wireQuickLookupImages", 1
    )[0]
    assert "panel.insertAdjacentHTML('beforeend', html);" in more
    assert "_wireQuickLookupSnippets(reply);" in more


def test_search_images_route_returns_normalized_rows(monkeypatch):
    calls = {}

    def fake_image_search(query, count, time_filter):
        calls.update(query=query, count=count, time_filter=time_filter)
        return [{
            "title": "Synthetic sample",
            "image": "https://example.com/full.jpg",
            "thumbnail": "https://example.com/thumb.jpg",
            "page_url": "https://example.com/page",
        }]

    monkeypatch.setattr(search_routes, "image_search", fake_image_search)
    app = FastAPI()
    app.include_router(search_routes.setup_search_routes(SimpleNamespace()))
    response = TestClient(app).get("/api/search/images?q=sample&count=9")

    assert response.status_code == 200
    assert response.json()["images"][0]["thumbnail"] == "https://example.com/thumb.jpg"
    assert calls == {"query": "sample", "count": 9, "time_filter": None}


def test_quick_lookup_spinners_render_before_labels():
    src = Path("static/js/slashCommands.js").read_text(encoding="utf-8")
    assert "btn.insertBefore(imagesSpinner.element, btn.firstChild)" in src
    assert "more.insertBefore(imageMoreSpinner.element, more.firstChild)" in src
    assert "btn.insertBefore(moreSpinner.element, btn.firstChild)" in src
    assert "searchMoreBtn.insertBefore(searchMoreSpinner.element, searchMoreBtn.firstChild)" in src


def test_greetings_are_not_quick_lookup_targets():
    src = (Path(__file__).resolve().parents[1] / "static/js/slashCommands.js").read_text(encoding="utf-8")
    stopwords = src[src.index("const _AUTO_LOOKUP_STOPWORDS"):src.index("function _autoLookupBareTarget")]
    for greeting in ("hello", "hi", "hey", "yo", "sup", "howdy"):
        assert f"'{greeting}'" in stopwords


def test_quick_lookup_image_results_open_directly():
    src = (Path(__file__).resolve().parents[1] / "static/js/slashCommands.js").read_text(encoding="utf-8")
    anchor = src[src.index("function _imageResultMarkup"):src.index("function _imageResultKey")]
    assert 'data-direct-open="1"' in anchor
