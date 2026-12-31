"""Search routes — /api/search/config GET, /api/search POST."""

import html
import inspect
import json
import logging
import re
from typing import Dict, Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

import time

from services.search import (
    get_search_config,
    comprehensive_web_search,
    image_search,
    searxng_search_results,
    fetch_webpage_content,
    PROVIDER_INFO,
)
from services.search.core import _call_provider
from services.search.providers import _get_provider_key, _get_search_instance
from services.search.url_guard import clean_public_http_url
from src.auth_helpers import effective_user

logger = logging.getLogger(__name__)


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _request_owner(request: Request) -> Optional[str]:
    if not hasattr(request, "state"):
        return None
    try:
        user = effective_user(request)
    except Exception:
        return None
    cleaned = str(user or "").strip()
    return cleaned or None


def _clean_result_url(value: Any) -> str:
    """Return an absolute http(s) URL, or an empty string for anything else."""
    raw = str(value or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return raw


def _clean_public_url(value: Any, *, resolve_dns: bool = True, resolver=None) -> str:
    """Return a public http(s) URL, refusing private, loopback, local, and metadata targets."""
    return clean_public_http_url(value, resolve_dns=resolve_dns, resolver=resolver)


async def _request_values(request: Request) -> Dict[str, Any]:
    """Accept JSON, form data, or query params for search endpoints.

    The browser UI posts FormData, while the agent's generic app_api tool
    posts JSON. FastAPI Form(...) rejects JSON with a 422 before our handler
    runs, which made the model think SearXNG was broken.
    """
    values: Dict[str, Any] = dict(request.query_params)
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            body = await request.json()
            if isinstance(body, dict):
                values.update(body)
        else:
            form = await request.form()
            values.update(dict(form))
    except Exception:
        pass
    return values


def _domain_query_tokens(query: str) -> list[str]:
    return [token for token in re.split(r"[^a-z0-9]+", str(query or "").lower()) if len(token) >= 2]


def _lookup_result_matches(query: str, result: Dict[str, Any]) -> bool:
    tokens = _domain_query_tokens(query)
    if not tokens:
        return False
    url = _clean_result_url(result.get("url"))
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except Exception:
        return False
    location = f"{parsed.hostname or ''} {parsed.path or ''}".lower().replace("www.", "")
    title = str(result.get("title") or "").lower()
    title_words = re.sub(r"[^a-z0-9]+", " ", title).strip()
    return any(token in location for token in tokens) or title_words.startswith(" ".join(tokens))


def setup_search_routes(config, domain_store=None) -> APIRouter:
    router = APIRouter(tags=["search"])

    def _domain_lookup(query: str, *, owner: Optional[str] = None):
        store = domain_store() if callable(domain_store) else domain_store
        if store is None:
            return None
        try:
            sig = inspect.signature(store.lookup)
            if "owner" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return store.lookup(query, owner=owner)
            return store.lookup(query)
        except Exception as e:
            logger.warning("Domain lookup failed for %r: %s", query, e)
            return None

    def _remember_domain(query: str, result: Dict[str, Any], *, owner: Optional[str] = None) -> None:
        if not owner:
            return
        store = domain_store() if callable(domain_store) else domain_store
        if store is None or not _lookup_result_matches(query, result):
            return
        public_url = _clean_public_url(result.get("url"), resolve_dns=True)
        if not public_url:
            return
        try:
            sig = inspect.signature(store.remember)
            if "owner" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                store.remember(query, public_url, result.get("title", ""), owner=owner)
            else:
                store.remember(query, public_url, result.get("title", ""))
        except Exception as e:
            logger.debug("Domain remember failed for %r: %s", query, e)

    @router.get("/search/web", response_class=HTMLResponse)
    async def web_search_page(request: Request, q: str = Query("", min_length=0)) -> HTMLResponse:
        """Browser-facing search results page for clickable agent web_search rows."""
        # The site CSP allows inline script only with the per-request nonce
        # (SecurityHeadersMiddleware); without it this page's script never ran.
        nonce = html.escape(getattr(request.state, "csp_nonce", "") or "", quote=True)
        safe_q = str(q or "").strip()
        title = html.escape(safe_q or "Web search")
        # json.dumps leaves `<`, `>` and `&` alone, so q=</script><script ...>
        # would close this inline <script> and inject markup (reflected XSS).
        # Unicode-escape them; the JS string value is unchanged.
        q_json = (
            json.dumps(safe_q, ensure_ascii=True)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("/", "\\/")
        )
        page = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{title} - Odysseus Search</title>
  <style>
    :root {{ color-scheme: dark; --bg:#111; --fg:#eee; --muted:#999; --border:#333; --accent:#e05252; }}
    body {{ margin:0; font:14px/1.45 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:var(--bg); color:var(--fg); }}
    main {{ max-width:900px; margin:0 auto; padding:22px 18px 40px; }}
    form {{ display:flex; gap:8px; margin:0 0 16px; }}
    input {{ flex:1; min-width:0; height:34px; padding:0 10px; border:1px solid var(--border); border-radius:7px; background:#181818; color:var(--fg); font:inherit; }}
    button {{ height:34px; padding:0 13px; border:1px solid color-mix(in srgb,var(--accent) 45%,var(--border)); border-radius:7px; background:color-mix(in srgb,var(--accent) 14%,transparent); color:var(--fg); font:inherit; cursor:pointer; }}
    h1 {{ margin:0 0 14px; font-size:16px; font-weight:650; }}
    .status {{ color:var(--muted); font-size:12px; margin:8px 0 14px; }}
    .result {{ display:block; padding:11px 0; border-top:1px solid var(--border); text-decoration:none; color:inherit; }}
    .result-title {{ color:var(--fg); font-weight:650; }}
    .result-url {{ margin-top:3px; color:color-mix(in srgb,var(--accent) 78%,var(--fg)); font-size:12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
    .result-snippet {{ margin-top:5px; color:color-mix(in srgb,var(--fg) 72%,transparent); font-size:13px; }}
  </style>
</head>
<body>
  <main>
    <h1>Web Search</h1>
    <form id="search-form">
      <input id="query" value="{html.escape(safe_q, quote=True)}" autocomplete="off">
      <button type="submit">Search</button>
    </form>
    <div class="status" id="status">Loading...</div>
    <div id="results"></div>
  </main>
  <script nonce="{nonce}">
    const initialQuery = {q_json};
    const input = document.getElementById('query');
    const statusEl = document.getElementById('status');
    const resultsEl = document.getElementById('results');
    function esc(value) {{
      return String(value || '').replace(/[&<>"']/g, ch => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[ch]));
    }}
    async function runSearch(query) {{
      query = String(query || '').trim();
      if (!query) {{ statusEl.textContent = 'Enter a search query.'; resultsEl.innerHTML = ''; return; }}
      statusEl.textContent = 'Searching...';
      resultsEl.innerHTML = '';
      const fd = new FormData();
      fd.append('query', query);
      const res = await fetch('/api/search', {{ method: 'POST', credentials: 'same-origin', body: fd }});
      const data = await res.json().catch(() => ({{}}));
      const sources = Array.isArray(data.sources) ? data.sources : [];
      if (!res.ok || data.error) {{
        statusEl.textContent = data.error || `Search failed (${{res.status}})`;
        return;
      }}
      statusEl.textContent = sources.length ? `${{sources.length}} results` : 'No results';
      resultsEl.innerHTML = sources.map(s => {{
        const rawUrl = String(s.url || s.link || '');
        // Result URLs come from third-party search results: only http(s) may become a link.
        const url = /^https?:[/][/]/i.test(rawUrl) ? rawUrl : '';
        const title = s.title || url || 'Untitled';
        const snippet = s.snippet || s.content || '';
        return `<a class="result" href="${{esc(url)}}" target="_blank" rel="noopener noreferrer">
          <div class="result-title">${{esc(title)}}</div>
          <div class="result-url">${{esc(url)}}</div>
          <div class="result-snippet">${{esc(snippet)}}</div>
        </a>`;
      }}).join('');
    }}
    document.getElementById('search-form').addEventListener('submit', ev => {{
      ev.preventDefault();
      const q = input.value.trim();
      const url = new URL(window.location.href);
      url.searchParams.set('q', q);
      history.replaceState(null, '', url);
      runSearch(q);
    }});
    runSearch(initialQuery);
  </script>
</body>
</html>"""
        return HTMLResponse(page)

    @router.get("/api/search/config")
    async def get_search_settings() -> Dict[str, Any]:
        return get_search_config()

    @router.get("/api/search/images")
    async def search_images(
        q: str = Query("", max_length=500),
        count: int = Query(24, ge=1, le=50),
        time_filter: str = Query("", max_length=10),
    ) -> Dict[str, Any]:
        """Return SearXNG image rows for the quick-lookup gallery."""
        query = str(q or "").strip()
        if not query:
            return {"images": [], "query": ""}
        tf = str(time_filter or "").strip() or None
        try:
            images = await run_in_threadpool(image_search, query, count, tf)
        except Exception as e:
            from core.log_safety import safe_error_message
            return {
                "images": [],
                "query": query,
                "error": safe_error_message("Image search failed", e, logger=logger),
            }
        return {"images": images, "query": query}

    @router.post("/api/search")
    async def do_web_search(request: Request) -> Dict[str, Any]:
        """Standalone web search — returns context string + source list.

        Used by Compare mode to pre-search once and share results across panes.
        """
        values = await _request_values(request)
        query = str(values.get("query") or values.get("q") or "").strip()
        if not query:
            return {"context": "", "sources": [], "error": "query is required"}
        time_filter = values.get("time_filter") or values.get("freshness")
        if time_filter is not None:
            time_filter = str(time_filter).strip() or None
        try:
            context, sources = comprehensive_web_search(
                query, return_sources=True, time_filter=time_filter,
            )
            return {"context": context, "sources": sources}
        except Exception as e:
            from core.log_safety import safe_error_message
            return {"context": "", "sources": [], "error": safe_error_message("Web search failed", e, logger=logger)}

    @router.get("/api/search/providers")
    async def list_search_providers():
        """Return available search providers with config status."""
        providers = []
        for pid, (label, needs_key, needs_url) in PROVIDER_INFO.items():
            if pid == "disabled":
                continue
            available = True
            if needs_key and not _get_provider_key(pid):
                available = False
            if needs_url and pid == "searxng" and not _get_search_instance():
                available = False
            providers.append({
                "id": pid,
                "label": label,
                "available": available,
            })
        return providers

    @router.post("/api/search/top")
    async def top_web_result(request: Request) -> Dict[str, Any]:
        """Return raw provider results without page fetches or LLM synthesis.

        Fast path for navigational lookups such as "grok.com" or "google maps":
        one provider call, no content extraction, no model turn.
        """
        values = await _request_values(request)
        query = str(values.get("query") or values.get("q") or "").strip()[:500]
        try:
            limit = int(values.get("limit") or values.get("count") or 3)
        except Exception:
            limit = 3
        limit = max(1, min(limit, 10))
        skip_domain = _parse_bool(values.get("skip_domain"))
        require_domain = _parse_bool(values.get("require_domain"))
        no_save = _parse_bool(values.get("no_save")) or _parse_bool(values.get("incognito"))
        owner = _request_owner(request)
        if not query:
            return {"query": "", "results": [], "top": None, "error": "query is required"}
        domain = None
        resolved_query = query
        if not skip_domain and domain_store is not None:
            try:
                domain = await run_in_threadpool(_domain_lookup, query, owner=owner)
            except Exception as e:
                logger.warning("Domain lookup failed for %r: %s", query, e)
            if domain and domain.get("query"):
                resolved_query = str(domain["query"]).strip()[:500] or query
        if require_domain and not domain:
            return {
                "query": query,
                "resolved_query": resolved_query,
                "domain": None,
                "results": [],
                "top": None,
                "time": 0.0,
                "skipped": "no_domain_match",
            }

        def clean_results(raw_results) -> list[Dict[str, Any]]:
            cleaned = []
            for item in raw_results or []:
                if not isinstance(item, dict):
                    continue
                url = _clean_result_url(item.get("url"))
                if not url:
                    continue
                cleaned.append({
                    "title": str(item.get("title") or url).strip(),
                    "url": url,
                    "snippet": str(item.get("snippet") or "").strip(),
                    "provider": str(item.get("provider") or "").strip(),
                })
                if len(cleaned) >= limit:
                    break
            return cleaned

        t0 = time.time()
        try:
            raw_results = await run_in_threadpool(searxng_search_results, resolved_query, count=limit)
            results = clean_results(raw_results)
            if not results and resolved_query != query:
                resolved_query = query
                domain = None
                raw_results = await run_in_threadpool(searxng_search_results, query, count=limit)
                results = clean_results(raw_results)
            elapsed = round(time.time() - t0, 2)
        except Exception as e:
            from core.log_safety import safe_error_message
            elapsed = round(time.time() - t0, 2)
            return {
                "query": query,
                "results": [],
                "top": None,
                "time": elapsed,
                "error": safe_error_message("Top web result search failed", e, logger=logger),
            }

        if not skip_domain:
            if domain and results:
                results[0]["domain"] = domain
            elif results and owner and not no_save:
                try:
                    await run_in_threadpool(_remember_domain, query, results[0], owner=owner)
                except Exception as e:
                    logger.debug("Domain learning skipped for %r: %s", query, e)
        return {
            "query": query,
            "resolved_query": resolved_query,
            "domain": domain,
            "results": results,
            "top": results[0] if results else None,
            "time": elapsed,
        }

    @router.post("/api/search/page")
    async def search_page_content(request: Request) -> Dict[str, Any]:
        """Expand a search snippet by extracting the page's readable text.

        Refuses private, loopback, link-local, and metadata addresses before
        fetching, and relies on fetch_webpage_content's DNS-pinned public-fetch
        guard for DNS rebinding and redirects.
        """
        values = await _request_values(request)
        raw_url = _clean_result_url(values.get("url"))
        if not raw_url:
            return {"error": "url is required", "content": ""}
        url = _clean_public_url(raw_url)
        if not url:
            return {"url": raw_url, "content": "", "error": "Private or local URLs are not allowed"}
        try:
            page = await run_in_threadpool(fetch_webpage_content, url, 8)
        except Exception as e:
            from core.log_safety import safe_error_message
            return {
                "url": url,
                "content": "",
                "error": safe_error_message("Search snippet expand failed", e, logger=logger),
            }
        page = page or {}
        content = str(page.get("content") or "").strip()
        if not content:
            return {
                "url": url,
                "title": str(page.get("title") or ""),
                "content": "",
                "error": str(page.get("error") or "No readable text"),
            }
        limit = 4000
        return {
            "url": url,
            "title": str(page.get("title") or ""),
            "content": content[:limit],
            "truncated": len(content) > limit,
        }

    @router.post("/api/search/query")
    async def search_with_provider(request: Request) -> Dict[str, Any]:
        """Search using a specific provider. Used by compare search mode."""
        values = await _request_values(request)
        query = str(values.get("query") or values.get("q") or "").strip()
        provider = str(values.get("provider") or "").strip()
        try:
            count = int(values.get("count") or values.get("limit") or 10)
        except Exception:
            count = 10
        if not query:
            return {"results": [], "provider": provider, "error": "query is required"}
        if provider == "auto":
            t0 = time.time()
            try:
                results = await run_in_threadpool(searxng_search_results, query, count=max(1, min(count, 20)))
                elapsed = round(time.time() - t0, 2)
                return {"results": results, "provider": provider, "time": elapsed}
            except Exception as e:
                from core.log_safety import safe_error_message
                elapsed = round(time.time() - t0, 2)
                return {"results": [], "provider": provider, "time": elapsed, "error": safe_error_message("Search provider failed", e, logger=logger)}
        if provider not in PROVIDER_INFO or provider == "disabled":
            return {"results": [], "provider": provider, "error": "Unknown provider"}
        t0 = time.time()
        try:
            results = _call_provider(provider, query, min(count, 20))
            elapsed = round(time.time() - t0, 2)
            return {"results": results, "provider": provider, "time": elapsed}
        except Exception as e:
            from core.log_safety import safe_error_message
            elapsed = round(time.time() - t0, 2)
            return {"results": [], "provider": provider, "time": elapsed, "error": safe_error_message("Search provider failed", e, logger=logger)}

    return router
