"""Web search through the hosted MCP servers of Keenable, Exa and Parallel.

Each server answers a bare JSON-RPC ``tools/call`` POST, with no handshake and no
transport session, so this needs neither the ``mcp`` SDK nor a server registered
in Settings. Each works without a key, under a free quota for the address that
asks; an optional key uses the owner's own account instead.
"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from textwrap import shorten
from typing import List, Optional
from uuid import uuid4

import httpx

from src.constants import REQUEST_TIMEOUT
from .analytics import (
    NetworkError,
    ParseError,
    RateLimitError,
    SearchEngineError,
)
from .providers import PROVIDER_INFO, _get_provider_key, _get_result_count, _safesearch_for

logger = logging.getLogger(__name__)

_CLIENT = "odysseus"
# The web_search tool gives the whole provider chain 30 seconds, so a server
# that hangs has to leave time for the next one.
_TIMEOUT = min(REQUEST_TIMEOUT, 10)
_SNIPPET_CHARS = 1200

_KEENABLE_URL = "https://api.keenable.ai/mcp"
# The tool Exa lists by default has no date or SafeSearch setting and answers in
# prose. This one has both and answers in JSON, but has to be asked for by name.
_EXA_URL = "https://mcp.exa.ai/mcp?tools=web_search_advanced_exa"
_PARALLEL_URL = "https://search.parallel.ai/mcp"

# Parallel asks a client to make up one id and keep it: it meters the free tier
# by it. This one lasts as long as the process and says nothing about who asks.
_PARALLEL_SESSION_ID = uuid4().hex

_WINDOW_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}


# ── Transport ──

def _error_message(reply) -> str:
    """What an error answer says is wrong, wherever its server puts it."""
    if isinstance(reply, dict):
        found = (_error_message(reply.get(name)) for name in ("message", "detail", "error"))
        return next(filter(None, found), "")
    return reply if isinstance(reply, str) else ""


def _rate_limited(seconds: Optional[str]) -> RateLimitError:
    wait = f", retry in {seconds}s" if str(seconds).isdigit() else ""
    return RateLimitError(f"rate limited{wait}")


def _rpc_reply(response: httpx.Response) -> dict:
    """The JSON-RPC response in a body: the body itself, or one event of a stream."""
    messages = [response.text]
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        # Not splitlines(): that also breaks at U+2028, which JSON holds as it is.
        events = re.sub(r"\r\n?", "\n", response.text).split("\n\n")
        messages = [
            "\n".join(line[5:] for line in event.split("\n") if line.startswith("data:"))
            for event in events
        ]
    for message in filter(None, messages):
        reply = json.loads(message)
        if "result" in reply or "error" in reply:
            return reply
    raise ParseError("unreadable answer")


def _call_tool(url: str, tool: str, arguments: dict, headers: dict) -> str:
    """The text that one tool of a hosted MCP server answers."""
    try:
        response = httpx.post(
            url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers={
                "User-Agent": f"{_CLIENT}-web-search",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
            timeout=_TIMEOUT,
        )
    except httpx.RequestError as e:
        # Only the kind: what httpx says of a header it refuses quotes the key in it.
        raise NetworkError(f"connection failed ({type(e).__name__})") from None
    if response.status_code == 429:
        raise _rate_limited(response.headers.get("retry-after"))
    if not response.is_success:
        try:
            reason = _error_message(response.json())
        except ValueError:
            reason = ""
        raise SearchEngineError(f"HTTP {response.status_code}: {reason or response.reason_phrase}")

    reply = _rpc_reply(response)
    result = reply.get("result") or {}
    # An answer is one text part. Keenable puts a note to the model in a second.
    text = next((part["text"] for part in result.get("content") or [] if part.get("type") == "text"), "")
    if (result.get("_meta") or {}).get("ai.exa/rateLimited"):
        raise _rate_limited(None)
    if not (reply.get("error") or result.get("isError")):
        return text
    reason = _error_message(reply) or text or "an error with no details"
    if "rate limit" in reason.lower():
        wait = re.search(r"retry after: *(\d+)", reason, re.IGNORECASE)
        raise _rate_limited(wait and wait[1])
    raise SearchEngineError(reason)


# ── Results ──

def _result(title, url, text, published) -> dict:
    """One search hit in the shape every provider returns."""
    if isinstance(text, list):
        text = " … ".join(text)
    date = re.match(r"\d{4}-\d{2}-\d{2}", published or "")
    return {
        "title": " ".join((title or "").split()),
        "url": url or "",
        # Whole passages of a page, Markdown included: one line, like other snippets.
        "snippet": " ".join((text or "").split())[:_SNIPPET_CHARS],
        "age": date[0] if date else "",
    }


def _window_start(time_filter: str) -> str:
    start = datetime.now(timezone.utc) - timedelta(days=_WINDOW_DAYS[time_filter])
    return start.date().isoformat()


def _clamp_count(count: Optional[int], most: int) -> int:
    return max(1, min(count if count is not None else _get_result_count(), most))


def _search(
    provider: str,
    url: str,
    tool: str,
    arguments: dict,
    headers: dict,
    text_field: str,
    date_field: str,
) -> List[dict]:
    """Ask one server. Every failure is a SearchEngineError that says what went wrong."""
    try:
        hits = json.loads(_call_tool(url, tool, arguments, headers))["results"]
        results = [
            _result(hit.get("title"), hit.get("url"), hit.get(text_field), hit.get(date_field))
            for hit in hits
        ]
    except SearchEngineError as e:
        # The server's own words, which can repeat the key it was sent.
        api_key = _get_provider_key(provider)
        reason = str(e).replace(api_key, "[key]") if api_key else str(e)
        raise type(e)(shorten(reason, 300, placeholder="…")) from None
    except Exception as e:
        raise ParseError(f"unreadable answer ({type(e).__name__})") from e
    results = [hit for hit in results if hit["url"].startswith(("https://", "http://"))]
    logger.info("%s returned %d results", PROVIDER_INFO[provider][0], len(results))
    return results


# ── Keenable ──

def keenable_search(query: str, count: Optional[int] = None, time_filter: Optional[str] = None) -> List[dict]:
    """Search using Keenable. Works without a key; KEENABLE_API_KEY is optional."""
    if not query or not query.strip():
        return []
    arguments = {
        "query": query,
        "max_results": _clamp_count(count, 50),
        "snippet_max_length": _SNIPPET_CHARS,
        "output_format": "json",
    }
    published_after = {"day": "1d", "week": "7d", "month": "1mo", "year": "1y"}.get(time_filter)
    if published_after:
        arguments["published_after"] = published_after
    safe = _safesearch_for("keenable")
    # Keenable opens a query that is a URL, and refuses to moderate that.
    if safe and not re.fullmatch(r"https?://\S+", query.strip(), re.IGNORECASE):
        arguments["moderation"] = safe
    headers = {"X-Keenable-Title": _CLIENT}
    api_key = _get_provider_key("keenable")
    if api_key:
        # Not a bearer token: Keenable reads one as an OAuth sign-in.
        headers["X-API-Key"] = api_key
    return _search(
        "keenable", _KEENABLE_URL, "search_web_pages", arguments, headers, "snippet", "published_at",
    )


# ── Exa ──

def exa_search(query: str, count: Optional[int] = None, time_filter: Optional[str] = None) -> List[dict]:
    """Search using Exa. Works without a key; EXA_API_KEY is optional."""
    if not query or not query.strip():
        return []
    arguments = {
        "query": query,
        "numResults": _clamp_count(count, 100),
        "enableHighlights": True,
        "highlightsMaxCharacters": _SNIPPET_CHARS,
    }
    if time_filter in _WINDOW_DAYS:
        arguments["startPublishedDate"] = _window_start(time_filter)
    if _safesearch_for("exa"):
        arguments["moderation"] = True
    headers = {"x-exa-source": _CLIENT}
    api_key = _get_provider_key("exa")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return _search(
        "exa", _EXA_URL, "web_search_advanced_exa", arguments, headers, "highlights", "publishedDate",
    )


# ── Parallel ──

def parallel_search(query: str, count: Optional[int] = None, time_filter: Optional[str] = None) -> List[dict]:
    """Search using Parallel. Works without a key; PARALLEL_API_KEY is optional.

    Its tool takes no number of results (it sends ten), no date and no
    SafeSearch setting.
    """
    if not query or not query.strip():
        return []
    windowed = time_filter in _WINDOW_DAYS
    arguments = {
        "objective": f"{query}. Only pages published in the past {time_filter}." if windowed else query,
        "search_queries": [query],
        "session_id": _PARALLEL_SESSION_ID,
    }
    headers = {}
    api_key = _get_provider_key("parallel")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    results = _search(
        "parallel", _PARALLEL_URL, "web_search", arguments, headers, "excerpts", "publish_date",
    )
    if windowed:
        # The objective favours recent pages without holding Parallel to them.
        start = _window_start(time_filter)
        results = [hit for hit in results if not hit["age"] or hit["age"] >= start]
    return results[:_clamp_count(count, 10)]
