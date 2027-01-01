"""Keenable, Exa and Parallel search through their hosted MCP servers.

No network. The canned answers have the shapes the live servers were seen to
send; only ``httpx.post`` is replaced, so the real response decoding runs.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from bs4 import BeautifulSoup

from services.search import core, mcp_providers, providers
from services.search.analytics import SearchEngineError

STATIC = Path(__file__).resolve().parents[1] / "static"
PAGE = "https://docs.example.org/guide"
KEYLESS = ("keenable", "exa", "parallel")
SEARCH = {
    "keenable": mcp_providers.keenable_search,
    "exa": mcp_providers.exa_search,
    "parallel": mcp_providers.parallel_search,
}
HOSTS = {"keenable": "api.keenable.ai", "exa": "mcp.exa.ai", "parallel": "mcp.parallel.ai"}
KEY_ENV = {name: f"{name.upper()}_API_KEY" for name in KEYLESS}
KEY_SETTING = {name: f"{name}_api_key" for name in KEYLESS}


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """Empty settings and environment; a test fills in what it needs."""
    values = {}
    monkeypatch.setattr(providers, "_get_search_settings", lambda: values)
    monkeypatch.setattr(core, "_get_search_settings", lambda: values)
    for name in KEY_ENV.values():
        monkeypatch.delenv(name, raising=False)
    return values


@pytest.fixture
def server(monkeypatch):
    """Answers every request with ``server.reply`` and keeps what was sent."""

    class Server:
        def __init__(self):
            self.reply = None
            self.sent = []

        @property
        def arguments(self):
            return self.sent[-1]["json"]["params"]["arguments"]

    fake = Server()

    def post(url, **kwargs):
        fake.sent.append({"url": url, **kwargs})
        if isinstance(fake.reply, Exception):
            raise fake.reply
        return fake.reply

    monkeypatch.setattr(mcp_providers.httpx, "post", post)
    return fake


def failure(name):
    """The kind and the words of the error that one search ends in."""
    with pytest.raises(SearchEngineError) as caught:
        SEARCH[name]("q", 2)
    return type(caught.value).__name__, str(caught.value)


def rpc(answer, **result):
    """A tool's text, or JSON document, in the JSON-RPC response around it."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    result = {"content": [{"type": "text", "text": text}], **result}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}, ensure_ascii=False)


def plain(answer, **result):
    """How Keenable answers: the JSON-RPC response itself."""
    return body(rpc(answer, **result))


def event(answer, **result):
    """How Exa and Parallel answer: one server-sent event."""
    return body(f"event: message\ndata: {rpc(answer, **result)}\n\n", kind="text/event-stream")


def body(text, status=200, kind="application/json", **headers):
    return httpx.Response(
        status,
        content=text.encode(),
        headers={"content-type": kind, **{k.replace("_", "-"): v for k, v in headers.items()}},
    )


def keenable_answer(*hits):
    return {"session_id": "ks_1", "id": "srh_1", "query": "q", "mode": "pro", "results": list(hits)}


KEENABLE_HIT = {
    "id": "srh_1.1",
    "title": "A guide",
    "url": PAGE,
    "snippet": "How it\n\n works.",
    "published_at": "2026-03-26T08:13:10Z",
    "acquired_at": "2026-12-23T08:13:10Z",
}


def exa_answer(*hits):
    return {"requestId": "1", "resolvedSearchType": "auto", "results": list(hits), "searchTime": 1}


EXA_HIT = {
    "id": PAGE, "title": "A guide", "url": PAGE, "publishedDate": "2026-03-26T08:13:10.000Z",
    "highlights": ["How it\n\n works."],
}


def parallel_answer(*hits):
    return {"search_id": "search_1", "results": list(hits), "warnings": None, "session_id": "s"}


PARALLEL_HIT = {
    "url": PAGE, "title": "A guide", "publish_date": "2026-03-26", "excerpts": ["How it\n\n works."],
}
ANSWER = {
    "keenable": (keenable_answer, KEENABLE_HIT),
    "exa": (exa_answer, EXA_HIT),
    "parallel": (parallel_answer, PARALLEL_HIT),
}
GOOD = {
    "keenable": lambda: plain(keenable_answer(KEENABLE_HIT)),
    "exa": lambda: event(exa_answer(EXA_HIT)),
    "parallel": lambda: event(parallel_answer(PARALLEL_HIT)),
}
NOTHING = {
    "keenable": lambda: plain(keenable_answer()),
    "exa": lambda: event(exa_answer()),
    "parallel": lambda: event(parallel_answer()),
}


def days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


# ── What every provider does ──

@pytest.mark.parametrize("name", KEYLESS)
def test_a_hit_has_the_shape_other_providers_return(server, name):
    server.reply = GOOD[name]()
    assert SEARCH[name]("path glob", 3) == [
        {"title": "A guide", "url": PAGE, "snippet": "How it works.", "age": "2026-03-26"}
    ]


@pytest.mark.parametrize("name", KEYLESS)
def test_one_request_calls_the_tool_without_a_handshake_or_a_key(server, name):
    server.reply = GOOD[name]()
    SEARCH[name]("path glob", 3)
    (request,) = server.sent
    assert httpx.URL(request["url"]).host == HOSTS[name]
    assert request["json"]["method"] == "tools/call"
    assert request["headers"]["Accept"] == "application/json, text/event-stream"
    assert not {"Authorization", "X-API-Key"} & set(request["headers"])


@pytest.mark.parametrize("name", KEYLESS)
def test_an_empty_query_is_not_sent(server, name):
    assert SEARCH[name]("") == SEARCH[name]("  \n") == []
    assert server.sent == []


@pytest.mark.parametrize("name", KEYLESS)
def test_no_results_is_empty_and_not_a_failure(server, name):
    server.reply = NOTHING[name]()
    assert SEARCH[name]("zzqxv", 3) == []


@pytest.mark.parametrize("name", KEYLESS)
def test_a_bad_hit_does_not_lose_the_others(server, name):
    text_field = {"keenable": "snippet", "exa": "highlights", "parallel": "excerpts"}[name]
    answer, good = ANSWER[name]
    server.reply = event(answer(
        None, "text", {}, {**good, "url": None}, {**good, "url": 7}, {**good, "url": "javascript:alert(1)"},
        {"url": PAGE, "title": None, text_field: None},
        {"url": PAGE, "title": 404, text_field: [None, "One.", 2, "Two."]},
        good,
    ))
    assert SEARCH[name]("q", 9) == [
        {"title": "", "url": PAGE, "snippet": "", "age": ""},
        {"title": "404", "url": PAGE, "snippet": "One. … Two.", "age": ""},
        {"title": "A guide", "url": PAGE, "snippet": "How it works.", "age": "2026-03-26"},
    ]


@pytest.mark.parametrize("name", KEYLESS)
@pytest.mark.parametrize("reply, kind, reason", [
    (body("", 429, retry_after="48073"), "RateLimitError", "rate limited, retry in 48073s"),
    (body('{"error": "requires_auth", "message": "Malformed API key."}', 401),
     "SearchEngineError", "HTTP 401: Malformed API key."),
    (body("<html>Bad gateway</html>", 502), "SearchEngineError", "HTTP 502: Bad Gateway"),
    (body('{"jsonrpc": "2.0", "id": 1, "error": {"code": -32603}}'),
     "SearchEngineError", "an error with no details"),
    (body(rpc("The tool changed.", isError=True)), "SearchEngineError", "The tool changed."),
    (body("<html>"), "ParseError", "unreadable answer (JSONDecodeError)"),
    (body("[1, 2]"), "ParseError", "unreadable answer"),
    (body("event: ping\n\n", kind="text/event-stream"), "ParseError", "unreadable answer"),
    (body(rpc({"results": None})), "ParseError", "unreadable answer"),
    (body(rpc({"results": {"web": []}})), "ParseError", "unreadable answer"),
    (httpx.ReadTimeout("timed out"), "NetworkError", "connection failed (ReadTimeout)"),
])
def test_a_failure_says_what_went_wrong(server, name, reply, kind, reason):
    server.reply = reply
    assert failure(name) == (kind, reason)


@pytest.mark.parametrize("name", KEYLESS)
def test_an_error_never_repeats_the_key(server, settings, name):
    settings[KEY_SETTING[name]] = "secret-1"
    server.reply = body('{"message": "Invalid API key: secret-1."}', 401)
    assert failure(name) == ("SearchEngineError", "HTTP 401: Invalid API key: [key].")
    # What httpx says of a header it refuses to send quotes the header.
    server.reply = httpx.LocalProtocolError("Illegal header value b'Bearer secret-1'")
    assert failure(name) == ("NetworkError", "connection failed (LocalProtocolError)")


# ── Keenable ──

def test_keenable_asks_for_json_and_names_the_app(server):
    server.reply = GOOD["keenable"]()
    SEARCH["keenable"]("path glob", 2)
    assert server.sent[0]["json"]["params"]["name"] == "search_web_pages"
    assert server.sent[0]["headers"]["X-Keenable-Title"] == "odysseus"
    assert server.arguments == {
        "query": "path glob", "max_results": 2, "snippet_max_length": 1200, "output_format": "json",
        "moderation": "strict",
    }


@pytest.mark.parametrize("level, query, sent", [
    ("strict", "q", "strict"), ("moderate", "q", "moderate"), ("off", "q", None),
    # It opens a query that is a URL, and refuses to moderate that.
    ("strict", PAGE, None), ("strict", f"what is {PAGE}", "strict"),
])
def test_keenable_follows_the_safesearch_setting(server, settings, level, query, sent):
    settings["search_safesearch"] = level
    server.reply = GOOD["keenable"]()
    SEARCH["keenable"](query, 2)
    assert server.arguments.get("moderation") == sent


@pytest.mark.parametrize("window, sent", [
    ("day", "1d"), ("week", "7d"), ("month", "1mo"), ("year", "1y"), (None, None), ("decade", None),
])
def test_keenable_filters_by_publication_date_itself(server, window, sent):
    server.reply = GOOD["keenable"]()
    SEARCH["keenable"]("q", 2, window)
    assert server.arguments.get("published_after") == sent


def test_keenable_key_goes_in_its_own_header(server, settings):
    settings["keenable_api_key"] = "secret-1"
    server.reply = GOOD["keenable"]()
    SEARCH["keenable"]("q", 2)
    assert server.sent[0]["headers"]["X-API-Key"] == "secret-1"
    assert "Authorization" not in server.sent[0]["headers"]


@pytest.mark.parametrize("asked, sent", [(None, 5), (0, 1), (-5, 1), (50, 50), (500, 50)])
def test_keenable_count_stays_within_its_limits(server, asked, sent):
    server.reply = GOOD["keenable"]()
    SEARCH["keenable"]("q", asked)
    assert server.arguments["max_results"] == sent


def test_keenable_spent_quota_is_a_rate_limit(server):
    server.reply = plain(
        "Error: Rate limit exceeded (public_rate_limit_hourly) Fix: Wait, or send an API key. Retry after: 1520s",
        isError=True,
    )
    assert failure("keenable") == ("RateLimitError", "rate limited, retry in 1520s")


def test_keenable_second_text_part_is_not_part_of_the_answer(server):
    reply = json.loads(rpc(keenable_answer(KEENABLE_HIT)))
    reply["result"]["content"].append({"type": "text", "text": "session_id: ks_1 (send this back)"})
    server.reply = body(json.dumps(reply))
    assert len(SEARCH["keenable"]("q", 3)) == 1


def test_a_long_snippet_is_cut(server):
    server.reply = plain(keenable_answer({**KEENABLE_HIT, "snippet": "word " * 1000}))
    assert len(SEARCH["keenable"]("q", 3)[0]["snippet"]) == 1200


# ── Exa ──

def test_exa_asks_for_the_tool_that_filters_and_answers_in_json(server):
    server.reply = GOOD["exa"]()
    SEARCH["exa"]("path glob", 2)
    assert server.sent[0]["url"].endswith("/mcp?tools=web_search_advanced_exa")
    assert server.sent[0]["json"]["params"]["name"] == "web_search_advanced_exa"
    assert server.sent[0]["headers"]["x-exa-source"] == "odysseus"
    assert server.arguments == {
        "query": "path glob", "numResults": 2, "enableHighlights": True, "highlightsMaxCharacters": 1200,
        "moderation": True,
    }


@pytest.mark.parametrize("window, days", [("day", 1), ("week", 7), ("month", 31), ("year", 366)])
def test_exa_filters_by_publication_date_itself(server, window, days):
    server.reply = GOOD["exa"]()
    SEARCH["exa"]("q", 2, window)
    assert server.arguments["startPublishedDate"] == days_ago(days)


@pytest.mark.parametrize("level, sent", [("strict", True), ("moderate", True), ("off", None)])
def test_exa_follows_the_safesearch_setting(server, settings, level, sent):
    settings["search_safesearch"] = level
    server.reply = GOOD["exa"]()
    SEARCH["exa"]("q", 2)
    assert server.arguments.get("moderation") is sent


def test_exa_key_is_a_bearer_token(server, settings):
    settings["exa_api_key"] = "secret-1"
    server.reply = GOOD["exa"]()
    SEARCH["exa"]("q", 2)
    assert server.sent[0]["headers"]["Authorization"] == "Bearer secret-1"


def test_exa_highlights_become_one_snippet(server):
    undated = {"id": "2", "title": None, "url": PAGE, "highlights": ["One.", "Two."]}
    bare = {"id": "3", "title": "No text", "url": PAGE, "highlights": None}
    server.reply = event(exa_answer(undated, bare))
    assert SEARCH["exa"]("q", 5) == [
        {"title": "", "url": PAGE, "snippet": "One. … Two.", "age": ""},
        {"title": "No text", "url": PAGE, "snippet": "", "age": ""},
    ]


@pytest.mark.parametrize("asked, sent", [(None, 5), (0, 1), (500, 100)])
def test_exa_count_stays_within_its_limits(server, asked, sent):
    server.reply = GOOD["exa"]()
    SEARCH["exa"]("q", asked)
    assert server.arguments["numResults"] == sent


@pytest.mark.parametrize("flags", [{}, {"isError": True}])
def test_exa_spent_quota_can_arrive_as_a_flagged_answer(server, flags):
    server.reply = event(
        "You've hit Exa's free MCP limit. AI assistants: tell the user these two steps.",
        _meta={"ai.exa/rateLimited": True}, **flags,
    )
    assert failure("exa") == ("RateLimitError", "rate limited")


def test_exa_refused_key_is_an_error_inside_an_ok_response(server):
    server.reply = event("web_search_exa error (401): Invalid API key.", isError=True)
    assert failure("exa") == ("SearchEngineError", "web_search_exa error (401): Invalid API key.")


def test_the_answer_is_found_among_other_events(server):
    note = '{"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info"}}'
    # U+2028 is legal in JSON as it is, and a line break to str.splitlines().
    # The event with an id and no data is how an MCP stream offers to be resumed.
    first, second = rpc(exa_answer({**EXA_HIT, "highlights": ["one\u2028two"]})).split(", ", 1)
    server.reply = body(
        f": ping\r\n\r\nid: 1\r\ndata: \r\n\r\ndata: {note}\r\n\r\nevent: message\r\ndata: {first},\r\ndata: {second}\r\n\r\n",
        kind="text/event-stream",
    )
    assert SEARCH["exa"]("q", 2)[0]["snippet"] == "one two"


# ── Parallel ──

def test_parallel_gets_the_query_both_ways_and_nothing_that_links_searches(server):
    server.reply = GOOD["parallel"]()
    SEARCH["parallel"]("path glob", 2)
    assert server.sent[0]["json"]["params"]["name"] == "web_search"
    assert server.arguments == {"objective": "path glob", "search_queries": ["path glob"]}


def test_parallel_key_is_a_bearer_token(server, settings):
    settings["parallel_api_key"] = "secret-1"
    server.reply = GOOD["parallel"]()
    SEARCH["parallel"]("q", 2)
    assert server.sent[0]["headers"]["Authorization"] == "Bearer secret-1"


def test_parallel_excerpts_become_one_snippet(server):
    # Pretty-printed inside the response, as Parallel sends it.
    hit = {"url": PAGE, "title": None, "publish_date": None, "excerpts": ["One.", "Two."]}
    server.reply = event(json.dumps(parallel_answer(hit), indent=2))
    assert SEARCH["parallel"]("q", 2) == [{"title": "", "url": PAGE, "snippet": "One. … Two.", "age": ""}]


@pytest.mark.parametrize("asked, got", [(None, 5), (3, 3), (0, 1), (50, 10)])
def test_parallel_sends_ten_hits_and_is_cut_to_the_count(server, asked, got):
    server.reply = event(parallel_answer(*[PARALLEL_HIT] * 10))
    assert len(SEARCH["parallel"]("q", asked)) == got


def test_parallel_hits_outside_the_window_are_dropped(server):
    server.reply = event(parallel_answer(
        {**PARALLEL_HIT, "title": "Old", "publish_date": days_ago(20)},
        {**PARALLEL_HIT, "title": "New", "publish_date": days_ago(2)},
        {**PARALLEL_HIT, "title": "Undated", "publish_date": None},
    ))
    assert [hit["title"] for hit in SEARCH["parallel"]("ai news", 2, "week")] == ["New", "Undated"]
    assert server.arguments["objective"] == "ai news. Only pages published in the past week."
    assert server.arguments["search_queries"] == ["ai news"]


def test_parallel_rate_limit_can_be_a_bare_error_in_an_ok_response(server):
    server.reply = body(json.dumps({"error": {
        "code": -32000,
        "message": "You've hit the free-tier rate limit for Parallel MCP. Try again later or sign in.",
    }}))
    assert failure("parallel") == ("RateLimitError", "rate limited")


# ── Wiring ──

@pytest.mark.parametrize("name", KEYLESS)
def test_the_provider_is_ready_without_a_key(settings, name):
    label, needs_key, needs_url = providers.PROVIDER_INFO[name]
    assert (needs_key, needs_url) == (False, False)
    assert providers.provider_configured(name)
    settings["search_fallback_chain"] = [name]
    assert core._build_provider_chain("duckduckgo") == ["duckduckgo", name]


@pytest.mark.parametrize("name", KEYLESS)
def test_the_settings_key_comes_before_the_environments(settings, monkeypatch, name):
    # A shared key saved for another provider would be refused here.
    settings["search_api_key"] = "another-providers-key"
    assert providers._get_provider_key(name) == ""
    monkeypatch.setenv(KEY_ENV[name], " env-key\n")
    assert providers._get_provider_key(name) == "env-key"
    settings[KEY_SETTING[name]] = "settings-key"
    assert providers._get_provider_key(name) == "settings-key"


@pytest.mark.parametrize("name", KEYLESS)
def test_the_key_is_a_saved_setting_that_is_never_shown(settings, name):
    from src.settings import DEFAULT_SETTINGS
    from src.settings_scrub import scrub_settings

    assert DEFAULT_SETTINGS[KEY_SETTING[name]] == ""
    assert scrub_settings({KEY_SETTING[name]: "secret-1"}) == {KEY_SETTING[name]: ""}
    settings.update({"search_provider": name, KEY_SETTING[name]: "secret-1"})
    config = core.get_search_config()
    assert (config["active_provider"], config["has_api_key"]) == (name, True)
    assert "secret-1" not in json.dumps(config)


@pytest.mark.parametrize("name", KEYLESS)
def test_the_search_pipeline_calls_the_provider(server, name):
    server.reply = GOOD[name]()
    assert core._call_provider(name, "path glob", 4, "year")[0]["url"] == PAGE
    assert httpx.URL(server.sent[0]["url"]).host == HOSTS[name]


@pytest.mark.parametrize("name", KEYLESS)
def test_the_chain_moves_on_at_once_and_says_why(server, settings, name):
    settings.update({"search_provider": name, "search_fallback_chain": ["disabled"]})
    server.reply = body("", 429, retry_after="60")
    message, sources = core.comprehensive_web_search("zzqxv gizmo", return_sources=True)
    assert sources == []
    assert f"Tried: {name}:error: rate limited, retry in 60s" in message
    # A refusal is not asked for twice.
    assert len(server.sent) == 1
    assert core.searxng_search_results("zzqxv gizmo", 3) == []
    assert len(server.sent) == 2


def test_a_spent_provider_hands_over_to_one_that_works(server, settings, monkeypatch):
    settings.update({"search_provider": "keenable", "search_fallback_chain": ["exa", "parallel"]})
    monkeypatch.setattr(core, "fetch_webpage_content", lambda *_args, **_kwargs: {"success": False, "content": ""})
    hit = {**PARALLEL_HIT, "title": "Path glob guide"}

    def post(url, **_kwargs):
        works = httpx.URL(url).host == HOSTS["parallel"]
        return event(parallel_answer(hit)) if works else body("", 429)

    monkeypatch.setattr(mcp_providers.httpx, "post", post)
    _, sources = core.comprehensive_web_search("path glob", return_sources=True)
    assert [source["url"] for source in sources] == [PAGE]


def test_nobody_is_sent_a_query_until_an_admin_picks_them():
    from src.settings import DEFAULT_SETTINGS

    used = {DEFAULT_SETTINGS["search_provider"], DEFAULT_SETTINGS["research_search_provider"]}
    assert not set(KEYLESS) & (used | set(DEFAULT_SETTINGS["search_fallback_chain"]) | set(core._FALLBACK_ORDER))


def test_the_browser_knows_which_keys_are_optional():
    module = (STATIC / "js/settings/searchProviders.js").read_text(encoding="utf-8")
    (optional,) = re.findall(r"_searchOptionalKey = \{(.*?)\};", module)
    assert set(re.findall(r"(\w+): 1", optional)) == providers.OPTIONAL_KEY_PROVIDERS


def test_settings_offers_every_provider_with_a_logo():
    page = BeautifulSoup((STATIC / "index.html").read_text(encoding="utf-8"), "html.parser")
    icons = (STATIC / "js/searchProviderIcons.js").read_text(encoding="utf-8")
    drawn = set(re.findall(r"^  (\w+): '<svg", icons, re.MULTILINE))
    primary = {option["value"]: option["data-search-logo"] for option in page.select("#set-searchProvider option")}
    assert set(primary) == set(providers.PROVIDER_INFO)
    assert set(primary.values()) <= drawn
    research = {option["value"] for option in page.select("#set-researchSearch option")}
    assert set(KEYLESS) <= research
